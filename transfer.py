"""断点续传与分段下载的底层传输：HTTP 连接、临时文件与元数据状态机、单连接 / 多段并行下载。

v2.5.0 从 downloader_ui.py 拆出来：界面、链接解析和「按测速顺序换线路」的编排留在 downloader_ui.py，
这里只负责「把字节可靠地写进文件」——续传元数据、Content-Range 核对、停滞重连、分片提速与合并。
拆开的另一个好处是：本模块不碰 tkinter，可以单独测（tests/test_download_resume.py 正是这么用的）。

对外约定（界面、下载编排与测试都依赖这些名字）：
  * DownloadCancelled：用户点了取消，保留 *.part 供下次续传；
  * download_candidate(cand, dest, emit, cancel)：用一个通道下载，自动在单连接 / 分段之间选择；
  * resume_leftover(dest)：上次中断留下了多少字节可续传（自动续传的判断依据）。
"""
from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import github_accelerator as ga


PARALLEL_PARTS = 2                    # 支持分段时的默认并行段数（实测 2 路最稳，避免镜像按 IP 限流）
PARALLEL_MAX = 4                      # 分段上限（大文件用 4 段，继续加连接容易被镜像拒绝）
PARALLEL_MIN_BYTES = 512 * 1024       # 小于这个大小不折腾分段
LARGE_FILE_BYTES = 512 * 1024 * 1024  # 大文件：优先要求 Range/分段，避免单连接被镜像 1GB 上限截断

_speed_lock = threading.Lock()
_speed_limit_kbps = 0.0               # 0 = 不限速；界面设置后全局生效
_speed_next = 0.0


def set_speed_limit(kbps: float) -> None:
    """设置全局下载限速（KB/s，0 表示不限速），下一个数据块起生效。"""
    global _speed_limit_kbps, _speed_next
    with _speed_lock:
        _speed_limit_kbps = max(0.0, float(kbps or 0.0))
        _speed_next = 0.0


def _throttle(size: int) -> None:
    """按全局限速阻塞一小段时间；多线程共享时间轴，不会各自跑满带宽。"""
    global _speed_next
    if _speed_limit_kbps <= 0 or size <= 0:
        return
    with _speed_lock:
        now = time.perf_counter()
        start = max(now, _speed_next)
        _speed_next = start + size / (_speed_limit_kbps * 1024.0)
        delay = _speed_next - now
    if delay > 0.002:
        time.sleep(min(delay, 0.25))


STALL_SECONDS = 10.0                  # 单条连接多久没有新数据算「卡住」（秒）
RETRY_ROUND_DELAY = 1.0               # 整轮网络失败后，自动重试前的等待（秒）
MAX_STALL_RECONNECTS = 20             # 单连接允许的停滞重连次数（大文件跨 1GB 边界时不能太早放弃）
MAX_SHARD_RECONNECTS = 12             # 单个分片允许的停滞/换连接次数
BOOST_COOLDOWN = 40.0                 # 自动「暂停→继续」冷却（秒）
BOOST_MAX = 3                         # 全程最多自动重连几次
BOOST_MIN_REMAIN = 8 * 1024 * 1024    # 剩余不足 8MB 就不再折腾
SHARD_KICK_LIMIT = 3                  # 单个分片最多被踢几次


class DownloadCancelled(Exception):
    pass


class _ResumeMismatch(Exception):
    """服务器返回的字节区间和本地断点对不上：必须丢掉旧断点重来，不能把错位的数据写进文件。"""


class _Stalled(Exception):
    """连接还在，但一段时间没有新数据：断开重连，从已下载的字节接着来。"""


class _Kicked(Exception):
    """这一分片明显比同伴慢（或被要求整体重连）：主动断开换连接，已下字节保留。"""


class VerifyMismatch(RuntimeError):
    """下完了，但内容和官方记录对不上（大小 / SHA256）。

    这不是「网络抖了一下」，而是「这条线路给了错东西」：调用方可以据此换一条线路重下一次
    （见 downloader_ui._download_verified），而不是把整个任务判失败。"""


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """连接固定 IP，但仍用域名做 SNI 与证书校验，避免 DNS 污染选到坏节点。"""

    def __init__(self, host: str, ip: str, **kwargs):
        self._pinned_ip = ip
        super().__init__(host, **kwargs)

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout,
                                             self.source_address)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, ip: str):
        super().__init__()
        self._pinned_ip = ip

    def https_open(self, req):
        return self.do_open(lambda host, **kw: _PinnedHTTPSConnection(host, self._pinned_ip, **kw),
                            req, context=self._context)


def _proxy_opener(proxy: str | None):
    if proxy:
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return ga._direct_opener


def _open(url: str, proxy: str | None = None, headers: dict | None = None, timeout: float = 25.0,
          ip: str | None = None):
    # Accept-Encoding: identity —— 镜像若对内容做 gzip，Range 的字节偏移就对不上，续传会拼出坏文件
    hdrs = {"User-Agent": ga._DOWNLOAD_UA, "Accept-Encoding": "identity"}
    if headers:
        hdrs.update(headers)
    request = urllib.request.Request(url, headers=hdrs)
    if ip and not proxy:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                           _PinnedHTTPSHandler(ip)).open(request, timeout=timeout)
    return _proxy_opener(proxy).open(request, timeout=timeout)


def _emit_progress(emit, done: int, total: int) -> None:
    emit(("progress", done, total))


# 单连接用 <文件>.part，分段用 <文件>.<i>.part，两套临时文件互不兼容。用一个 <文件>.part.meta 记录
# 地址 / 模式 / 分段数 / 校验器（ETag、Last-Modified）：续传前先确认「还是同一个地址、同一种模式」，
# 不一致就把旧临时文件清掉；续传时带上 If-Range，源文件在两次下载之间变了就自动从头来。

def _meta_path(dest: str) -> str:
    return dest + ".part.meta"


def _load_meta(dest: str) -> dict:
    try:
        with open(_meta_path(dest), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_meta(dest: str, **fields) -> None:
    data = _load_meta(dest)
    data.update(fields)
    try:
        with open(_meta_path(dest), "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
    except OSError:
        pass


def _drop_file(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _clear_meta(dest: str) -> None:
    _drop_file(_meta_path(dest))


def _file_size(path: str) -> int:
    try:
        return max(0, os.path.getsize(path))
    except OSError:
        return 0


def _verify_file_size(path: str, expected: int) -> None:
    """按已知大小校验下载结果；不符则删除并抛 VerifyMismatch（RuntimeError 的子类）。

    Release 附件在 API 里有确切大小，镜像若返回错误页 / 半截内容，字节数就对不上——
    以前这种文件会被当成下载成功交给用户，现在直接判失败并删掉。
    """
    if expected > 0:
        actual = _file_size(path)
        if actual != expected:
            _drop_file(path)
            raise VerifyMismatch(
                f"文件大小与 GitHub 记录不符（应为 {expected} 字节，实际 {actual} 字节），"
                "可能镜像返回了错误内容，已删除该文件")


def _segment_paths(dest: str, parts: int) -> list[str]:
    return [f"{dest}.{i}.part" for i in range(max(1, parts))]


def _drop_segments(dest: str, parts: int) -> None:
    for path in _segment_paths(dest, parts):
        _drop_file(path)


def _parse_content_range(value: str) -> tuple[int | None, int | None]:
    """解析 Content-Range: bytes 200-1023/1024 → (起点, 总长)；解析不出来返回 (None, None)。"""
    match = re.match(r"\s*bytes\s+(\d+)-(\d+)/(\d+|\*)", value or "", re.I)
    if not match:
        return None, None
    total = None if match.group(3) == "*" else int(match.group(3))
    return int(match.group(1)), total


def _resume_state(dest: str, url: str, mode: str, parts: int = 0) -> dict:
    """统一两套续传状态机：元数据与本次下载对不上（换了地址 / 换了模式 / 换了分段数）就清掉旧临时文件。"""
    meta = _load_meta(dest)
    sweep = max(parts, int(meta.get("parts") or 0), PARALLEL_MAX)   # 清理时要覆盖到分段上限
    if meta:
        same = (meta.get("url") == url and meta.get("mode") == mode
                and (mode != "parts" or int(meta.get("parts") or 0) == parts))
        if same:
            return meta
        _drop_file(dest + ".part")
        _drop_segments(dest, sweep)
        _clear_meta(dest)
        return {}
    # 没有元数据（旧版本留下的临时文件）：只保留当前模式对应的那一套，另一套清掉
    if mode == "parts":
        _drop_file(dest + ".part")
    else:
        _drop_segments(dest, sweep)
    return {}


def _probe_range(url: str, proxy: str | None, ip: str | None = None,
                 timeout: float = 20.0) -> tuple[bool, int, str]:
    """探测服务器是否支持 Range 以及文件总长，顺带取回校验器（ETag / Last-Modified）。"""
    try:
        with _open(url, proxy, headers={"Range": "bytes=0-0"}, timeout=timeout, ip=ip) as resp:
            if resp.status == 206:
                _, total = _parse_content_range(resp.headers.get("Content-Range") or "")
                validator = resp.headers.get("ETag") or resp.headers.get("Last-Modified") or ""
                return bool(total), int(total or 0), validator
    except Exception:  # noqa: BLE001
        pass
    return False, 0, ""


def _read_chunk(resp, size: int = 65536) -> bytes:
    """读一块数据；读超时统一抛 _Stalled，交给上层从断点重连（而不是当成失败把进度删掉）。"""
    try:
        return resp.read(size)
    except (socket.timeout, TimeoutError):
        raise _Stalled() from None


def _download_stream(url: str, proxy: str | None, dest: str, emit, cancel: threading.Event,
                     ip: str | None = None) -> None:
    """单连接下载；若已存在 dest.part 且服务器支持 Range，则从已下载字节继续（断点续传）。

    续传前核对服务器返回的 Content-Range 起点，并带上 If-Range：文件在两次下载之间变了，
    服务器会返回 200 而不是 206，此时自动从头下载，不会把新旧内容拼在一起。
    连接卡住（10 秒没有新数据）不再直接失败：断开后从已下载的字节重连，最多重连 6 次。"""
    part = dest + ".part"
    meta = _resume_state(dest, url, "stream")
    validator = str(meta.get("etag") or meta.get("last_modified") or "")
    mismatch_used = False
    stalled = 0
    while True:
        resume = _file_size(part)
        base = resume                                       # 本次请求的起点，用于最后核对总长度
        headers = {}
        if resume > 0:
            headers["Range"] = f"bytes={resume}-"
            if validator:
                headers["If-Range"] = validator
        try:
            with _open(url, proxy, headers=headers or None, timeout=STALL_SECONDS, ip=ip) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status}")
                start, cr_total = _parse_content_range(resp.headers.get("Content-Range") or "")
                if resp.status == 206:
                    if start is None:
                        raise _ResumeMismatch("服务器返回 206 但没有可解析的 Content-Range，无法确认续传区间")
                    if start != resume:
                        raise _ResumeMismatch(f"服务器返回的区间起点是 {start}，本地断点是 {resume}")
                if resume > 0 and resp.status == 206:
                    mode, done = "ab", resume
                    total = cr_total or (resume + int(resp.headers.get("Content-Length") or 0))
                else:                                        # 不支持续传（200）或文件已更新：从头开始
                    if resume > 0:
                        emit(("print", "服务器不支持续传或文件已更新，改为从头下载…"))
                    resume, mode, done = 0, "wb", 0
                    total = int(resp.headers.get("Content-Length") or 0)
                _save_meta(dest, url=url, mode="stream", parts=0, total=total,
                           etag=resp.headers.get("ETag") or "",
                           last_modified=resp.headers.get("Last-Modified") or "")
                last = 0.0
                with open(part, mode) as fh:
                    while True:
                        if cancel.is_set():
                            raise DownloadCancelled()        # 保留 *.part 供下次续传
                        chunk = _read_chunk(resp, 16384)
                        if not chunk:
                            break
                        fh.write(chunk)
                        done += len(chunk)
                        _throttle(len(chunk))
                        now = time.perf_counter()
                        if now - last >= 0.2:
                            _emit_progress(emit, done, total)
                            last = now
            # 长度对不上说明被截断或服务端乱发，绝不当作成功（服务器没给总长度时不检查）
            if total > base and done != total:
                stalled += 1
                if stalled > MAX_STALL_RECONNECTS:
                    raise RuntimeError(f"下载长度不符（应为 {total} 字节，实际 {done} 字节）")
                emit(("print", f"连接提前结束（{done}/{total} 字节），正在从断点续传…"))
                time.sleep(0.3)
                continue
            os.replace(part, dest)
            _clear_meta(dest)
            _emit_progress(emit, done, total or done)
            return
        except _ResumeMismatch as exc:
            _drop_file(part)                                 # 断点不可信：清掉后用不带 Range 的请求重来一次
            _clear_meta(dest)
            validator = ""
            if not mismatch_used:
                mismatch_used = True
                emit(("print", f"{exc}，放弃续传并从头重新下载…"))
                continue
            raise
        except urllib.error.HTTPError as exc:
            # 416：断点可能正好等于文件大小（其实已下完），也可能已经失效——实测总长度再判断，
            # 不能再像以前那样「响应里没有 Content-Range 就把 .part 删掉」，那会把下完的文件丢掉。
            if exc.code == 416 and not mismatch_used:
                _, total, _validator = _probe_range(url, proxy)
                if total and _file_size(part) == total:
                    os.replace(part, dest)
                    _clear_meta(dest)
                    _emit_progress(emit, total, total)
                    return
                emit(("print", "断点已失效，清理临时文件后重新下载…"))
                _drop_file(part)
                _clear_meta(dest)
                validator = ""
                mismatch_used = True
                continue
            _drop_file(part)
            _clear_meta(dest)
            raise
        except (_Stalled, urllib.error.URLError, ConnectionError):
            stalled += 1                                     # 卡住/连不上：保留 .part，从断点重连
            if stalled > MAX_STALL_RECONNECTS:
                _drop_file(part)
                _clear_meta(dest)
                raise RuntimeError(f"连接反复停滞（已重连 {stalled - 1} 次），已停止") from None
            emit(("print", f"连接 {STALL_SECONDS:.0f} 秒没有新数据，正在从断点重连（第 {stalled} 次）…"))
            time.sleep(0.3)
            continue
        except DownloadCancelled:
            raise                                            # 取消：保留 .part
        except BaseException:
            _drop_file(part)                                 # 出错：清掉脏临时文件，避免续传出错数据
            _clear_meta(dest)
            raise


def _parts_for_size(total: int) -> int:
    """按文件大小自适应分段数：大文件多开几段，绕开单连接限速。"""
    if total >= 64 * 1024 * 1024:
        return PARALLEL_MAX
    if total >= 16 * 1024 * 1024:
        return 3
    return PARALLEL_PARTS


def _download_parts(url: str, proxy: str | None, dest: str, total: int, parts: int,
                    emit, cancel: threading.Event, validator: str = "", ip: str | None = None,
                    sources: list[dict] | None = None) -> None:
    """按字节区间分多段并行下载再合并；每段临时文件保留，支持中断后续传。

    续传时带上 If-Range 并核对每段返回的 Content-Range 起点，服务器不给 206 或区间对不上就整段重来。
    除了续传，这里还做三件「自愈」的事（思路来自 release-downloader）：
      * 单段 10 秒没有新数据 → 断开从该段断点重连；
      * 某段明显比同伴慢（不足平均速度的 1/3）→ 踢掉它重连，避免一段拖住整体；
      * 整体速度掉到本次峰值的 45% 以下 → 全体重连（等于自动「暂停→继续」），最多 3 次。"""
    parts = max(1, min(parts, PARALLEL_MAX))
    size = total // parts
    jobs = []
    for i in range(parts):
        start = i * size
        end = total - 1 if i == parts - 1 else (i + 1) * size - 1
        jobs.append((i, start, end))
    seg_len = [end - start + 1 for _i, start, end in jobs]
    tmp_paths = _segment_paths(dest, parts)
    meta = _resume_state(dest, url, "parts", parts)
    validator = validator or str(meta.get("etag") or meta.get("last_modified") or "")
    source_list = list(sources or [{"url": url, "proxy": proxy, "ip": ip,
                                    "validator": validator}])
    if sources:
        source_list[0] = dict(source_list[0])
        source_list[0]["validator"] = validator or source_list[0].get("validator") or ""
    _save_meta(dest, url=url, mode="parts", parts=parts, total=total)
    got = [0] * parts
    for i, s, e in jobs:                                  # 续传：累计各段已存在的大小
        expected = e - s + 1
        size_i = _file_size(tmp_paths[i])
        if size_i > expected:                             # 分片比应有长度还大（脏数据/被外部改过）：整段重下，避免合并时带进多余字节
            _drop_file(tmp_paths[i])
            size_i = 0
        got[i] = size_i
    lock = threading.Lock()
    errors: list[str] = []
    last_emit = [0.0]
    kick = [threading.Event() for _ in range(parts)]      # 该段被判定「太慢」：断开换一条连接
    kicks_used = [0] * parts
    boost_gen = [0]                                       # 全体重连代号：变了各段就主动断开

    def work(i: int, start: int, end: int) -> None:
        path = tmp_paths[i]
        expected = end - start + 1
        attempts = 0
        try:
            while got[i] < expected:
                if cancel.is_set():
                    raise DownloadCancelled()
                done_i = got[i]
                req_start = start + done_i
                if req_start > end:                   # 该段已经下载完整
                    return
                gen = boost_gen[0]
                src = source_list[(i + attempts) % len(source_list)]
                try:
                    headers = {"Range": f"bytes={req_start}-{end}"}
                    if src.get("validator"):
                        headers["If-Range"] = str(src["validator"])
                    with _open(str(src["url"]), src.get("proxy"), headers=headers,
                               timeout=STALL_SECONDS, ip=src.get("ip")) as resp:
                        if resp.status != 206:
                            raise RuntimeError(f"分段请求返回 HTTP {resp.status}")
                        cr_start, _ = _parse_content_range(resp.headers.get("Content-Range") or "")
                        if cr_start is not None and cr_start != req_start:
                            raise RuntimeError("分段返回的区间与请求不符")
                        with open(path, "ab" if done_i else "wb") as fh:
                            while True:
                                if cancel.is_set():
                                    raise DownloadCancelled()
                                if kick[i].is_set() or boost_gen[0] != gen:
                                    raise _Kicked()
                                data = _read_chunk(resp)
                                if not data:
                                    break
                                fh.write(data)
                                _throttle(len(data))
                                with lock:
                                    got[i] += len(data)
                                    now = time.perf_counter()
                                    do_emit = now - last_emit[0] >= 0.2
                                    snap = sum(got)
                                    if do_emit:
                                        last_emit[0] = now
                                if do_emit:
                                    _emit_progress(emit, snap, total)
                    if _file_size(path) != expected:
                        raise RuntimeError("分段长度不符")
                    return
                except DownloadCancelled:
                    raise
                except (_Kicked, _Stalled):
                    kick[i].clear()
                    attempts += 1
                    if attempts > MAX_SHARD_RECONNECTS:
                        raise RuntimeError(f"分段反复停滞（已重连 {attempts - 1} 次）") from None
                    time.sleep(0.2)                   # 从 got[i] 续，已下字节一个不动
                    continue
                except Exception:
                    if attempts >= 2:
                        raise
                    attempts += 1
                    with lock:                        # 该段重试前从头来
                        got[i] = 0
                    _drop_file(path)
                    continue
        except DownloadCancelled:
            pass                                          # 取消：保留各段 .part 供续传
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(str(exc))

    threads = [threading.Thread(target=work, args=(i, s, e), daemon=True) for i, s, e in jobs]
    for t in threads:
        t.start()

    # 监控：刷新进度、踢慢分片、整体掉速时全体重连
    started_at = time.perf_counter()
    last_check = started_at
    last_got = list(got)
    best_rate = 0.0
    slow_streak = 0
    boost_cnt = 0
    last_boost = started_at - 120.0
    while any(t.is_alive() for t in threads):
        time.sleep(0.2)
        if cancel.is_set():
            break
        now = time.perf_counter()
        if now - last_check < 1.5:
            continue
        dt = max(now - last_check, 1e-3)
        last_check = now
        current = list(got)
        rates = [max(0, current[i] - last_got[i]) / dt for i in range(parts)]
        active = [i for i in range(parts) if current[i] < seg_len[i]]
        n = len(active)
        total_rate = sum(rates[i] for i in active)
        remain_total = sum(seg_len[i] - current[i] for i in active)
        avg = total_rate / n if n else 0.0
        kicked = False
        for i in active:
            remain = seg_len[i] - current[i]
            slow_peer = n >= 2 and rates[i] * 3 < avg
            # 只剩最后一段时没有同伴可比：门槛要卡得比 80KB/s 低得多，且剩余量还够大，
            # 否则明明在往前走也会被反复踢，永远看不到 100%。
            slow_alone = n == 1 and rates[i] < 80 * 1024 and remain > 1024 * 1024
            if (slow_peer or slow_alone) and remain > 256 * 1024 and kicks_used[i] < SHARD_KICK_LIMIT:
                kicks_used[i] += 1
                kick[i].set()
                kicked = True
        if kicked:
            emit(("print", "有分片明显偏慢，正在换连接（已下载的字节不会重下）…"))
        best_rate = max(best_rate, total_rate)
        dropped = n >= 2 and best_rate > 800 * 1024 and total_rate < best_rate * 0.45
        early_slow = boost_cnt == 0 and n >= 2 and (now - started_at) >= 20 and total_rate < 600 * 1024
        slow_streak = slow_streak + 1 if (dropped or early_slow) and remain_total > BOOST_MIN_REMAIN else 0
        if slow_streak >= 2 and boost_cnt < BOOST_MAX and (now - last_boost) >= BOOST_COOLDOWN:
            boost_cnt += 1
            last_boost = now
            slow_streak = 0
            best_rate = 0.0               # 重启后速度要重新爬坡，别把爬坡误判成又变慢
            boost_gen[0] += 1
            emit(("print", f"整体速度下降，正在自动重连提速（第 {boost_cnt}/{BOOST_MAX} 次，已下载的不会重下）…"))
        last_got = current
        _emit_progress(emit, sum(current), total)

    for t in threads:
        while t.is_alive():
            t.join(timeout=0.2)
    if cancel.is_set():
        raise DownloadCancelled()                         # 取消：保留分段文件和元数据
    if errors:
        _drop_segments(dest, parts)                       # 出错：清理分段，避免脏数据被续传
        _clear_meta(dest)
        raise RuntimeError("；".join(errors[:2]))
    merged = dest + ".part"
    try:
        with open(merged, "wb") as out:
            for p in tmp_paths:
                with open(p, "rb") as fh:
                    shutil.copyfileobj(fh, out, 1024 * 1024)
        os.replace(merged, dest)
    except BaseException:                         # 合并失败（如磁盘满）：清掉半成品，保留各段供下次重试
        _drop_file(merged)
        raise
    _emit_progress(emit, total, total)
    _drop_segments(dest, parts)                           # 合并成功后清理分段
    _clear_meta(dest)


def download_candidate(cand: dict, dest: str, emit, cancel: threading.Event) -> None:
    """用指定通道下载文件：服务器支持 Range 且文件够大时自动多段并行（2/3/4），否则单连接。

    一个候选可带多个优选 IP（`ips`）与其它镜像（`peers`）：主 IP 失败时轮换 IP，
    分段时优先把不同段分给不同镜像，单条镜像限速时能叠加总带宽。"""
    url, proxy = cand["url"], cand["proxy"]
    ips = [str(item).strip() for item in (cand.get("ips") or []) if str(item).strip()]
    if not ips and cand.get("ip"):
        ips = [str(cand["ip"]).strip()]
    tries: list[str | None] = ips + [None] if ips else [None]
    peers = [peer for peer in (cand.get("peers") or [])
             if peer.get("url") and peer.get("url") != url][:2]
    item_size = int(cand.get("size") or 0)
    last_exc: Exception | None = None
    for pinned in tries:
        range_ok, total, validator = _probe_range(url, proxy, ip=pinned)
        if not range_ok:
            # 大文件若当前镜像不支持 Range，单连接很容易在 1GB 附近被镜像掐断。
            # 先问 peers 有没有支持分段的线路，有就改用它；没有就明确提示后再退回单连接。
            expected = item_size or total
            if expected >= LARGE_FILE_BYTES:
                for peer in peers:
                    peer_ip = peer.get("ip") or (peer.get("ips") or [None])[0]
                    ok, peer_total, peer_validator = _probe_range(
                        peer["url"], peer.get("proxy"), ip=peer_ip, timeout=8.0)
                    if not ok:
                        continue
                    use_total = peer_total or expected
                    emit(("print", "当前线路不支持分段，已改用支持分段的大文件线路…"))
                    try:
                        _download_parts(peer["url"], peer.get("proxy"), dest, use_total,
                                        _parts_for_size(use_total), emit, cancel, peer_validator,
                                        ip=peer_ip,
                                        sources=[{"url": peer["url"], "proxy": peer.get("proxy"),
                                                  "ip": peer_ip, "validator": peer_validator}])
                        return
                    except DownloadCancelled:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        last_exc = exc
                emit(("print", "大文件线路不支持分段，单连接可能被镜像 1GB 限制截断；"
                               "建议换一条线路，或在 routes.txt 里加入自建反代。"))
            try:
                _download_stream(url, proxy, dest, emit, cancel, ip=pinned)
                return
            except DownloadCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                continue
        sources = [{"url": url, "proxy": proxy, "ip": pinned, "validator": validator}]
        for peer in peers:
            peer_ip = peer.get("ip") or (peer.get("ips") or [None])[0]
            ok, peer_total, peer_validator = _probe_range(
                peer["url"], peer.get("proxy"), ip=peer_ip, timeout=6.0)
            if ok and peer_total == total:
                sources.append({"url": peer["url"], "proxy": peer.get("proxy"),
                                "ip": peer_ip, "validator": peer_validator})
        meta = _load_meta(dest)
        keep_stream = (meta.get("mode") == "stream"
                       or (not meta and _file_size(dest + ".part") > 0
                           and not any(_file_size(p) for p in _segment_paths(dest, PARALLEL_MAX))))
        if total >= PARALLEL_MIN_BYTES and not keep_stream:
            parts = int(meta.get("parts") or 0) if meta.get("mode") == "parts" else 0
            try:
                _download_parts(url, proxy, dest, total, parts or _parts_for_size(total), emit,
                                cancel, validator, ip=pinned, sources=sources)
                return
            except DownloadCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                continue
        try:
            _download_stream(url, proxy, dest, emit, cancel, ip=pinned)
            return
        except DownloadCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
    if last_exc is not None:
        raise last_exc


def resume_leftover(dest: str) -> int:
    """上次中断留下了多少字节可以续传（单连接的 .part + 各分段），没有则返回 0。

    用来区分「这次是真的下不动」和「其实已经攒了一大半，只是那一下断了」：
    后者只要再试一次就能从断点接上（见 downloader_ui.download_with_failover）。"""
    leftover = _file_size(dest + ".part")
    leftover += sum(_file_size(path) for path in _segment_paths(dest, PARALLEL_MAX))
    return leftover


def discard_resume(dest: str) -> None:
    """丢掉整个续传状态：单连接 .part、全部分段文件、元数据。

    续传轮再失败时用它兜底——断点本身可能已经坏了（镜像换了文件、服务端 Range 语义不一致），
    这时继续拿旧字节去接只会一直错，清干净从头下一次反而更快（见 downloader_ui.download_with_failover）。"""
    _drop_file(dest + ".part")
    _drop_segments(dest, PARALLEL_MAX)
    _clear_meta(dest)
