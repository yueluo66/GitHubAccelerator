"""线路表：候选 IP 的连通性探测、下载测速、排序、故障切换与后台巡检。

本模块不 import 主程序（避免循环依赖）。运行期需要的东西由主程序在模块末尾注入：

    import routes
    routes.configure(sys.modules[__name__])

注入后通过 _d() 访问：加密 DNS（doh_query / doh_query6）、内置候选（seed_ips_for）、
测速函数（measure_line）、握手拆分设置（SPLIT_ENABLED / SPLIT_STRATEGY /
split_first_handshake）、异常记录（_uncaught）。这样测试里替换主程序上的同名函数
（例如 ga.doh_query、ga.measure_line）依然会生效。
"""
from __future__ import annotations

import collections
import re
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from config import (COOLDOWN, COOLDOWN_MAX, COOLDOWN_STRIKES, ENABLE_IPV6, FAILED_RETRY_INTERVAL,
                    IPV6_PREFERENCE, LIVE_DROP_RATIO, LIVE_MIN_SAMPLES,
                    LIVE_SAMPLES, LIVE_WINDOW, MAINTAIN_INTERVAL, PAGE_BYTES_BY_FAMILY, PAGE_BYTES_DEFAULT,
                    PREWARM_HOSTS, PROBE_CACHE_TTL, PROBE_PATH_WAIT, PROBE_PATHS, PROBE_SLOTS,
                    PROBE_TIMEOUT, PROBE_WORKERS, RACE_LINES, RECHECK_LINES, RERANK_IDLE_INTERVAL,
                    RERANK_INTERVAL, RERANK_LINES, ROUTE_TTL, SEED_IPS, SHARED_PROBE_FAMILY,
                    SHARED_PROBE_HOST, SNI_SUSPECT_HOSTS, SPEED_CACHE_TTL, SPEED_FIRST_BYTES,
                    SPEED_FIRST_SECONDS, SPEED_PATHS, SPEED_REFERENCE, SPEED_SAMPLE_BYTES,
                    SPEED_SAMPLE_SECONDS, SPLIT_DELAY, SWITCH_MARGIN, USER_AGENT, family_of, probe_path)
from handshake import note_split

_deps = None


def configure(deps) -> None:
    """注入主程序模块（见模块文档）。"""
    global _deps
    _deps = deps


def _d():
    """主程序模块：所有会被测试替换的运行期依赖都从这里取，保证 patch 生效。"""
    return _deps


_probe_slots = threading.Semaphore(PROBE_SLOTS)   # 同时进行的网络探测上限（所有域名共享）

_ssl_context: ssl.SSLContext | None = None
_ssl_lock = threading.Lock()


def ssl_context() -> ssl.SSLContext:
    global _ssl_context
    with _ssl_lock:
        if _ssl_context is None:
            _ssl_context = ssl.create_default_context()
        return _ssl_context


class _TlsConn:
    """到「指定 IP」的一次真实 HTTPS 连接：握手时使用记录拆分，并校验证书链与主机名。"""

    def __init__(self, host: str, ip: str, port: int, timeout: float):
        self.sock = socket.create_connection((ip, port), timeout=min(timeout, 3.0))
        self.incoming, self.outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls = ssl_context().wrap_bio(self.incoming, self.outgoing, server_hostname=host)
        self.sock.settimeout(timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            self.tls.do_handshake()
        except ssl.SSLWantReadError:
            pass
        hello = self.outgoing.read()
        enabled = _d().SPLIT_ENABLED
        parts = _d().split_first_handshake(hello) if enabled else [hello]
        if enabled:
            note_split(len(parts) > 1)     # 记下拆分是否真的生效（没能拆开时 parts 只有一段）
        for i, part in enumerate(parts):
            if i and SPLIT_DELAY:
                time.sleep(SPLIT_DELAY)
            self.sock.sendall(part)
        while True:
            try:
                self.tls.do_handshake()
                return
            except ssl.SSLWantReadError:
                chunk = self.sock.recv(16384)
                if not chunk:
                    raise ConnectionError("connection closed during handshake")
                self.incoming.write(chunk)

    def request(self, method: str, path: str = "/", accept_encoding: str = "identity") -> None:
        headers = (
            f"{method} {path} HTTP/1.1\r\n"
            f"Host: {self.tls.server_hostname}\r\n"
            f"User-Agent: {USER_AGENT}\r\n"
            f"Accept-Encoding: {accept_encoding}\r\n"
            "Connection: close\r\n\r\n"
        )
        self.tls.write(headers.encode("ascii"))
        self.sock.sendall(self.outgoing.read())

    def read(self, size: int = 65536) -> bytes:
        """读取已解密的数据；对端关闭时返回 b""。"""
        while True:
            try:
                return self.tls.read(size)
            except ssl.SSLWantReadError:
                chunk = self.sock.recv(65536)
                if not chunk:
                    return b""
                self.incoming.write(chunk)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _timed_connect(host: str, ip: str, port: int, timeout: float) -> _TlsConn | None:
    try:
        return _TlsConn(host, ip, port, timeout)
    except (OSError, ssl.SSLError, ConnectionError):
        return None


def probe_ip(host: str, ip: str, port: int = 443, timeout: float = PROBE_TIMEOUT) -> tuple[float, int] | None:
    """连通性探测：真实握手并请求探测路径。成功返回 (收到响应的总耗时, HTTP 状态码)，失败返回 None。

    ssl 的默认上下文会校验证书链和主机名，所以通过探测的一定是持有该域名合法证书的服务器。
    """
    started = time.perf_counter()
    conn = _timed_connect(host, ip, port, timeout)
    if conn is None:
        return None
    try:
        conn.request("GET", probe_path(host))
        data = b""
        deadline = time.perf_counter() + timeout
        while b"\r\n" not in data and time.perf_counter() < deadline:
            chunk = conn.read(256)
            if not chunk:
                break
            data += chunk
        if not data.startswith(b"HTTP/") or len(data) < 12 or not data[9:12].isdigit():
            return None
        return time.perf_counter() - started, int(data[9:12])
    except (OSError, ssl.SSLError):
        return None
    finally:
        conn.close()


def _probe_limited(host: str, ip: str) -> tuple[float, int] | None:
    """带全局限流的连通性探测（同时进行的网络探测不超过 PROBE_SLOTS 个）。"""
    with _probe_slots:
        return probe_ip(host, ip)


def measure_line(host: str, ip: str, path: str | None = None,
                 sample_bytes: int = SPEED_SAMPLE_BYTES,
                 sample_seconds: float = SPEED_SAMPLE_SECONDS) -> tuple[float, float | None, int | None] | None:
    """下载速度探测：经这条线路真实下载一个页面（不压缩，样本更大）。

    返回 (首字节到达时间, 单连接下载速度 KB/s, HTTP 状态码)；页面太短、算不出速度时第二项为 None；连不上返回 None。
    浏览器访问一个网站通常只用一两条连接，所以「单连接速度」比延迟更能反映打开页面的快慢。
    sample_bytes / sample_seconds 控制每次下载的样本大小与时间上限（首轮初测可用更小的样本）。
    """
    started = time.perf_counter()
    conn = _timed_connect(host, ip, 443, PROBE_TIMEOUT)
    if conn is None:
        return None
    try:
        conn.request("GET", path or probe_path(host), accept_encoding="identity")
        conn.sock.settimeout(min(PROBE_TIMEOUT, sample_seconds + 1.0))   # 首段也不多等：超过样本时间 1 秒还没数据就视为慢线路
        first = conn.read(16384)
        if not first.startswith(b"HTTP/") or len(first) < 12 or not first[9:12].isdigit():
            return time.perf_counter() - started, None, None
        status = int(first[9:12])
        if status != 200:
            return time.perf_counter() - started, None, status
        ttfb = time.perf_counter() - started
        received = len(first)
        last = time.perf_counter()
        deadline = last + sample_seconds
        complete = False
        while received < sample_bytes:
            remaining = deadline - time.perf_counter()
            if remaining <= 0.02:
                break
            conn.sock.settimeout(remaining)      # 读取也受同一个截止时间约束，对端卡住时不会再多等一轮完整的 socket 超时
            try:
                chunk = conn.read(32768)
            except socket.timeout:               # 超时就用已经收到的数据估算速度，不丢弃已有样本
                break
            if not chunk:
                complete = True
                break
            received += len(chunk)
        finished = time.perf_counter()
        body = received - len(first)
        elapsed = max(finished - last, 1e-3)
        if body >= 8192 and finished - last >= 0.25:
            speed = body / elapsed / 1024
        elif complete and received >= 8192:        # 文件很短就下完了：用「首字节到最后一个字节」的时间估算
            speed = received / elapsed / 1024
        else:
            speed = None
        return ttfb, speed, status
    except (OSError, ssl.SSLError):
        return time.perf_counter() - started, None, None
    finally:
        conn.close()



class Line:
    __slots__ = ("ip", "latency", "speed", "ttfb", "rank", "status", "score")
    def __init__(self, ip: str, latency: float, rank: int = 1, status: int = 0):
        self.ip = ip
        self.latency = latency
        self.rank = rank           # 0 = DNS 返回的地址（权威），1 = 内置候选地址
        self.status = status       # 探测路径返回的 HTTP 状态码
        self.speed = None          # 单连接下载速度 (KB/s)；None 表示未测出
        self.ttfb = None           # 从开始连接到收到第一段页面数据的时间（秒）
        self.score = None          # 估计打开一个普通页面需要的秒数（越小越好）；None 表示未测出


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def _is_ipv6(ip: str) -> bool:
    return ":" in ip


def _effective_score(line: Line) -> float | None:
    """排序与切换判断用的评分：IPv6 的评分按 IPV6_PREFERENCE 折让。

    这样「IPv6 比 IPv4 差不到 5%」时 IPv6 排在前面（实测 IPv6 出口往往更顺），
    差得更多时仍然按真实快慢排序——折让只是把「几乎一样快」的胜负交给 IPv6，不是无条件偏爱。
    """
    if line.score is None:
        return None
    return line.score * (1 - IPV6_PREFERENCE) if _is_ipv6(line.ip) else line.score


def _line_order(line: Line):
    """线路排序依据：能估算出页面耗时的排前面（越快越靠前）；都估算不出时，DNS 给出的权威地址优先，其次看响应延迟。"""
    return (line.score is None, _effective_score(line) or 0.0, line.rank, line.latency)


class Route:
    def __init__(self, host: str):
        self.host = host
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.ips: list[Line] = []                 # 按优劣排序
        self.tested_at = 0.0
        self.failures = 0
        self.cooldown: dict[str, float] = {}
        self.strikes: dict[str, int] = {}         # 每条线路连续连接失败的次数（决定跳过时间延长到多久）
        self.refreshing = False
        self.hits = 0                # 这条线路表被使用的次数
        self.hits_at_rank = 0        # 上一次比较下载速度时的使用次数
        self.ranked_at = 0.0
        self.empty_probes = 0        # 连续「一无所获」的测速次数
        self.live: collections.deque = collections.deque(maxlen=LIVE_SAMPLES)   # 真实连接上观测到的速度样本 (时刻, KB/s)

    def retry_due(self, now: float) -> bool:
        """探测一无所获的域名按次数逐步拉长重试间隔（1、2、4…分钟，最长 10 分钟）。"""
        interval = min(FAILED_RETRY_INTERVAL * 2 ** max(self.empty_probes - 1, 0), 600)
        return bool(self.tested_at) and now - self.tested_at >= interval

    def pick(self) -> str | None:
        now = time.time()
        for line in self.ips:
            if self.cooldown.get(line.ip, 0) < now:
                return line.ip
        return None

    def fresh(self) -> bool:
        return bool(self.ips) and time.time() - self.tested_at < ROUTE_TTL

    def take(self) -> str | None:
        ip = self.pick()
        if ip:
            self.hits += 1
        return ip

    def wait_ready(self, timeout: float) -> bool:
        """等待正在进行的测速结束；测速结束时返回 True，超时返回 False。"""
        with self.cond:
            return self.cond.wait_for(lambda: not self.refreshing, timeout)

    def wait_ips(self, timeout: float) -> bool:
        """等待这次测速给出第一批可用线路（下载速度比较可以继续在后台做，不用等）。"""
        with self.cond:
            return self.cond.wait_for(lambda: bool(self.ips) or not self.refreshing, timeout)

    def note_speed(self, now: float, speed: float, ip: str = "") -> None:
        with self.lock:
            self.live.append((now, speed, ip))

    def live_values(self, now: float, ip: str | None = None) -> list[float]:
        """最近 LIVE_WINDOW 秒内、真实浏览连接上观测到的速度（KB/s，按时间先后）；ip 给定时只看那条线路。"""
        with self.lock:
            return [speed for stamp, speed, line_ip in self.live
                    if now - stamp <= LIVE_WINDOW and (ip is None or line_ip == ip)]

    def live_dropped(self, now: float, ip: str | None = None) -> bool:
        """被动观测显示当前线路突然掉速：最近 2 个样本的中位数低于此前样本中位数的 LIVE_DROP_RATIO。"""
        values = self.live_values(now, ip)
        if len(values) < LIVE_MIN_SAMPLES:
            return False
        return _median(values[-2:]) < _median(values[:-2]) * LIVE_DROP_RATIO

    def top_ips(self, limit: int = RACE_LINES) -> list[str]:
        """当前排名靠前、且不在停用期的几条线路（并行建连时用）。手动锁定的线路排在最前。"""
        now = time.time()
        with self.lock:
            ips = [line.ip for line in self.ips if self.cooldown.get(line.ip, 0) < now][:limit]
        return ips

    def active_line(self) -> "Line | None":
        """当前实际在用的线路：排序中第一条没有被停用的。"""
        now = time.time()
        with self.lock:
            for line in self.ips:
                if self.cooldown.get(line.ip, 0) < now:
                    return line
        return None


class Routes:
    def __init__(self, log):
        self.log = log
        self.table: dict[str, Route] = {}
        self.table_lock = threading.Lock()
        self._speed_cache: dict[tuple[str, str], tuple] = {}   # (域名族, ip) -> (首字节时间, 速度, 记录时刻, 评分)
        self._speed_lock = threading.RLock()
        self._family_locks = {family: threading.Lock() for family in SEED_IPS}   # 同一族同时只让一个域名做下载测速
        self._probe_cache: dict[str, tuple[float | None, int | None, float]] = {}  # Fastly 共享节点 ip -> (延迟, 状态码, 时刻)
        self._probe_family_lock = threading.Lock()       # 保护共享探测：同族域名只探测一次
        self._asset_path: str | None = None      # 静态资源 CDN 上一个真实文件的路径（首次使用时自动获取）
        self.ready = threading.Event()           # 启动时的预热完成
        self.started_at = time.perf_counter()    # 进程内计时起点：用来记录「首个可用线路用时」这项指标
        self.first_line_seconds: float | None = None
        self.locked_ip = ""                     # 手动锁定的线路（空 = 自动择优）
        self._sni_blocked: dict[str, str] = {}   # 运行时实测被按域名阻断的站点 -> 说明
        self.degraded: dict[str, str] = {}       # 域名族 -> 测速降级原因（界面与日志里明确提示，不再静默）

    def set_lock(self, ip: str) -> None:
        """锁定 / 解除锁定线路。锁定后只要该线路没在停用期就一直用它，不再自动择优。"""
        self.locked_ip = (ip or "").strip()
        if self.locked_ip:
            self.log(f"已锁定线路 {self.locked_ip}，不再自动切换（该线路连接失败时仍会临时回退到备用线路）", "warn")
        else:
            self.log("已解除线路锁定，恢复自动择优", "ok")

    def sni_blocked_reason(self, host: str) -> str | None:
        return self._sni_blocked.get(host)

    def note_hit(self, host: str) -> None:
        """记一次「这个域名被真实请求用过」。后台巡检靠它判断是否需要复测下载速度。"""
        route = self.route(host)
        with route.lock:
            route.hits += 1

    def race_ips(self, host: str, limit: int = RACE_LINES) -> list[str]:
        """并行建连用的候选线路：排名靠前且不在停用期；手动锁定的线路排最前。

        只取排名靠前的几条：实测把连接分散到不同线路并不比集中在最优线路快，
        并行的目的是「首选线路建连慢/挂掉时不至于干等」，不是摊带宽。
        """
        route = self.route(host)
        ips = route.top_ips(limit)
        locked = self.locked_ip
        if locked:
            with route.lock:
                usable = route.cooldown.get(locked, 0) < time.time()
            if usable:
                ips = [locked] + [ip for ip in ips if ip != locked][:max(limit - 1, 0)]
        return ips

    def route(self, host: str) -> Route:
        host = host.lower().rstrip(".")
        with self.table_lock:
            if host not in self.table:
                self.table[host] = Route(host)
            return self.table[host]

    def _locked_pick(self, route: Route) -> str | None:
        """手动锁定时优先用锁定的线路；它正在停用期（刚连接失败过）就临时回退。"""
        ip = self.locked_ip
        if not ip:
            return None
        with route.lock:
            if route.cooldown.get(ip, 0) < time.time():
                route.hits += 1
                return ip
        return None

    def _seed_ip(self, route: Route, host: str) -> str | None:
        """测速还没给出线路时，从内置种子 IP 里挑一条没在停用期的先用上。"""
        now = time.time()
        for seed in _d().seed_ips_for(host):
            if route.cooldown.get(seed, 0) < now:
                route.hits += 1
                return seed
        return None

    def get_ip(self, host: str) -> str | None:
        route = self.route(host)
        locked = self._locked_pick(route)
        if locked:
            return locked
        if route.fresh():
            ip = route.take()
            if ip:
                return ip
        background = False
        with route.lock:
            if route.fresh():
                if route.ips and route.pick() is None:
                    route.cooldown.clear()           # 所有线路都在停用中：与其直接失败，不如再给它们一次机会
                ip = route.take()
                if ip:
                    return ip
            if route.refreshing:                 # 另一个线程正在测速：已有可用线路就直接用
                ip = route.pick()
                if ip:
                    route.hits += 1
                    return ip
                waiting = True
            elif not route.ips and route.tested_at:
                if not route.retry_due(time.time()):
                    return None                 # 刚刚测过且一无所获：立即失败，不让这个请求干等
                self._background_refresh(route)
                return None                     # 到了重试时间：放到后台重试，当前请求仍然立即失败
            else:
                route.refreshing = True
                background = True
        if background:
            # 关键：首次/过期测速放到后台，不能在这里同步跑完整轮 probe + rank。
            # 以前 get_ip 会阻塞到所有候选测完，浏览器 TLS 握手要白等十几秒。
            threading.Thread(target=self._run_refresh, args=(route,), daemon=True).start()
            ip = route.take()
            return ip or self._seed_ip(route, host)
        if waiting:
            route.wait_ips(PROBE_PATH_WAIT)
            ip = route.take()
            if ip:
                return ip
            return self._seed_ip(route, host)

    def report_failure(self, host: str, ip: str) -> None:
        """记一次线路连接失败：立即停用，连续失败多次后把停用时间按 2 的倍数延长（最长 COOLDOWN_MAX）。"""
        route = self.route(host)
        with route.lock:
            strikes = route.strikes.get(ip, 0) + 1
            route.strikes[ip] = strikes
            if strikes < COOLDOWN_STRIKES:
                span = COOLDOWN
            else:                                   # 连续失败：1 次 6 分钟、2 次 12 分钟、3 次起 30 分钟
                span = min(COOLDOWN * 2 ** (strikes - COOLDOWN_STRIKES + 1), COOLDOWN_MAX)
            route.cooldown[ip] = time.time() + span
            route.live.clear()                 # 旧线路的被动测速样本不能拿来和新首选线路比较
            route.failures += 1
        if span > COOLDOWN:
            self.log(f"{host} 的线路 {ip} 连续失败 {strikes} 次，暂时跳过 {span // 60} 分钟", "warn")
        else:
            self.log(f"{host} 的线路 {ip} 连接失败，切换到备用线路", "warn")
        if route.failures % 4 == 0:
            self._background_refresh(route)

    def _begin(self, route: Route) -> bool:
        """把线路表标记为「测速中」。已经在测速则返回 False。"""
        with route.lock:
            if route.refreshing:
                return False
            route.refreshing = True
            return True

    def _background_refresh(self, route: Route, quick: bool = False) -> None:
        if self._begin(route):
            threading.Thread(target=self._run_refresh, args=(route, quick), daemon=True).start()

    def _run_refresh(self, route: Route, quick: bool = False, fresh: bool = False) -> None:
        """执行一次测速（调用方已把线路表标记为测速中），结束时唤醒等待中的请求。"""
        try:
            self.refresh(route, quick, fresh)
        except Exception:  # noqa: BLE001
            _d()._uncaught(self.log, "线路刷新")
        finally:
            with route.lock:
                route.refreshing = False
                route.cond.notify_all()

    @staticmethod
    def _describe(line: Line) -> str:
        if line.speed:
            return f"打开页面约 {line.score:.1f}s，单连接 {line.speed:.0f} KB/s"
        return f"响应 {line.latency:.2f}s"

    def _probe_candidates(self, host: str, candidates: list[str],
                          on_partial=None) -> list[tuple[str, tuple[float, int] | None]]:
        """并发探测候选 IP 是否真的能提供该域名的服务（真实握手 + 请求探测路径）。

        所有域名共享一个并发上限，避免启动时同时发起上百个握手。
        githubusercontent.com 一族由同一批 Fastly 节点承载，证书覆盖 *.githubusercontent.com，
        所以这一族只探测一次，几个子域名（头像 / raw / objects / camo）共用结果。
        on_partial：每批探测完成后回调（传入目前已连通的 IP），用于「边探测边发布」——
        候选池变大后全部探测完要几十秒，等全部跑完再发布会让启动后的第一个请求白等。
        """
        if family_of(host) == SHARED_PROBE_FAMILY:
            return self._probe_shared_fastly(candidates, on_partial)
        results: list[tuple[str, tuple[float, int] | None]] = []

        def work(ip: str) -> tuple[str, tuple[float, int] | None]:
            result = _probe_limited(host, ip)
            if result is not None and on_partial:
                on_partial([(ip, result[0], result[1])])   # 每连上一条就立刻发布，不等这一批跑完
            return ip, result

        with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as pool:
            for ip, result in pool.map(work, candidates):
                results.append((ip, result))
        return results

    def _probe_shared_fastly(self, candidates: list[str], on_partial=None) -> list[tuple[str, tuple[float, int] | None]]:
        with self._probe_family_lock:
            now = time.time()
            missing: list[str] = []
            for ip in candidates:
                entry = self._probe_cache.get(ip)
                if (entry is None or now - entry[2] >= PROBE_CACHE_TTL) and ip not in missing:
                    missing.append(ip)
            if missing:
                def work(ip: str) -> tuple[str, tuple[float, int] | None]:
                    result = _probe_limited(SHARED_PROBE_HOST, ip)
                    if result is not None:
                        self._probe_cache[ip] = (result[0], result[1], time.time())
                        if on_partial:
                            on_partial([(ip, result[0], result[1])])
                    else:
                        self._probe_cache[ip] = (None, None, time.time())
                    return ip, result

                with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as pool:
                    list(pool.map(work, missing))
            out: list[tuple[str, tuple[float, int] | None]] = []
            for ip in candidates:
                latency, status, _stamp = self._probe_cache[ip]
                out.append((ip, (latency, status) if latency is not None else None))
            return out

    def refresh(self, route: Route, quick: bool = False, fresh: bool = False) -> None:
        """测速并更新线路表。

        分两步：先并发测试每条候选线路能否连通（结果立刻可用），再逐条比较单连接下载速度并重新排序。
        第一步在锁内进行，第二步不占用锁，期间浏览器可以照常使用第一步选出的线路。
        quick=True 时只复测排名靠前的几条线路的下载速度。
        fresh=True 表示这是一次全新的测速（「重新测速」）：不沿用旧的速度评分，全部重新比较。
        """
        host = route.host
        started = time.perf_counter()
        if quick:
            self._rerank(route)
            return
        # 候选分两批探测：
        #   第一批 = 加密 DNS 此刻给出的地址（最权威，通常只有几个），探测完立刻发布，
        #            浏览器的第一个请求不用等内置候选池（几十条）跑完，首屏更快；
        #   第二批 = IPv6 候选 + 内置候选（批量大、失败率也高，用来兜底和找更快的线路）。
        dns_ips = _d().doh_query(host)                  # DNS 对这个域名给出的地址最权威，连通性相同时优先采用
        dns_ips = list(dict.fromkeys(dns_ips))
        dns_only = set(dns_ips)
        seeds = [ip for ip in dict.fromkeys(_d().seed_ips_for(host)) if ip not in dns_only]   # 内置候选（去重后留到第二批）
        if not dns_ips and not seeds:
            self.log(f"{host}：没有获得任何候选 IP", "error")
            return
        self.log(f"{host}：正在测试 {len(dns_only) + len(seeds)} 条线路…")
        # IPv6（AAAA）候选在后台查：查询与第一批探测并行，不让它挡住首批线路的发布。
        ipv6: dict[str, list[str]] = {}

        def lookup6() -> None:
            try:
                ipv6["ips"] = _d().doh_query6(host) if ENABLE_IPV6 else []
            except Exception:  # noqa: BLE001  查不到 IPv6 只是少一批候选，不该影响本次测速
                ipv6["ips"] = []

        v6_thread = threading.Thread(target=lookup6, daemon=True)
        v6_thread.start()
        # 测速前若已有排好序的线路（定期复检），探测期间不覆盖它们；
        # 首次测速或「重新测速」时则边探测边发布，让等待中的请求马上能用上。
        with route.lock:
            had_ranked = any(line.score is not None for line in route.ips)
        dns_set = set(dns_ips)
        streaming = fresh or not had_ranked

        def publish(found: list[tuple[str, float, int]]) -> None:
            """每连上一条线路就立刻发布，不等全部候选探测完。

            候选池扩大后全部探测完要几十秒；以前必须等全部跑完才发布，
            启动后的第一个请求会白等到超时。下载速度比较仍在后台继续做。
            """
            if not streaming or not found:
                return
            with route.lock:
                known = {line.ip for line in route.ips}
                extra = [Line(ip, latency, 0 if ip in dns_set else 1, status)
                         for ip, latency, status in found if ip not in known]
                if not extra:
                    return
                extra.sort(key=lambda line: line.latency)
                route.ips = list(route.ips) + extra
                route.cond.notify_all()
            self._note_first_line()

        dns_found: list[tuple[str, float, int]] = []

        def collect(found: list[tuple[str, float, int]]) -> None:
            dns_found.extend(found)

        probed = self._probe_candidates(host, dns_ips, on_partial=collect) if dns_ips else []
        # 先给 DNS 给出的几条权威线路做一次小样本测速，再把它们发布出去：
        # 这样浏览器的第一个连接就不会随机落到「能连但很慢」的 IP 上。
        if streaming and dns_ips:
            dns_lines = [Line(ip, result[0], 0, result[1])
                         for ip, result in probed if result is not None]
            if dns_lines:
                dns_lines.sort(key=lambda line: line.latency)
                with route.lock:                 # 先把能连通的权威线路放出去，首请求先握手
                    route.ips = dns_lines + [line for line in route.ips if line.ip not in dns_set]
                    route.cond.notify_all()
                self._note_first_line()
                self._rank(host, dns_lines)      # 再在后台/本线程里补速度排序，更新已有连接以外的后续请求
                dns_lines.sort(key=_line_order)
                with route.lock:
                    route.ips = dns_lines + [line for line in route.ips if line.ip not in dns_set]
                    route.cond.notify_all()
        v6_thread.join(PROBE_TIMEOUT * 2)                # DoH 自己有超时，这里只是别等过头
        dns_ips6 = [ip for ip in ipv6.get("ips", []) if ip not in dns_set]
        dns_set.update(dns_ips6)
        v6_only = set(dns_ips6)
        rest = list(dict.fromkeys(dns_ips6 + [ip for ip in seeds if ip not in v6_only]))
        if rest:
            probed += self._probe_candidates(host, rest, on_partial=publish)
        candidates = dns_ips + rest
        ok = [Line(ip, result[0], 0 if ip in dns_set else 1, result[1])
              for ip, result in probed if result is not None]
        # 内容校验：有的服务器「有响应」却并不提供这个域名的服务（例如主站服务器对下载请求只返回跳转）。
        # 403 / 429 是限流应答，同样说明这台服务器在为该域名服务。对指定了探测路径的域名，正确的内容一定是 200；
        # 其它域名以 DNS 给出的权威服务器的应答为准（权威服务器自己都不通时，无从比较，全部保留）。
        served_ok = (200, 403, 429)
        reference = 200 if host in PROBE_PATHS else next(
            (line.status for line in ok if line.rank == 0 and line.status in served_ok), None)
        served = [line for line in ok if line.status in served_ok] if reference else ok
        if len(served) < len(ok):
            self.log(f"{host}：剔除 {len(ok) - len(served)} 条不能正确提供该域名内容的线路")
        ok = served
        if not ok:
            with route.lock:
                route.ips = []
                route.tested_at = time.time()
                route.failures = 0
                route.empty_probes += 1
            # 运行时判定「按域名被阻断」：候选 IP 一个都握不上手，且这个域名在怀疑名单里。
            # 以前是写死的，换个网络环境会白白拿到 502；现在只有真的连不上才给出说明。
            if host in SNI_SUSPECT_HOSTS:
                self._sni_blocked[host] = SNI_SUSPECT_HOSTS[host]
                self.log(f"{host}：{SNI_SUSPECT_HOSTS[host]}", "warn")
            else:
                self.log(f"{host}：暂未找到可用线路，稍后会自动重试", "error")
            return
        self._sni_blocked.pop(host, None)
        # 之前测过速度的线路：这次只重新探测连通性，沿用原来的速度排序，不再把所有线路重新下载一遍
        # （连通性探测只做握手和很小的请求；线路快慢由定时复测和被动观测负责）。首次测速或重新测速时才比较下载速度。
        with route.lock:
            old = {line.ip: line for line in route.ips}
            if not fresh:
                for line in ok:
                    prev = old.get(line.ip)
                    if prev is not None and prev.score is not None:
                        line.ttfb, line.speed, line.score = prev.ttfb, prev.speed, prev.score
            ranked = not fresh and any(line.score is not None for line in ok)
            route.tested_at = time.time()
            route.failures = 0
            route.empty_probes = 0
            for line in ok:                    # 这次探测通了：解除它的停用与失败计数（失败可能只是刚才那阵抖动）
                route.cooldown.pop(line.ip, None)
                route.strikes.pop(line.ip, None)
            if ranked:
                ok.sort(key=_line_order)
                route.ips = ok
                route.live.clear()
            else:
                ok.sort(key=lambda line: line.latency)      # 比较下载速度之前的临时顺序：响应快的排前面
                route.ips = list(ok)
            route.cond.notify_all()
        self._note_first_line()
        if ranked:
            self.log(
                f"{host}：{len(ok)}/{len(candidates)} 条线路可以连通，最优 {ok[0].ip}（{self._describe(ok[0])}），"
                f"用时 {time.perf_counter() - started:.1f}s",
                "ok",
            )
            return
        rank_pool = sorted(ok, key=lambda line: line.latency)[:RERANK_LINES]
        self.log(f"{host}：{len(ok)}/{len(candidates)} 条线路可以连通，"
                 f"先比较响应最快的 {len(rank_pool)} 条下载速度…")
        self._rank(host, rank_pool)
        ok.sort(key=_line_order)
        with route.lock:
            route.ips = ok
            route.ranked_at = time.time()
            route.hits_at_rank = route.hits
            route.live.clear()
        self.log(
            f"{host}：{len(ok)} 条线路可用，最优 {ok[0].ip}（{self._describe(ok[0])}），"
            f"用时 {time.perf_counter() - started:.1f}s",
            "ok",
        )

    def _rank(self, host: str, lines: list[Line], use_cache: bool = True) -> None:
        """逐条比较打开页面的实际快慢，写入 line.score / line.speed / line.ttfb。同一族的域名近期测过的结果直接复用。

        use_cache=False 时忽略缓存强制重新下载测量（定时复测线路速度时使用）。
        先用较小的样本把全部线路过一遍（快），再对最好的几条做完整测速（准）。
        """
        family = family_of(host)
        with self._family_lock(family):           # 同一族域名同时只让一个做下载测速，其余等它测完后直接复用结果
            now = time.time()
            todo: list[Line] = []
            with self._speed_lock:
                for line in lines:
                    cached = self._speed_cache.get((family, line.ip)) if use_cache else None
                    if cached and now - cached[2] < SPEED_CACHE_TTL:
                        line.ttfb, line.speed, line.score = cached[0], cached[1], cached[3]
                    else:
                        line.ttfb = line.speed = line.score = None
                        todo.append(line)
            if not todo:
                return
            measure_host, path = host, probe_path(host)
            if family == "githubusercontent.com":
                # 这一族域名（头像、raw、发布包……）由同一批 CDN 节点提供：统一用 raw 上的一个文件测速，结果全族共用
                measure_host, path = SPEED_REFERENCE
            elif host in SPEED_PATHS:
                # 探测用的文件太小测不出速度（如 codeload 的 Hello-World 包）：下载测速换个大文件，只读前几十 KB
                path = SPEED_PATHS[host]
            elif path == "/" and family == "githubassets.com":
                path = self._discover_asset()
                if path is None:
                    self._note_degraded(host, "没能从 GitHub 首页找到可用的静态资源地址，本次只按响应延迟排序")
                    return       # 拿不到真实资源路径：这次先只按延迟排序，不把 404 当测速结果缓存
            statuses = self._measure(measure_host, todo, path, family, SPEED_FIRST_BYTES, SPEED_FIRST_SECONDS)
            # 同一条线路的快慢会随网络状况波动。对表现最好的几条再完整测一次、取较好的一次，避免被偶然的快慢误导。
            best = sorted((line for line in todo if line.score is not None), key=lambda line: line.score)[:RECHECK_LINES]
            if best:
                statuses = self._measure(measure_host, best, path, family) or statuses
            if any(line.score is not None for line in todo):
                self.degraded.pop(host, None)
                return
            # 一条线路都没测出速度：区分「样本资源真的失效了」和「样本本来就很短，测不出速度」。
            # 后者（例如 API 返回的极短 JSON）是正常情况，不该报警；以前这里会静默降级，用户只觉得「变慢了」。
            bad = sorted({s for s in statuses if s is not None and s != 200})
            if bad:
                self._note_degraded(host, f"测速样本 {measure_host}{path} 返回 HTTP {'/'.join(map(str, bad))}，"
                                          "本次只按响应延迟排序")
            else:
                self.degraded.pop(host, None)

    def _family_lock(self, family: str) -> threading.Lock:
        """按域名族取测速互斥锁。新增的加速域名（github.dev / ghcr.io 等）不在 SEED_IPS 里，要按需创建。"""
        with self.table_lock:
            lock = self._family_locks.get(family)
            if lock is None:
                lock = self._family_locks[family] = threading.Lock()
            return lock

    def _note_first_line(self) -> None:
        """记下「从进程启动到第一条可用线路就绪」的耗时（每个进程只记一次）。

        这是首屏体验最直接的指标：启动后浏览器的第一个请求能不能马上走加速，取决于第一条线路多久就绪。
        `--selftest` 会把它写进结果文件，方便对比改动前后的差别。
        """
        if self.first_line_seconds is not None:
            return
        self.first_line_seconds = time.perf_counter() - self.started_at
        self.log(f"首个可用线路已就绪（用时 {self.first_line_seconds:.1f}s）", "ok")

    def _note_degraded(self, host: str, reason: str) -> None:
        """记下「测速降级」的原因：界面上明确提示，而不是让用户只感觉到变慢。按域名记录（同一族的不同域名原因可能不同）。"""
        if self.degraded.get(host) == reason:
            return
        self.degraded[host] = reason
        self.log(f"{host}：{reason}", "warn")

    def _measure(self, host: str, lines: list[Line], path: str, family: str,
                 sample_bytes: int = SPEED_SAMPLE_BYTES,
                 sample_seconds: float = SPEED_SAMPLE_SECONDS) -> list[int | None]:
        """测一批线路的下载速度，返回各线路拿到的 HTTP 状态码（连不上为 None），供调用方判断样本是否失效。"""
        with ThreadPoolExecutor(max_workers=4) as pool:   # 每次同时测 4 条：既省时间，又尽量不让它们互相抢带宽
            results = list(pool.map(
                lambda line: _d().measure_line(host, line.ip, path, sample_bytes, sample_seconds), lines))
        for line, result in zip(lines, results):
            self._record(line, result, family)
        return [result[2] if result else None for result in results]

    def _record(self, line: Line, result, family: str) -> None:
        """记下一条线路的测速结果（测不出速度的结果也缓存，同族其它域名不必反复测同一条慢线路）。"""
        now = time.time()
        if result is None or not result[1]:
            line.ttfb, line.speed, line.score = (result[0] if result else None), None, None
            with self._speed_lock:
                self._speed_cache[(family, line.ip)] = (line.ttfb, None, now, None)
            return
        ttfb, speed = result[0], result[1]
        page_bytes = PAGE_BYTES_BY_FAMILY.get(family, PAGE_BYTES_DEFAULT)
        score = ttfb + page_bytes / 1024 / speed
        if line.score is None or score < line.score:      # 第二遍复测时保留更好的一次
            line.ttfb, line.speed, line.score = ttfb, speed, score
        with self._speed_lock:
            self._speed_cache[(family, line.ip)] = (line.ttfb, line.speed, now, line.score)

    def _discover_asset(self) -> str | None:
        """静态资源 CDN 的根路径没有内容可下载：从 GitHub 首页里找一个真实的脚本文件地址，用作测速样本。"""
        if self._asset_path:
            return self._asset_path
        route = self.route("github.com")
        ips: list[str] = []
        wait_until = time.perf_counter() + 3.0     # 预热期间最多等 3 秒，不阻塞静态资源测速
        while True:
            with route.lock:
                now = time.time()
                ips = [line.ip for line in route.ips if route.cooldown.get(line.ip, 0) < now][:3]
                if not ips and route.ips:
                    ips = [route.ips[0].ip]
                refreshing = route.refreshing
            if ips or not refreshing or time.perf_counter() >= wait_until:
                break
            time.sleep(0.2)
        for ip in ips:                             # 一条线路正好抖动就换下一条
            conn = _timed_connect("github.com", ip, 443, PROBE_TIMEOUT)
            if conn is None:
                continue
            try:
                conn.request("GET", "/", accept_encoding="identity")
                head = b""
                match = None
                deadline = time.perf_counter() + 5.0
                while not match and len(head) < 400_000:
                    remaining = deadline - time.perf_counter()
                    if remaining <= 0.05:
                        break
                    conn.sock.settimeout(min(remaining, 2.0))
                    try:
                        chunk = conn.read(65536)
                    except socket.timeout:
                        break
                    if not chunk:
                        break
                    head += chunk
                    match = re.search(rb"https://github\.githubassets\.com/assets/[^\"'\s>]+\.js", head)
                if match:
                    self._asset_path = "/" + match.group(0).decode("ascii").split("githubassets.com/", 1)[1]
                    break
            except (OSError, ssl.SSLError):
                pass
            finally:
                conn.close()
        return self._asset_path

    def _rerank(self, route: Route) -> None:
        """复测排名靠前的几条线路的下载速度（线路质量随时段变化），并把其余线路的速度标记为未知。

        只有评分比当前在用线路低 SWITCH_MARGIN 以上才切换，避免单次测量的随机波动导致来回切换。
        """
        with route.lock:
            lines = list(route.ips)
        if not lines:
            return
        active = route.active_line()
        previous = active.ip if active else lines[0].ip
        top = lines[:RERANK_LINES]
        for line in lines[RERANK_LINES:]:
            line.ttfb = line.speed = line.score = None
        self._rank(route.host, top, use_cache=False)      # 复测必须拿到当前的真实速度，不能复用缓存
        with route.lock:
            lines.sort(key=_line_order)
            now = time.time()
            cur = next((line for line in lines if line.ip == previous), None)
            if cur is not None and cur.score is not None and route.cooldown.get(cur.ip, 0) < now:
                challenger = next((line for line in lines if route.cooldown.get(line.ip, 0) < now), None)
                if challenger is not None and challenger is not cur and (
                        challenger.score is None
                        or _effective_score(challenger) > _effective_score(cur) * (1 - SWITCH_MARGIN)):
                    lines.remove(cur)                      # 新线路没有明显更快：保持原来的首选，不因噪声切换
                    lines.insert(0, cur)
            route.ips = lines
            route.ranked_at = now
            route.hits_at_rank = route.hits
            route.live.clear()                            # 旧样本对应的是复测前的排名，清空重新积累
            after = route.pick() or lines[0].ip
        if after != previous:
            best = next((line for line in lines if line.ip == after), lines[0])
            self.log(f"{route.host}：切换到更快的线路 {after}（{self._describe(best)}）", "ok")

    def observe(self, host: str, ip: str, speed: float) -> None:
        """记录真实代理连接上观测到的下载速度（被动测速，不产生额外流量）。

        样本带上线路上报的 IP：并行建连后连接不一定走首选线路，混在一起比较会误导「掉速」判断。
        """
        route = self.route(host)
        with route.lock:
            if not any(line.ip == ip for line in route.ips):
                return
        route.note_speed(time.time(), speed, ip)

    @staticmethod
    def _rerank_interval(route: Route, now: float) -> float | None:
        """有流量时，距上次比较下载速度多久后应该主动复测下载速度（返回 None 表示不需要定时复测）。

        - 当前线路的被动观测显示「突然掉速」：按最短间隔尽快复测，及时切到更快的线路；
        - 只按响应延迟排序的小接口类线路（测不出下载速度）：定时下载复测没有意义，靠 10 分钟一次的连通性复检更新延迟即可；
        - 其它情况按较长间隔定期复测，把主动测速的流量降到最低，不和正在加载的页面抢带宽。
        """
        active = route.active_line()
        if active is None:
            return RERANK_INTERVAL
        if active.speed is None:
            return None
        if route.live_dropped(now, active.ip):
            return RERANK_INTERVAL
        return RERANK_IDLE_INTERVAL

    def prewarm(self) -> None:
        """启动时并行预先测好常用域名的线路（含确认某些域名确实不通），这样浏览器的第一个请求不必等测速。

        不同域名族同时测；同一族内共享受限的探测结果与下载测速结果（见 _probe_candidates / _rank）。
        """
        started = time.perf_counter()
        threads: list[threading.Thread] = []
        try:
            # 先启动主站和静态资源（浏览器最先访问），再启动其余域名
            hosts = sorted(PREWARM_HOSTS, key=lambda h: 0 if family_of(h) in ("github.com", "githubassets.com") else 1)
            for host in hosts:
                route = self.route(host)
                if not self._begin(route):
                    continue
                t = threading.Thread(target=self._run_refresh, args=(route,), daemon=True)
                t.start()
                threads.append(t)
            for t in threads:
                t.join()
            self.log(f"预热完成：{len(threads)} 个域名，用时 {time.perf_counter() - started:.1f}s", "ok")
        except Exception:  # noqa: BLE001
            _d()._uncaught(self.log, "预热")
        finally:
            self.ready.set()

    def retest(self) -> None:
        """重新测速所有域名（界面「重新测速」）：清空速度缓存与共享探测结果，并行重新探测并比较下载速度。"""
        with self._speed_lock:
            self._speed_cache.clear()
        with self._probe_family_lock:
            self._probe_cache.clear()
        with self.table_lock:
            hosts = list(dict.fromkeys(list(PREWARM_HOSTS) + list(self.table.keys())))
        threads: list[threading.Thread] = []
        for host in hosts:
            route = self.route(host)
            if not self._begin(route):
                route.wait_ready(30.0)          # 正在测速：等它结束后再重新测
                if not self._begin(route):
                    continue
            with route.lock:
                route.ranked_at = 0.0
                route.hits_at_rank = route.hits
                route.live.clear()
            t = threading.Thread(target=self._run_refresh, args=(route, False, True), daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join()

    def maintain(self) -> None:
        """后台维护：线路表过期后重新测试连通性；有流量的域名定期复测下载速度；不通的域名到期后重试。

        巡检周期按 MAINTAIN_INTERVAL 收紧：线路波动很大（实测同一 IP 两次测量能差 8 倍），
        掉速后要尽快发现并切换，而不是等半分钟再看。
        """
        try:
            while True:
                time.sleep(MAINTAIN_INTERVAL)
                with self.table_lock:
                    routes = list(self.table.values())
                now = time.time()
                for route in routes:
                    if route.refreshing:
                        continue
                    if not route.ips:
                        if route.retry_due(now):
                            self._background_refresh(route)
                    elif now - route.tested_at >= ROUTE_TTL:
                        self._background_refresh(route)
                    elif route.hits > route.hits_at_rank:
                        interval = self._rerank_interval(route, now)
                        if interval is not None and now - route.ranked_at >= interval:
                            self._background_refresh(route, quick=True)
        except Exception:  # noqa: BLE001
            _d()._uncaught(self.log, "线路维护")
