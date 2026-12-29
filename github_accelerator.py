"""
GitHub 加速器 —— 纯 Python 标准库实现，无需管理员权限。

工作原理
  1. 在本机 127.0.0.1 启动一个 HTTP 代理，并（可选）把 Windows 系统代理指向它。
  2. 对 GitHub 相关域名：通过加密 DNS (DoH) 取回真实 IP，再逐个实测 TLS 握手与响应延迟，
     自动选择最快的线路，并保留一批备用 IP，遇到故障自动切换。
  3. 浏览器与 GitHub 之间的 TLS 握手数据在转发时按记录拆分，以避开基于握手指纹的连接干扰。
     全程不解密、不篡改流量，不安装任何证书——加密连接仍然是浏览器与 GitHub 端到端的。
  4. 非 GitHub 的流量一律原样直连。

命令行
  GitHubAccelerator.exe                 打开图形界面
  GitHubAccelerator.exe --port 8787     指定本地代理端口
  GitHubAccelerator.exe --headless      仅启动代理（不修改系统代理，供高级用户 / 测试使用）
  GitHubAccelerator.exe --selftest --out result.json   自动诊断并写出结果后退出
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import queue
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import winreg
import ctypes
from concurrent.futures import ThreadPoolExecutor

# 应用标识与网络参数都在 config.py 里（routes / pipe 也直接用它）。
from config import (APP_NAME, APP_VERSION, DEFAULT_PORT, USER_AGENT, ACCELERATED_SUFFIXES,
                    MODEL_DIRECT_SUFFIXES, ENABLE_IPV6,
                    SEED_IPS, PROBE_PATHS, probe_path, SPEED_REFERENCE, SPEED_PATHS, SPEED_CACHE_TTL,
                    PREWARM_HOSTS, SNI_SUSPECT_HOSTS, DIAG_URLS, ROUTE_TTL, RERANK_INTERVAL,
                    RERANK_IDLE_INTERVAL, RERANK_LINES, RECHECK_LINES, MAINTAIN_INTERVAL,
                    SPEED_SAMPLE_BYTES, SPEED_SAMPLE_SECONDS, SPEED_FIRST_BYTES, SPEED_FIRST_SECONDS,
                    PROBE_CACHE_TTL, SHARED_PROBE_FAMILY, SHARED_PROBE_HOST, PROBE_WORKERS,
                    PROBE_PATH_WAIT, SWITCH_MARGIN, RACE_LINES, RACE_DELAY, PAGE_BYTES_BY_FAMILY,
                    PAGE_BYTES_DEFAULT, LIVE_WINDOW, LIVE_SAMPLES, LIVE_MIN_SAMPLES, LIVE_DROP_RATIO,
                    METER_GAP, METER_MIN_BYTES, METER_MIN_ACTIVE, FAILED_RETRY_INTERVAL, COOLDOWN,
                    PROBE_TIMEOUT, CONNECT_TIMEOUT, SPLIT_DELAY, PORT_FALLBACK_TRIES,
                    PROXY_WATCH_INTERVAL, PROXY_WATCH_MAX_FIX,
                    UPDATE_REPO, UPDATE_CHECK_INTERVAL,
                    is_accelerated, is_model_host, family_of, seed_ips_for)

DATA_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "GitHubAccelerator")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
LOG_FILE = os.path.join(DATA_DIR, "app.log")


def resource_path(rel: str) -> str:
    """附带资源（图标等）的路径：打包后在 PyInstaller 的临时解压目录里，源码运行时相对本文件目录。"""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)



# 这两项会被界面与命令行修改（apply_settings / --no-split / 界面下拉框），所以留在主程序里，
# 由它按需传给 routes（探测时的握手拆分）与 pipe（转发时的拆分）。
SPLIT_ENABLED = True     # 是否启用握手拆分。拆分在部分网络里并非必要，可用 --no-split 或界面开关关掉做对照
SPLIT_STRATEGY = "classic"
# 握手拆分策略（TLS 记录层拆分是通用协议做法，本实现独立完成）：
#   classic —— 在 ClientHello 第一个字节后断开（旧行为，兼容性最好）
#   sni     —— 在 SNI 主机名字段开始处断开，把域名本身切到第二条记录里，对按域名做指纹的干扰更有效
#   multi   —— 在 SNI 前后各切一刀，拆成三条记录，干扰识别更需要重组完整 ClientHello
# 统计口径（split / intact）与策略名都在 handshake.py 里定义，界面与诊断代码无需改动。
from handshake import (SPLIT_STRATEGIES, HandshakeSplitter, note_split, split_stats,  # noqa: E402
                       _client_hello_sni_range)



DEFAULT_SETTINGS = {
    "proxy_mode": "pac",      # pac = 只让 GitHub 走本机代理（推荐）；global = 全局代理（兼容模式）
    "lock_line": "",          # 手动锁定的线路 IP（空 = 自动择优）
    "minimize_to_tray": True, # 关闭窗口时最小化到托盘而不是退出
    "split_handshake": True,  # 是否启用 TLS 握手拆分
    "split_strategy": "classic",   # 握手拆分策略：classic / sni / multi
    "auto_check_update": True,     # 启动时自动检查更新（每 24 小时最多一次）
    "update_repo": "",             # 覆盖 config.UPDATE_REPO 的 owner/repo（留空用内置值）
    "last_update_check": 0,        # 上次自动检查的时间戳
}

_settings_lock = threading.RLock()   # 可重入：save_settings 持锁后还要调 load_settings
_settings_cache: dict | None = None


def load_settings() -> dict:
    """读取用户设置（%APPDATA%\\GitHubAccelerator\\settings.json），缺失的键用默认值补齐。"""
    global _settings_cache
    with _settings_lock:
        if _settings_cache is None:
            data = {}
            try:
                with open(SETTINGS_FILE, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                data = {}
            _settings_cache = {**DEFAULT_SETTINGS, **data}
        return dict(_settings_cache)


def save_settings(**changes) -> dict:
    """更新并写回用户设置。写盘失败不影响本次运行（内存里的值仍然生效）。"""
    global _settings_cache
    with _settings_lock:
        current = load_settings()
        current.update(changes)
        _settings_cache = dict(current)
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(SETTINGS_FILE, "w", encoding="utf-8") as fh:
                json.dump(current, fh, ensure_ascii=False, indent=2)
        except OSError:
            pass
        return dict(current)


LOG_MAX_BYTES = 1024 * 1024     # 单个日志文件上限
LOG_BACKUPS = 3                 # 保留几份轮转日志
_log_lock = threading.Lock()


def file_log(message: str, level: str = "info") -> None:
    """把一条日志写进 %APPDATA%\\GitHubAccelerator\\app.log（带大小轮转）。

    界面里的日志只存在内存里，程序崩溃就全丢了；落盘后可以直接拿去排障。
    任何写盘失败都静默忽略——日志本身绝不能影响加速功能。
    """
    try:
        with _log_lock:
            os.makedirs(DATA_DIR, exist_ok=True)
            if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) >= LOG_MAX_BYTES:
                # 恰好保留 LOG_BACKUPS 份历史：先删掉最老的一份，其余依次后移，当前日志转存为 .1。
                # （旧实现从 i=LOG_BACKUPS 开始后移，会多留下一份 .{LOG_BACKUPS+1}。）
                oldest = f"{LOG_FILE}.{LOG_BACKUPS}"
                if os.path.exists(oldest):
                    try:
                        os.remove(oldest)
                    except OSError:
                        pass
                for i in range(LOG_BACKUPS - 1, 0, -1):
                    src = f"{LOG_FILE}.{i}"
                    if os.path.exists(src):
                        os.replace(src, f"{LOG_FILE}.{i + 1}")
                os.replace(LOG_FILE, f"{LOG_FILE}.1")
            with open(LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {level.upper():5s} {message}\n")
    except OSError:
        pass


def _uncaught(log, where: str) -> None:
    """线程里出现未预期的异常时写进日志，而不是让线程悄悄死掉。"""
    detail = traceback.format_exc().strip()
    log(f"{where}内部错误：" + detail.splitlines()[-1], "error")
    file_log(f"{where}内部错误：\n{detail}", "error")   # 落盘记完整 traceback，界面上只显示一行



# 具体实现分别在 handshake.py（记录拆分）与 doh.py（多源加密 DNS）里，都是纯标准库模块，可单独测试。
# 这里保留同名薄封装：默认策略、User-Agent 这类运行期配置仍由主程序决定，
# 界面上切换拆分策略后，新建连接立刻按新策略生效。
import doh as _doh                                       # noqa: E402
from handshake import split_first_handshake as _split_first_handshake   # noqa: E402


def split_first_handshake(data: bytes, strategy: str = "") -> list[bytes]:
    """按策略拆分 ClientHello；strategy 为空时用当前运行期策略。"""
    return _split_first_handshake(data, strategy or SPLIT_STRATEGY, SPLIT_STRATEGY)


def doh_query(domain: str) -> list[str]:
    """IPv4（A 记录）：多个 DoH 源并发查询，慢源不拖后腿，结果缓存一小段时间。"""
    return _doh.query(domain, "A", USER_AGENT)


def doh_query6(domain: str) -> list[str]:
    """IPv6（AAAA 记录）：拿到的是候选，能不能用仍由真实握手决定（线路层只采纳连通的地址）。"""
    return _doh.query(domain, "AAAA", USER_AGENT)

# 连通性探测、下载测速、线路排序、故障切换与后台巡检都在 routes.py 里。它不 import 主程序，
# 运行期需要的东西（加密 DNS、内置候选、测速函数、握手拆分设置、异常记录）由 configure 注入。
import routes  # noqa: E402
from routes import Line, Route, Routes, measure_line, probe_ip  # noqa: E402



def _recv_until(conn: socket.socket, marker: bytes, limit: int = 65536) -> bytes | None:
    buf = b""
    while marker not in buf and len(buf) < limit:
        chunk = conn.recv(8192)
        if not chunk:
            return None
        buf += chunk
    return buf if marker in buf else None
# 双向转发与被动测速在 pipe.py（select + 非阻塞 + 背压，理由见该模块文档）。
# 这里保留原来的模块级名字 _pipe：运行期设置按调用时的值传入，patch ga.SPLIT_ENABLED 仍然生效。
import pipe as _pipe_mod  # noqa: E402
from pipe import ConnMeter  # noqa: E402


def _pipe(client: socket.socket, upstream: socket.socket, split: bool, on_upstream_error=None,
          meter: ConnMeter | None = None) -> None:
    """双向转发（薄封装）：把当前的握手拆分设置传给 pipe.pipe。"""
    _pipe_mod.pipe(client, upstream, split, on_upstream_error, meter,
                   split_enabled=SPLIT_ENABLED, strategy=SPLIT_STRATEGY, split_delay=SPLIT_DELAY)



# 直连用的 DNS 解析结果缓存：global 模式下每个连接都要直连，若每次现解析（最多白等 wait 秒、还要起线程），
# 访问同一站点的多条连接会重复付出这份开销。按 (域名, 端口) 缓存成功的解析结果一小段时间；
# 解析失败不缓存（下次立即重试并走 DoH 兜底），避免把偶发的失败“钉死”。
DNS_CACHE_TTL = 60.0
_dns_cache: dict[tuple[str, int], tuple[float, list]] = {}
_dns_cache_lock = threading.Lock()


def _resolve(host: str, port: int, wait: float = 2.0) -> list[tuple]:
    """把域名解析成地址列表（带短时缓存）。系统解析超过 wait 秒仍无结果时（常见于被污染的域名），改用加密 DNS 的结果。"""
    key = (host.lower().rstrip("."), int(port))
    now = time.time()
    with _dns_cache_lock:
        entry = _dns_cache.get(key)
        if entry is not None and now - entry[0] < DNS_CACHE_TTL:
            return list(entry[1])
    result: dict[str, list] = {}

    def lookup():
        try:
            result["addrs"] = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        except OSError:
            result["addrs"] = []

    worker = threading.Thread(target=lookup, daemon=True)
    worker.start()
    worker.join(wait)
    infos = result.get("addrs")
    if is_model_host(host):
        # 模型站优先用加密 DNS，避免系统 DNS 污染把 huggingface.co 解析到错误地址。
        model_infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                       for ip in doh_query(host)]
        if ENABLE_IPV6:
            model_infos += [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, port, 0, 0))
                            for ip in doh_query6(host)]
        if model_infos:
            infos = model_infos + list(infos or [])
    if not infos:                                # 系统解析没有结果（域名被污染或解析失败）时改用加密 DNS 兜底
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in doh_query(host)]
        if ENABLE_IPV6:                          # 同时补上 IPv6 地址：本机有 IPv6 出口时往往更快更稳
            infos += [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, port, 0, 0))
                      for ip in doh_query6(host)]
    infos = infos or []
    if infos:
        with _dns_cache_lock:
            if len(_dns_cache) > 512:            # 简单上限：域名很多时顺手清掉过期项，避免无限增长
                for stale in [k for k, v in _dns_cache.items() if time.time() - v[0] >= DNS_CACHE_TTL]:
                    _dns_cache.pop(stale, None)
            _dns_cache[key] = (time.time(), list(infos))
    return list(infos)


def _connect_direct(host: str, port: int, timeout: float) -> socket.socket:
    """直连任意网站：所有解析出的地址（含 IPv4/IPv6）同时发起连接，谁先连上用谁，谁都不通就按超时失败。

    socket.create_connection 会逐个地址依次尝试，一个不通的 IPv6 地址就可能白等一个完整的超时时间。
    """
    addresses = []
    for family, typ, proto, _, addr in _resolve(host, port):
        item = (family, typ, proto, addr)
        if item not in addresses:
            addresses.append(item)
    if not addresses:
        raise OSError(f"cannot resolve {host}")
    pending = []
    for family, typ, proto, addr in addresses:
        sock = socket.socket(family, typ, proto)
        sock.setblocking(False)
        try:
            if sock.connect_ex(addr) in (0, errno.EINPROGRESS, errno.EWOULDBLOCK,
                                         getattr(errno, "WSAEWOULDBLOCK", errno.EWOULDBLOCK)):
                pending.append(sock)
            else:
                sock.close()
        except OSError:
            sock.close()
    deadline = time.perf_counter() + timeout
    try:
        while pending:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            _, writable, exceptional = select.select([], pending, pending, remaining)
            for sock in exceptional:
                pending.remove(sock)
                sock.close()
            for sock in writable:
                if sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0:
                    pending.remove(sock)
                    for other in pending:
                        other.close()
                    sock.setblocking(True)
                    try:
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except OSError:
                        pass
                    return sock
                pending.remove(sock)
                sock.close()
        raise OSError(f"cannot connect to {host}:{port}")
    finally:
        for sock in pending:
            try:
                sock.close()
            except OSError:
                pass


def _race_connect(ips: list[str], port: int, timeout: float, on_fail=None,
                  delay: float | None = None) -> tuple[socket.socket | None, str | None]:
    """阶梯式并行建连：先连排名最靠前的线路，连了 delay 秒还没连上才并行发起下一条。

    以前是一条一条串行试：首选线路建连慢或已经挂掉时，请求要白等一整个超时才换下一条。
    一开始就全部并发也不合适——建连快的不等于传输快，可能把评分最优的线路挤掉。
    阶梯式兼顾两头：首选正常时不会被打扰，首选卡住时最多多等 delay 秒。
    真正连不上的线路通过 on_fail 记入停用期；只是「慢」而落败的线路不算失败。
    """
    if not ips:
        return None, None
    delay = RACE_DELAY if delay is None else delay
    pending: dict[socket.socket, str] = {}
    started = 0

    def launch(ip: str) -> None:
        try:
            # IPv6 候选要用 AF_INET6 和四元地址组，否则 connect_ex 直接报错（等于白测一条线路）
            if ":" in ip:
                sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
                target = (ip, port, 0, 0)
            else:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                target = (ip, port)
            sock.setblocking(False)
            code = sock.connect_ex(target)
        except OSError:
            if on_fail:
                on_fail(ip)
            return
        if code in (0, errno.EINPROGRESS, errno.EWOULDBLOCK,
                    getattr(errno, "WSAEWOULDBLOCK", errno.EWOULDBLOCK)):
            pending[sock] = ip
        else:
            sock.close()
            if on_fail:
                on_fail(ip)

    deadline = time.perf_counter() + timeout
    launch(ips[0])
    started = 1
    try:
        while True:
            if not pending:
                if started >= len(ips):
                    return None, None
                launch(ips[started])
                started += 1
                continue
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            wait = min(remaining, delay) if started < len(ips) else remaining
            _, writable, exceptional = select.select([], list(pending), list(pending), wait)
            for sock in exceptional:
                ip = pending.pop(sock, None)
                sock.close()
                if ip and on_fail:
                    on_fail(ip)
            for sock in writable:
                ip = pending.get(sock)
                if sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0:
                    for other in list(pending):
                        if other is not sock:
                            other.close()
                    pending.clear()
                    sock.setblocking(True)
                    try:
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except OSError:
                        pass
                    return sock, ip
                pending.pop(sock, None)
                sock.close()
                if ip and on_fail:
                    on_fail(ip)
            if not writable and not exceptional and started < len(ips):
                launch(ips[started])          # 首选在 delay 内没连上：并行发起下一条
                started += 1
        for sock, ip in list(pending.items()):  # 超时：剩下的都算建连失败
            sock.close()
            if on_fail:
                on_fail(ip)
        return None, None
    finally:
        for sock in list(pending):
            try:
                sock.close()
            except OSError:
                pass


def _simple_response(conn: socket.socket, status: str, headers: str, body: str = "") -> None:
    data = body.encode("utf-8")
    head = f"HTTP/1.1 {status}\r\n{headers}Content-Length: {len(data)}\r\nConnection: close\r\n\r\n"
    conn.sendall(head.encode("ascii") + data)


def _parse_request(buf: bytes) -> tuple[str, str, str, dict[str, str]] | None:
    head = buf.split(b"\r\n\r\n", 1)[0].decode("latin-1")
    lines = head.split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) < 3:
        return None
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.strip().lower()] = value.strip()
    return parts[0], parts[1], parts[2], headers


def _https_redirect(host: str, port: int, target: str, method: str) -> bytes:
    netloc = host if port in (80, 443) else f"{host}:{port}"
    status = "301 Moved Permanently" if method in ("GET", "HEAD") else "308 Permanent Redirect"
    body = "" if method == "HEAD" else f'<html><body>Redirecting to <a href="https://{netloc}{target}">https://{netloc}{target}</a></body></html>'
    return (
        f"HTTP/1.1 {status}\r\nLocation: https://{netloc}{target}\r\n"
        f"Content-Type: text/html; charset=utf-8\r\nContent-Length: {len(body.encode())}\r\nConnection: close\r\n\r\n{body}"
    ).encode("utf-8")


# 代理转发明文请求时必须剥离的逐跳头（RFC 7230 §6.1）。这些头只对「本机代理 ↔ 单跳」有意义，
# 转发给目标服务器会暴露代理内部信息；其中 Proxy-Authorization 若被透传，还可能把代理凭据泄露给目标站。
# 注意：Transfer-Encoding 不在此列——我们按字节原样转发 body，删除它会让 chunked 编码无法解析。
_HOP_BY_HOP_HEADERS = frozenset((
    "connection", "proxy-connection", "proxy-authorization", "keep-alive", "te", "trailer", "upgrade",
))


def _clean_request_head(method: str, path: str, head: bytes) -> bytes:
    """重建要发给上游的明文请求头：请求行改成 origin-form，剥离逐跳头，Connection 统一改为 close。"""
    lines = head.decode("latin-1").split("\r\n")
    out = [f"{method} {path} {lines[0].rsplit(' ', 1)[-1]}"]
    for line in lines[1:]:
        if not line:
            continue
        key = line.split(":", 1)[0].strip().lower()
        if key in _HOP_BY_HOP_HEADERS:
            continue
        out.append(line)
    out.append("Connection: close")
    return ("\r\n".join(out) + "\r\n\r\n").encode("latin-1")



PAC_PATH = "/proxy.pac"


def pac_script(port: int, fallback: str = "") -> str:
    """生成 PAC 脚本：只有 GitHub 相关域名走本机代理，其它流量按 fallback（用户原有的手动代理）走。

    这是「仅加速 GitHub」模式的核心。系统代理改成写 AutoConfigURL 后，
    即使本程序崩溃或被杀，PAC 取不到，浏览器会退回原来的设置，最坏结果只是 GitHub 变慢，
    不会像全局代理那样让全系统断网。
    """
    conditions = " ||\n       ".join(
        f'host === "{s}" || dnsDomainIs(host, ".{s}")' for s in ACCELERATED_SUFFIXES)
    model_conditions = " ||\n       ".join(
        f'host === "{s}" || dnsDomainIs(host, ".{s}")' for s in MODEL_DIRECT_SUFFIXES)
    return (
        "// 由 GitHub 加速器自动生成，请勿手工修改。\n"
        "function FindProxyForURL(url, host) {\n"
        "  host = host.toLowerCase();\n"
        "  if (isPlainHostName(host) || shExpMatch(host, \"127.*\") || host === \"localhost\")\n"
        "    return \"DIRECT\";\n"
        f"  if ({model_conditions})\n"
        "    return \"DIRECT\";\n"
        f"  if ({conditions})\n"
        f"    return \"PROXY 127.0.0.1:{int(port)}; DIRECT\";\n"   # 本机代理连不上时退回直连，绝不比不开加速更糟
        f"  return \"{fallback or 'DIRECT'}\";\n"
        "}\n"
    )


def pac_url(port: int) -> str:
    return f"http://127.0.0.1:{int(port)}{PAC_PATH}"


def _is_our_pac(value: object) -> bool:
    """这个 AutoConfigURL 是不是本程序写的 PAC（任意端口）。

    PAC 路径固定为 /proxy.pac，且脚本只由本机的代理服务提供，所以「本机地址 + 该路径」就足以判定是自己留下的。
    不限定端口，才能把「上次用 --port 跑了 8788、这次默认 8787」留下的那份残留一并清理掉。
    """
    text = str(value or "").strip()
    if not text:
        return False
    if "://" not in text:                 # 注册表里也可能只写了 127.0.0.1:8787/proxy.pac
        text = "http://" + text
    try:
        parts = urllib.parse.urlsplit(text)
        return (parts.scheme == "http"
                and (parts.hostname or "").lower() in ("127.0.0.1", "localhost")
                and parts.path == PAC_PATH)
    except ValueError:
        return False


def _current_manual_proxy() -> str:
    """读注册表里现有的手动代理，转成 PAC 用的代理串（PAC 模式下不改动它，只在脚本里引用）。"""
    try:
        current = SystemProxy._read()
    except OSError:
        return ""
    if not current.get("ProxyEnable"):
        return ""
    return _proxy_server_to_pac(str(current.get("ProxyServer") or ""))


class ProxyServer:
    def __init__(self, port: int, routes: Routes, log):
        self.routes = routes
        self.log = log
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.port = self._bind(port)         # 被占用时自动顺延，实际端口以 self.port 为准
        except OSError:
            self.sock.close()                    # 一段端口全被占用：先关掉试探用的套接字，再把错误抛给调用方
            raise
        self.sock.listen(128)
        self.running = True
        self._warned_blocked: set[str] = set()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)

    def _bind(self, port: int) -> int:
        """在 127.0.0.1 上监听：只对外提供本机地址，不开放到局域网。

        端口被占用（上次没退干净、其它本地代理工具、系统保留端口）时顺延试探 port+1…port+PORT_FALLBACK_TRIES，
        而不是直接让用户去改命令行参数；全部失败才抛 OSError，由调用方提示。
        """
        last: OSError | None = None
        for candidate in range(int(port), int(port) + PORT_FALLBACK_TRIES + 1):
            try:
                self.sock.bind(("127.0.0.1", candidate))
                if candidate != port:
                    self.log(f"本地端口 {port} 已被占用，自动改用 {candidate}", "warn")
                return candidate
            except OSError as exc:
                last = exc
        raise last or OSError(errno.EADDRINUSE, f"无法监听 127.0.0.1:{port}")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.running = False
        try:
            self.sock.close()
        except OSError:
            pass

    def _accept_loop(self):
        try:
            while self.running:
                try:
                    conn, _ = self.sock.accept()
                except OSError:
                    return
                threading.Thread(target=self._handle, args=(conn,), daemon=True).start()
        except Exception:  # noqa: BLE001
            _uncaught(self.log, "代理服务")

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(30)
            buf = _recv_until(conn, b"\r\n\r\n")
            if buf is None:
                return
            head, _, rest = buf.partition(b"\r\n\r\n")
            parsed = _parse_request(buf)
            if parsed is None:
                _simple_response(conn, "400 Bad Request", "")
                return
            method, target, _version, headers = parsed
            if method == "CONNECT":
                self._handle_connect(conn, target)
                return
            if self._serve_pac(conn, method, target, headers):
                return
            self._handle_plain(conn, method, target, headers, head + b"\r\n\r\n", rest)
        except (OSError, ValueError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _serve_pac(self, conn: socket.socket, method: str, target: str, headers: dict) -> bool:
        """把自动配置脚本（PAC）发给本机：系统代理的 AutoConfigURL 指向的就是这个地址。

        只对本机回环地址的 /proxy.pac 请求应答，不代理任何其它内容。
        """
        path = target
        if target.startswith("http://"):
            parsed = urllib.parse.urlsplit(target)
            if (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost"):
                return False
            path = parsed.path or "/"
        elif (headers.get("host", "").split(":", 1)[0].lower() not in ("127.0.0.1", "localhost")):
            return False
        if path.split("?", 1)[0] != PAC_PATH:
            return False
        if method not in ("GET", "HEAD"):
            _simple_response(conn, "405 Method Not Allowed", "")
            return True
        body = pac_script(self.port, _current_manual_proxy())
        head = ("HTTP/1.1 200 OK\r\n"
                "Content-Type: application/x-ns-proxy-autoconfig\r\n"
                "Cache-Control: no-store\r\n"
                f"Content-Length: {len(body.encode('utf-8'))}\r\n"
                "Connection: close\r\n\r\n")
        conn.sendall(head.encode("ascii") + (b"" if method == "HEAD" else body.encode("utf-8")))
        return True

    def _connect_accelerated(self, host: str, port: int):
        """连接上游：同时向排名靠前的几条线路发起连接，取最先连上的一条。

        线路表还没有可用线路时仍走原来的「取一条、失败换下一条」，保证首次测速期间也能用。
        """
        ips = self.routes.race_ips(host)
        if ips:
            self.routes.note_hit(host)     # 并行建连绕过了 route.take()，这里补记一次使用次数
            return _race_connect(ips, port, CONNECT_TIMEOUT,
                                 on_fail=lambda bad: self.routes.report_failure(host, bad))
        tried: list[str] = []
        for _ in range(3):
            ip = self.routes.get_ip(host)
            if ip is None or ip in tried:
                return None, None
            tried.append(ip)
            try:
                sock = socket.create_connection((ip, port), timeout=CONNECT_TIMEOUT)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                return sock, ip
            except OSError:
                self.routes.report_failure(host, ip)
        return None, None

    def _handle_connect(self, conn: socket.socket, target: str) -> None:
        host, _, port_s = target.rpartition(":")
        port = int(port_s) if port_s.isdigit() else 443
        host = host.strip("[]")
        upstream, ip = None, None
        if is_accelerated(host) and port == 443:
            blocked = self.routes.sni_blocked_reason(host)
            if blocked is not None:
                if host not in self._warned_blocked:
                    self._warned_blocked.add(host)
                    self.log(f"{host}：{blocked}", "warn")
                _simple_response(
                    conn, "502 Bad Gateway", "Content-Type: text/plain; charset=utf-8\r\n",
                    f"GitHub 加速器：{blocked}\n",
                )
                return
            upstream, ip = self._connect_accelerated(host, port)
            if upstream is None:
                # 没有可用线路时退回直连：加速器不应该比「不开加速」更糟。
                # 拿不到线路的常见原因是新加的域名暂时没有候选 IP，或测速还没跑完。
                try:
                    upstream = _connect_direct(host, port, CONNECT_TIMEOUT)
                except OSError:
                    upstream = None
                if upstream is None:
                    _simple_response(
                        conn, "502 Bad Gateway", "Content-Type: text/plain; charset=utf-8\r\n",
                        f"GitHub 加速器：暂时没有找到 {host} 的可用线路，直连也不通。\n"
                        "请稍后重试，或在加速器窗口中点击「重新测速」。\n",
                    )
                    return
                if host not in self._warned_blocked:
                    self._warned_blocked.add(host)
                    self.log(f"{host}：暂无可用线路，已临时改为直连（不加速）", "warn")
        else:
            try:
                upstream = _connect_direct(host, port, CONNECT_TIMEOUT)
            except OSError:
                _simple_response(conn, "502 Bad Gateway", "", f"Cannot reach {host}\n")
                return
        meter = ConnMeter() if ip else None
        try:
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            report = (lambda: self.routes.report_failure(host, ip)) if ip else None
            _pipe(conn, upstream, bool(ip), report, meter)
        finally:
            for sock in (conn, upstream):
                try:
                    sock.close()
                except OSError:
                    pass
            if meter is not None and ip:
                try:
                    speed = meter.speed()
                    if speed:
                        self.routes.observe(host, ip, speed)
                except Exception:  # noqa: BLE001  被动测速失败不影响转发
                    pass

    def _handle_plain(self, conn, method, target, headers, head: bytes, rest: bytes) -> None:
        if target.startswith("http://"):
            parsed = urllib.parse.urlsplit(target)
            host = parsed.hostname or ""
            port = parsed.port or 80
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
        else:
            host = headers.get("host", "")
            port = 80
            if host.count(":") == 1 and host.rsplit(":", 1)[1].isdigit():
                host, port_s = host.rsplit(":", 1)
                port = int(port_s)
            path = target or "/"
        if not host:
            _simple_response(conn, "400 Bad Request", "", "Missing host\n")
            return
        if is_accelerated(host) and port == 80:
            # GitHub 的明文 HTTP 只会跳转到 HTTPS，这里直接在本机应答，避免明文请求出门
            conn.sendall(_https_redirect(host, port, path, method))
            return
        request = _clean_request_head(method, path, head)
        ip = self.routes.get_ip(host) if is_accelerated(host) else None
        try:
            if ip:
                upstream = socket.create_connection((ip, port), timeout=CONNECT_TIMEOUT)
            else:
                upstream = _connect_direct(host, port, CONNECT_TIMEOUT)
        except OSError:
            _simple_response(conn, "502 Bad Gateway", "", f"Cannot reach {host}\n")
            return
        try:
            upstream.settimeout(None)
            upstream.sendall(request)
            if rest:
                upstream.sendall(rest)
            _pipe(conn, upstream, False)
        finally:
            try:
                upstream.close()
            except OSError:
                pass



_INTERNET_SETTINGS = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
_PROXY_KEYS = ("ProxyEnable", "ProxyServer", "ProxyOverride", "AutoConfigURL")


def _wininet_refresh() -> None:
    for _ in range(2):
        ctypes.windll.wininet.InternetSetOptionW(None, 39, None, 0)   # INTERNET_OPTION_SETTINGS_CHANGED
        ctypes.windll.wininet.InternetSetOptionW(None, 37, None, 0)   # INTERNET_OPTION_REFRESH


def _proxy_server_to_pac(value: str) -> str:
    """把注册表里的 ProxyServer 值转成 PAC 里可用的代理串（用于保留用户原有的手动代理）。

    ProxyServer 可能是「127.0.0.1:7890」，也可能是「http=host:port;https=host:port」这种分协议写法。
    分协议写法优先取 https 那一项（PAC 里要代理的是 https 流量），没有再退到 http，最后才用无协议的那项。
    """
    if not value:
        return ""
    by_scheme: dict[str, str] = {}
    plain = ""
    for item in (part.strip() for part in str(value).split(";")):
        if not item:
            continue
        scheme, sep, rest = item.partition("=")
        if sep:
            by_scheme[scheme.strip().lower()] = rest.strip()
        elif not plain:
            plain = item
    chosen = by_scheme.get("https") or by_scheme.get("http") or plain
    if not chosen or ":" not in chosen:
        return ""
    host, _, port = chosen.rpartition(":")
    host, port = host.strip().strip("[]"), port.strip()
    if not host or not port.isdigit():
        return ""
    return f"PROXY {host}:{port}"


class SystemProxy:
    """接管 / 还原 Windows 系统代理。

    两种模式：
      pac    —— 只把 AutoConfigURL 指向本机的 PAC 脚本，只有 GitHub 域名走代理（推荐）。
                本程序崩溃或被杀时，PAC 取不到，浏览器自动直连，最坏结果只是 GitHub 变慢。
      global —— 传统做法：ProxyEnable=1 + ProxyServer 指向本机，所有流量都走代理。
                进程异常退出时会导致全系统断网，仅作为兼容模式保留。
    """

    def __init__(self, port: int, log, mode: str = "pac"):
        self.port = int(port)
        self.server = f"127.0.0.1:{self.port}"
        self.pac = pac_url(self.port)
        self.mode = mode if mode in ("pac", "global") else "pac"
        self.log = log
        os.makedirs(DATA_DIR, exist_ok=True)
        self.backup_file = os.path.join(DATA_DIR, "proxy_backup.json")

    @staticmethod
    def backup_port(default: int = DEFAULT_PORT) -> int:
        """备份里记录的本程序端口。异常退出后要按这个端口去还原系统代理，
        否则用 --port 跑过的实例会修不回来（旧版本备份没有该字段，回退默认端口）。"""
        try:
            with open(os.path.join(DATA_DIR, "proxy_backup.json"), "r", encoding="utf-8") as fh:
                data = json.load(fh)
            port = int(data.get("_port") or default)
            return port if 1 <= port <= 65535 else default
        except (OSError, ValueError, TypeError, AttributeError):
            return default

    @staticmethod
    def _read() -> dict[str, object]:
        values: dict[str, object] = {}
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS) as key:
            for name in _PROXY_KEYS:
                try:
                    values[name] = winreg.QueryValueEx(key, name)[0]
                except FileNotFoundError:
                    values[name] = None
        return values

    @staticmethod
    def _write(name: str, value) -> None:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS, 0, winreg.KEY_SET_VALUE) as key:
            if value is None:
                try:
                    winreg.DeleteValue(key, name)
                except FileNotFoundError:
                    pass
            elif name == "ProxyEnable":
                winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, int(value))
            else:
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, str(value))

    def _backup(self) -> dict | None:
        try:
            with open(self.backup_file, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def _owns(self, current: dict[str, object]) -> bool:
        """当前系统代理设置是不是本程序写的（两种模式都算，PAC 不论端口）。"""
        return current["ProxyServer"] == self.server or _is_our_pac(current["AutoConfigURL"])

    def enable(self) -> None:
        current = self._read()
        if not self._owns(current):                         # 只在首次接管时备份，避免把「我们自己」备份进去
            with open(self.backup_file, "w", encoding="utf-8") as fh:
                json.dump({**current, "_port": self.port, "_mode": self.mode}, fh)  # _port/_mode 不在 _PROXY_KEYS 里，还原时会被忽略
            self.log("已备份原来的系统代理设置，关闭加速时会自动还原")
        if self.mode == "pac":
            # 只写 AutoConfigURL，完全不动用户原有的手动代理设置：
            # PAC 取不到时（程序崩溃 / 被杀）系统会退回原来的设置，最坏只是 GitHub 变慢。
            self._write("AutoConfigURL", self.pac)
            if current["AutoConfigURL"] and not _is_our_pac(current["AutoConfigURL"]):
                self.log("检测到系统原有自动配置脚本(PAC)，已暂时替换为本程序的脚本，关闭加速时恢复", "warn")
            if current["ProxyEnable"] and current["ProxyServer"]:
                self.log("检测到系统原有手动代理，非 GitHub 流量仍走它（已写进 PAC 脚本）", "warn")
            self.log(f"已开启「仅加速 GitHub」：只有 GitHub 域名走本机代理，其它网站不受影响（{self.pac}）", "ok")
        else:
            override = current["ProxyOverride"] or "<local>;localhost;127.*"
            self._write("ProxyEnable", 1)
            self._write("ProxyServer", self.server)
            self._write("ProxyOverride", override)
            if current["AutoConfigURL"]:
                self._write("AutoConfigURL", None)          # 自动配置脚本(PAC)的优先级高于手动代理，需要暂时移除
                self.log("检测到系统启用了自动配置脚本(PAC)，已暂时停用，关闭加速时恢复", "warn")
            self.log(f"已开启「全局代理」：所有流量都走本机代理 {self.server}（本程序异常退出时会导致全系统断网）", "warn")
        _wininet_refresh()

    def disable(self, force: bool = False) -> None:
        """还原系统代理。force=False 时先确认「当前设置还是我们写的」再还原，
        避免加速期间用户/其它代理软件改过设置、退出时把别人的配置覆盖掉。"""
        backup = self._backup()
        current = self._read()
        owned = self._owns(current)
        if backup and (owned or force):
            for name in _PROXY_KEYS:
                self._write(name, backup.get(name))
            try:
                os.remove(self.backup_file)
            except OSError:
                pass
            self.log("已还原系统代理设置")
        elif backup and not owned:
            try:
                os.remove(self.backup_file)                 # 备份已失效（设置被别人改过），丢掉但不动别人的配置
            except OSError:
                pass
            self.log("系统代理已被其它程序修改，为避免覆盖其设置，未做还原", "warn")
        elif owned:
            if _is_our_pac(current["AutoConfigURL"]):
                self._write("AutoConfigURL", None)
            if current["ProxyServer"] == self.server:
                self._write("ProxyEnable", 0)
            self.log("已关闭系统代理")
        _wininet_refresh()

    def repair_stale(self) -> None:
        """上次异常退出（如被强制结束）时，系统代理可能仍指向本程序；启动时自动修复。

        判定不只比当前端口：改过端口（--port 或端口被占用后顺延）留下的旧 PAC 也要清掉，
        否则它会一直指向一个已经没人监听的端口，浏览器访问 GitHub 会先卡在超时上。
        """
        current = self._read()
        if self._owns(current) or _is_our_pac(current["AutoConfigURL"]):
            self.disable(force=True)
            self.log("检测到上次未正常关闭，已自动修复系统代理设置", "warn")

    def drifted(self) -> str:
        """加速期间巡检：系统代理是否还被本程序接管。返回空字符串表示正常，否则返回走样的具体情况。

        别的代理软件在后台改写系统代理是实测最常见的问题——用户看到的就是「昨天还好好的，今天 GitHub 打不开」。
        这里只做判断，恢复动作交给界面（要记日志、还要限次数，避免和别的软件来回抢）。
        """
        try:
            current = self._read()
        except OSError:
            return ""
        if self.mode == "pac":
            if _is_our_pac(current["AutoConfigURL"]):
                return ""
            return f"自动配置脚本已变成 {current['AutoConfigURL'] or '（空）'}"
        if current["ProxyServer"] == self.server and int(current["ProxyEnable"] or 0):
            return ""
        return f"手动代理已变成 {current['ProxyServer'] or '（空）'}"


class GitProxy:
    """为 Git 命令行自动设置 / 还原代理。

    Git 不读取 Windows 系统代理（也不读 PAC），需要单独配置。开启加速时写入本机代理并在关闭/退出时自动还原，
    首次接管前会备份原有值（如公司/团队代理），避免覆盖用户自己的配置。

    pac 模式下只写「按 URL 限定」的键（http.https://github.com.proxy），
    这样 clone 其它托管平台（GitLab、自建仓库等）时不会被迫走本机代理，
    本程序崩溃也不会让这些仓库拉不下来；global 模式才写全局 http.proxy / https.proxy。
    """

    KEYS = ("http.proxy", "https.proxy")
    URL_KEYS = (
        "http.https://github.com.proxy",
        "http.https://gist.github.com.proxy",
        "http.https://raw.githubusercontent.com.proxy",
        "http.https://codeload.github.com.proxy",
    )

    def __init__(self, port: int, log, mode: str = "pac"):
        self.port = int(port)
        self.server = f"http://127.0.0.1:{self.port}"
        self.mode = mode if mode in ("pac", "global") else "pac"
        self.log = log
        os.makedirs(DATA_DIR, exist_ok=True)
        self.backup_file = os.path.join(DATA_DIR, "git_proxy_backup.json")

    @property
    def active_keys(self) -> tuple[str, ...]:
        return self.URL_KEYS if self.mode == "pac" else self.KEYS

    @staticmethod
    def _git(*args, capture: bool = False):
        return subprocess.run(["git", *args], capture_output=capture, text=True,
                              timeout=10, creationflags=0x08000000, check=False)

    def _available(self) -> bool:
        try:
            return self._git("--version", capture=True).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _get(self, key: str):
        try:
            proc = self._git("config", "--global", "--get", key, capture=True)
            if proc.returncode == 0:
                return proc.stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            pass
        return None

    def _set(self, key: str, value: str) -> None:
        self._git("config", "--global", key, value)

    def _unset(self, key: str) -> None:
        self._git("config", "--global", "--unset", key)        # 键不存在时返回非 0，忽略

    def _read_backup(self):
        try:
            with open(self.backup_file, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def enable(self) -> bool:
        if not self._available():
            self.log("未检测到 git 命令行，跳过 Git 代理自动配置（需要时可用「复制 Git 配置」手动设置）", "warn")
            return False
        all_keys = tuple(dict.fromkeys(self.KEYS + self.URL_KEYS))
        if self._read_backup() is None:                        # 仅在首次接管时备份原值，避免把「我们自己」备份进去
            backup = {key: self._get(key) for key in all_keys}
            backup["_port"] = self.port                         # 异常退出后按这个端口判断「是不是我们写的」
            backup["_mode"] = self.mode
            try:
                with open(self.backup_file, "w", encoding="utf-8") as fh:
                    json.dump(backup, fh, ensure_ascii=False)
            except OSError:
                pass
        for key in self.active_keys:
            self._set(key, self.server)
        if self.mode == "pac":
            self.log(f"已为 Git 命令行配置代理（仅 GitHub 域名）：{self.server}（关闭加速时自动还原）", "ok")
        else:
            self.log(f"已为 Git 命令行配置代理（全部仓库）：{self.server}（关闭加速时自动还原）", "ok")
        return True

    def disable(self, force: bool = False) -> None:
        backup = self._read_backup()
        if not self._available():
            if backup is not None:
                self.log("未检测到 git 命令行，无法自动还原 Git 代理", "warn")
            return
        all_keys = tuple(dict.fromkeys(self.KEYS + self.URL_KEYS))
        if backup is None:
            # 无备份：仅清理仍指向本工具的残留配置（例如上次异常退出后留下的）
            cleaned = False
            for key in all_keys:
                if self._get(key) == self.server:
                    self._unset(key)
                    cleaned = True
            if cleaned:
                self.log("已清理残留的 Git 代理配置（Git 代理曾指向本工具）")
            return
        skipped = []
        for key in all_keys:
            current = self._get(key)
            if not force and current is not None and current != self.server:
                skipped.append(key)                            # 加速期间用户自己改过这项，不覆盖
                continue
            if key not in backup and current != self.server:
                continue                                        # 这项我们从没写过，也没残留，别碰
            orig = backup.get(key)
            if orig:
                self._set(key, orig)
            else:
                self._unset(key)
        try:
            os.remove(self.backup_file)
        except OSError:
            pass
        if skipped:
            self.log(f"已还原 Git 代理配置（{', '.join(skipped)} 在加速期间被手动改过，已保留你的设置）", "warn")
        else:
            self.log("已还原 Git 命令行代理配置")

    def repair_stale(self) -> None:
        """异常退出后：若上次留下了备份，则把 Git 代理还原成开启前的值。"""
        if self._read_backup() is not None:
            self.disable(force=True)
            self.log("检测到上次未正常关闭，已自动还原 Git 命令行代理", "warn")


def _repair_stale_proxies(log=None) -> None:
    """卸载 / 兜底修复：按备份里记录的端口还原系统代理，并还原 Git 命令行代理。

    端口必须从备份里读，用默认端口去比对会漏掉 --port 跑过的实例。
    两种模式都试一遍：备份里记的是哪种模式就用哪种，缺字段时按默认模式处理。"""
    log = log or (lambda *_a, **_k: None)
    port = SystemProxy.backup_port()
    for cls in (SystemProxy, GitProxy):
        for mode in ("pac", "global"):
            try:
                cls(port, log, mode).repair_stale()
            except Exception:  # noqa: BLE001
                pass


_SINGLE_INSTANCE_NAME = "Local\\GitHubAccelerator_SingleInstance"


def _acquire_single_instance():
    """获取单实例互斥量。返回句柄表示拿到锁；返回 None 表示已有实例在运行；异常时放行（返回 True）。"""
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, _SINGLE_INSTANCE_NAME)
        if not handle:
            return True
        if kernel32.GetLastError() == 183:                     # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return None
        return handle
    except Exception:  # noqa: BLE001  拿不到锁机制时不应影响正常启动
        return True



# 镜像站：在 GitHub 原始下载链接前加前缀，由镜像代为下载再转发（支持 release 附件、archive 压缩包、raw 文件）。
# 本工具直连 GitHub 下载时每个域名还是一条连接，晚高峰单连接只有十几到几十 KB/s；镜像站走它们自己的线路，
# 往往更快。每次使用前实测各镜像的响应速度挑最快的；镜像都不可用时回退原始链接（由本工具代理直连 GitHub）。
MIRROR_PREFIXES = (
    ("gh-proxy.com", "https://gh-proxy.com/"),
    ("gh.monlor.com", "https://gh.monlor.com/"),
    ("ghproxy.net", "https://ghproxy.net/"),
    ("gh.ddlc.top", "https://gh.ddlc.top/"),
    ("ghfast.top", "https://ghfast.top/"),
)
GITHUB_DOWNLOAD_HOSTS = ("github.com", "www.github.com", "raw.githubusercontent.com", "codeload.github.com",
                         "gist.githubusercontent.com", "objects.githubusercontent.com",
                         "release-assets.githubusercontent.com")   # 新版 Release 附件直链域名（302 到 objects）
_DOWNLOAD_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
_direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 镜像测速直连，不走本机代理


def _blob_to_raw(url: str) -> str:
    """把 github.com 上的网页文件地址（/blob/）换成 raw.githubusercontent.com 的原始文件地址。"""
    parts = urllib.parse.urlsplit(url)
    if (parts.hostname or "").lower() not in ("github.com", "www.github.com"):
        return url
    seg = parts.path.lstrip("/").split("/")
    if len(seg) >= 5 and seg[2] == "blob":
        raw = f"https://raw.githubusercontent.com/{seg[0]}/{seg[1]}/" + "/".join(seg[3:])
        if parts.query:
            raw += "?" + parts.query
        return raw
    return url


def download_candidates(url: str, extra_prefixes=None,
                        routes: list[tuple[str, str]] | None = None) -> list[tuple[str, str]]:
    """给一个 GitHub 链接生成候选下载地址：[(通道说明, 地址), ...]，第一项是原始链接。

    支持 release 附件、archive 压缩包、raw 原始文件；/blob/ 网页地址会自动换成 raw 地址。
    routes：线路池（[(名称, 前缀), ...]，前缀为空表示直连，由「原始地址」代表）。默认用内置镜像表。
    extra_prefixes：用户自定义的加速前缀（如 "https://ghproxy.cc/"），一并生成候选。
    """
    url = (url or "").strip()
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or (parts.hostname or "").lower() not in GITHUB_DOWNLOAD_HOSTS:
        return []
    url = _blob_to_raw(url)
    out = [("原始地址", url)]
    raw = urllib.parse.urlsplit(url)
    if (raw.hostname or "").lower() == "raw.githubusercontent.com":
        seg = raw.path.lstrip("/").split("/")
        if len(seg) >= 4:                        # jsDelivr 只代理单个文件（上限 20MB），适合 raw 文件
            cdn = f"https://cdn.jsdelivr.net/gh/{seg[0]}/{seg[1]}@{seg[2]}/" + "/".join(seg[3:])
            out.append(("jsDelivr", cdn))
    for name, prefix in (MIRROR_PREFIXES if routes is None else routes):
        p = (prefix or "").strip()
        if not p:                                # 空前缀 = 直连，已经由「原始地址」覆盖
            continue
        if not p.lower().startswith(("http://", "https://")):
            p = "https://" + p
        if not p.endswith("/"):
            p += "/"
        if any(p + url == link for _n, link in out):      # 与已有通道重复则跳过
            continue
        out.append((name or urllib.parse.urlsplit(p).hostname or p, p + url))
    for prefix in (extra_prefixes or []):
        p = (prefix or "").strip()
        if not p:
            continue
        if not p.lower().startswith(("http://", "https://")):
            p = "https://" + p
        if not p.endswith("/"):
            p += "/"
        host = urllib.parse.urlsplit(p).hostname or p
        if any(link.startswith(p) for _name, link in out):       # 与已有通道重复则跳过
            continue
        out.append((f"自定义·{host}", p + url))
    return out


def probe_download(url: str, timeout: float = 15.0, read_seconds: float = 5.0) -> dict:
    """实测一个下载地址的速度：最多读 64KB 就断开（不会真的下载整个文件），返回响应速度（KB/s）。"""
    info = {"url": url, "ok": False, "speed": 0.0, "status": None, "error": ""}
    started = time.perf_counter()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _DOWNLOAD_UA, "Range": "bytes=0-65535"})
        with _direct_opener.open(req, timeout=timeout) as resp:
            info["status"] = resp.status
            first = resp.read(16384)             # 镜像有时要等几秒才回第一批数据，这里单独等
            received = len(first)
            read_until = time.perf_counter() + read_seconds
            while received < 65536 and time.perf_counter() < read_until:
                chunk = resp.read(16384)
                if not chunk:
                    break
                received += len(chunk)
            elapsed = max(time.perf_counter() - started, 1e-3)
            if resp.status >= 400:
                info["error"] = f"HTTP {resp.status}"
            elif received == 0:
                info["error"] = "没有返回数据"
            else:
                info["ok"] = True
                info["speed"] = received / elapsed / 1024
    except urllib.error.HTTPError as exc:
        info["status"] = exc.code
        info["error"] = f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"{type(exc).__name__}: {str(exc)[:60]}"
    return info


def choose_download(candidates: list[tuple[str, str]], log=None) -> tuple[str, str, list[tuple]]:
    """并发实测各镜像通道，返回 (通道说明, 最快地址, 测速明细)；都不可用时回退原始链接。"""
    if len(candidates) <= 1:
        return candidates[0][0], candidates[0][1], []
    probes = candidates[1:]
    with ThreadPoolExecutor(max_workers=len(probes)) as pool:
        results = list(pool.map(lambda item: probe_download(item[1]), probes))
    rows = []
    for (name, link), res in zip(probes, results):
        rows.append((name, link, res))
        if log:
            if res["ok"]:
                log(f"  {name}：{res['speed']:.1f} KB/s", "ok")
            else:
                log(f"  {name}：不可用（{res['error']}）", "warn")
    usable = [row for row in rows if row[2]["ok"]]
    if not usable:
        return candidates[0][0], candidates[0][1], rows
    best = max(usable, key=lambda row: row[2]["speed"])
    return best[0], best[1], rows



def diagnose(port: int) -> list[dict]:
    proxy_url = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    results = []
    for name, url in DIAG_URLS:
        started = time.perf_counter()
        try:
            with opener.open(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=30) as resp:
                resp.read(65536)
                results.append({"name": name, "url": url, "ok": 200 <= resp.status < 400, "status": resp.status,
                                "seconds": round(time.perf_counter() - started, 2)})
        except urllib.error.HTTPError as exc:  # type: ignore[attr-defined]
            results.append({"name": name, "url": url, "ok": True, "status": exc.code,
                            "seconds": round(time.perf_counter() - started, 2)})
        except Exception as exc:  # noqa: BLE001
            results.append({"name": name, "url": url, "ok": False, "status": None, "error": type(exc).__name__,
                            "seconds": round(time.perf_counter() - started, 2)})
    return results



import gui  # noqa: E402


def run_gui(port: int, selftest: bool = False) -> None:
    """图形界面（实现在 gui.py）：把本模块作为依赖传进去，界面里的设置、诊断都走这里。"""
    gui.run_gui(port, sys.modules[__name__], selftest=selftest)




_UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\GitHubAccelerator"

# 安装包写进安装目录的文件（与 installer.py 的 PAYLOAD_FILES 保持一致）；卸载时只删这些
_PAYLOAD_FILES = ("GitHubAccelerator.exe", "README.md", "CHANGELOG.md", "routes.example.txt",
                  "model_sources.example.json", "model_gateway.example.json")


def shortcut_paths() -> tuple[str, str]:
    """桌面快捷方式与开始菜单快捷方式（卸载时会删除这两处）。"""
    desktop = os.path.join(os.path.expanduser("~"), "Desktop", f"{APP_NAME}.lnk")
    start_dir = os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs", APP_NAME)
    return desktop, os.path.join(start_dir, f"{APP_NAME}.lnk")


def _remove_shortcuts() -> None:
    desktop, start = shortcut_paths()
    try:
        os.remove(desktop)
    except OSError:
        pass
    # 开始菜单里以程序名命名的文件夹（里面有程序快捷方式和「卸载 …」快捷方式）
    shutil.rmtree(os.path.dirname(start), ignore_errors=True)


def run_uninstall(silent: bool = False) -> int:
    """卸载：安装包写入注册表的 UninstallString 调用 `GitHubAccelerator.exe --uninstall`。"""

    def tk_dialog(ask: bool, title: str, text: str) -> bool:
        if silent:
            return True
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        try:
            root.iconbitmap(resource_path(os.path.join("assets", "app.ico")))
        except Exception:  # noqa: BLE001
            pass
        ok = messagebox.askyesno(title, text) if ask else (messagebox.showinfo(APP_NAME, text) or True)
        root.destroy()
        return ok

    if not tk_dialog(True, APP_NAME, f"确定要卸载 {APP_NAME} 吗？\n\n将删除程序文件、桌面和开始菜单快捷方式，"
                                      "并在系统代理仍指向本程序时还原系统代理设置。"):
        return 0
    # 还原系统代理与 Git 代理（上次若是强制退出，这里兜底修复；端口取备份里记录的值）
    _repair_stale_proxies()
    # 如果还有另一个实例在运行，先结束它，避免程序文件被占用
    if getattr(sys, "frozen", False):
        # 排除自己和自己的父进程（单文件 EXE 的引导进程），只结束其它正在运行的实例
        ps = (f"$me = {os.getpid()};"
              "$parent = (Get-CimInstance Win32_Process -Filter \"ProcessId=$me\").ParentProcessId;"
              "Get-Process -Name 'GitHubAccelerator' -ErrorAction SilentlyContinue | "
              "Where-Object { $_.Id -ne $me -and $_.Id -ne $parent } | Stop-Process -Force")
        try:
            subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           creationflags=0x08000000, timeout=15, check=False)
            time.sleep(0.5)
        except Exception:  # noqa: BLE001
            pass
        _repair_stale_proxies()                     # 其它实例退出时可能又写了一次代理，这里再兜底一次
    _remove_shortcuts()
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, _UNINSTALL_KEY)
    except OSError:
        pass
    if not getattr(sys, "frozen", False):
        tk_dialog(False, APP_NAME, "当前是源码方式运行，无法删除程序文件；已清理快捷方式和注册表卸载项。")
        return 0
    # 只删安装包写进去的那几个文件，绝不碰目录里的其它内容（用户可能把程序装在放别的东西的目录里）
    app_dir = os.path.dirname(os.path.abspath(sys.executable))
    self_exe = os.path.abspath(sys.executable)
    for name in _PAYLOAD_FILES:
        path = os.path.join(app_dir, name)
        if os.path.abspath(path) == self_exe:
            continue
        try:
            os.remove(path)
        except OSError:
            pass
    # 残留的代理备份会让下次安装启动时把旧值「还原」回去，卸载时一并清掉
    for name in ("proxy_backup.json", "git_proxy_backup.json", "error.log"):
        try:
            os.remove(os.path.join(DATA_DIR, name))
        except OSError:
            pass
    try:
        leftovers = [n for n in os.listdir(app_dir) if os.path.abspath(os.path.join(app_dir, n)) != self_exe]
    except OSError:
        leftovers = ["?"]
    if not leftovers:
        try:
            subprocess.Popen(f'cmd /c ping -n 2 127.0.0.1 >nul & rmdir /s /q "{app_dir}"',
                             shell=True, creationflags=0x08000000, close_fds=True)
            tail = "程序目录会在几秒内自动删除。"
        except Exception:  # noqa: BLE001
            tail = "请手动删除程序目录。"
    else:
        tail = (f"安装目录里还有 {len(leftovers)} 个其它文件，为避免误删已保留该目录，"
                "请手动删除剩余文件。")
    tk_dialog(False, APP_NAME, f"{APP_NAME} 已卸载。\n\n{tail}")
    return 0



def run_headless(port: int, selftest: bool, out: str) -> int:
    log_lock = threading.Lock()

    def log(message, level="info"):
        with log_lock:
            if sys.stdout:
                print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)
            file_log(message, level)

    routes = Routes(log)
    server = ProxyServer(port, routes, log)
    port = server.port                   # 端口可能因占用被顺延，诊断与日志都要用实际端口
    server.start()
    log(f"headless proxy on 127.0.0.1:{port}")
    threading.Thread(target=routes.prewarm, daemon=True).start()
    threading.Thread(target=routes.maintain, daemon=True).start()
    if not selftest:
        log("按 Ctrl+C 退出")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            server.stop()
            return 0
    routes.ready.wait(180)              # 等预热（测速）结束再诊断，避免测速流量影响计时
    results = diagnose(port)
    stats = split_stats()
    payload = {"version": APP_VERSION, "time": time.strftime("%Y-%m-%d %H:%M:%S"), "results": results,
               "split": {**stats, "enabled": SPLIT_ENABLED},
               # 首个可用线路用时：测速策略改动前后最直观的对比指标（越小越好）
               "metrics": {"first_line_seconds": (routes.first_line_seconds
                                                  if routes.first_line_seconds is None
                                                  else round(routes.first_line_seconds, 1))},
               "routes": {h: [{"ip": l.ip, "status": l.status, "score": l.score and round(l.score, 2),
                               "speed": l.speed and round(l.speed)}
                              for l in r.ips] for h, r in routes.table.items()}}
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    server.stop()
    return 0 if any(r["ok"] for r in results) else 1


def run_mirror_cli(url: str) -> int:
    """命令行：实测下载镜像并输出最快的链接（供脚本或手动复制使用）。"""
    lines: list[str] = []

    def emit(text, _level="info"):
        lines.append(text)
        if sys.stdout:
            print(text, flush=True)

    candidates = download_candidates(url)
    if not candidates:
        emit("不是支持的 GitHub 链接：只支持 github.com、raw.githubusercontent.com 等下载地址")
        best, code = "", 2
    else:
        _name, best, _rows = choose_download(candidates, log=emit)
        if sys.stdout:
            print(best, flush=True)
        code = 0
    if not sys.stdout:                         # 打包成无控制台 EXE 时没有标准输出：用弹窗显示并复制到剪贴板
        try:
            import tkinter as tk
            from tkinter import messagebox
            root = tk.Tk()
            root.withdraw()
            root.clipboard_clear()
            root.clipboard_append(best or "\n".join(lines))
            messagebox.showinfo(APP_NAME, "\n".join(lines) + (f"\n\n最快的链接（已复制到剪贴板）：\n{best}" if best else ""))
            root.destroy()
        except Exception:  # noqa: BLE001
            pass
    return code


def run_doctor(port: int, out: str | None) -> int:
    """`--doctor` 自检：不启动代理、不改系统设置，只把「能不能正常工作」的几项读出来。

    文本打印到控制台；给了 --out 就同时写一份 JSON，方便贴给他人排查。
    """
    import doctor
    deps = sys.modules[__name__]
    return doctor.run(port or DEFAULT_PORT, deps, out)


def run_check_update(repo: str | None, out: str | None) -> int:
    """`--check-update`：只检查不安装，打印最新版本，有更新时退出码 2。"""
    import updater
    settings = load_settings()
    repo = repo or settings.get("update_repo") or None
    try:
        release = updater.check_latest(repo)
    except updater.UpdateError as exc:
        print(str(exc))
        return 1
    newer = updater.is_newer(release["version"], APP_VERSION)
    asset = updater.pick_asset(release)
    print(f"当前版本：v{APP_VERSION}    最新版本：v{release['version']}"
          + ("（有更新）" if newer else "（已是最新）"))
    if asset:
        print(f"更新包：{asset['name']}  {asset['size']} 字节")
    if out:
        import json
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"current": APP_VERSION, "newer": newer, "release": release},
                      fh, ensure_ascii=False, indent=2)
    return 2 if newer else 0


def apply_settings() -> dict:
    """把用户设置应用到全局开关（握手拆分等）。命令行参数可再覆盖。"""
    global SPLIT_ENABLED, SPLIT_STRATEGY
    settings = load_settings()
    SPLIT_ENABLED = bool(settings.get("split_handshake", True))
    strategy = str(settings.get("split_strategy") or "classic").lower()
    SPLIT_STRATEGY = strategy if strategy in SPLIT_STRATEGIES else "classic"
    return settings


def main() -> int:
    global SPLIT_ENABLED, SPLIT_STRATEGY
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--out", default=None, help="--selftest / --doctor / --diagnose / --model-check 的结果输出路径（JSON）")
    parser.add_argument("--mirror", metavar="URL", help="实测下载镜像速度并输出最快的下载链接")
    parser.add_argument("--diagnose", metavar="URL",
                        help="真实下载链路诊断：本机到国内镜像的带宽 + 各下载通道实测速度")
    parser.add_argument("--doctor", action="store_true",
                        help="自检：端口、系统代理、PAC、证书握手、加密 DNS 与设置/日志路径（只读，不改任何设置）")
    parser.add_argument("--selftest-gui", action="store_true",
                        help="无窗口 GUI 冒烟测试：创建界面、启动代理、1.2 秒后自动退出")
    parser.add_argument("--no-split", action="store_true", help="关闭 TLS 握手拆分（用于对照排查）")
    parser.add_argument("--split-strategy", choices=SPLIT_STRATEGIES,
                        help="握手拆分策略：classic（首字节）/ sni（按 SNI 切）/ multi（多段）")
    parser.add_argument("--uninstall", action="store_true", help="卸载本程序（由安装包写入系统的卸载项调用）")
    parser.add_argument("--silent", action="store_true", help="配合 --uninstall 使用：不弹确认/完成提示")
    parser.add_argument("--check-update", action="store_true", help="检查最新 Release（只检查不安装）")
    parser.add_argument("--update-repo", default=None, help="配合 --check-update：owner/repo")
    parser.add_argument("--serve", action="store_true",
                        help="启动 OpenAI 兼容模型网关（配置 model_gateway.json）")
    parser.add_argument("--gateway-config", default=None, help="模型网关配置文件路径")
    parser.add_argument("--gateway-port", type=int, default=None, help="模型网关端口（默认取配置）")
    parser.add_argument("--model-download", metavar="URL",
                        help="下载单个模型/数据集文件（支持 HF resolve、hf-mirror、ModelScope）")
    parser.add_argument("--model-repo", metavar="REPO",
                        help="下载 Hugging Face 模型/数据集仓库全部文件")
    parser.add_argument("--repo-type", choices=("model", "dataset"), default="model",
                        help="配合 --model-repo：model 或 dataset")
    parser.add_argument("--revision", default="main", help="配合 --model-repo：分支/标签/提交")
    parser.add_argument("--model-out", default="models", help="模型文件保存目录")
    parser.add_argument("--model-sources", default=None, help="模型源配置文件路径")
    parser.add_argument("--model-check", action="store_true",
                        help="诊断 Hugging Face/ModelScope 的 DNS、直连与本地代理访问")
    args = parser.parse_args()

    if args.check_update:
        return run_check_update(args.update_repo, args.out)
    if args.model_check:
        import model_check
        return model_check.run(args.port, args.out)
    if args.serve:
        import model_gateway
        return model_gateway.run(model_gateway.load_config(args.gateway_config), args.gateway_port)
    if args.model_repo:
        import model_download
        return model_download.run_model_repo(args.model_repo, args.model_out, args.repo_type,
                                             args.revision, args.model_sources)
    if args.model_download:
        import model_download
        return model_download.run_model_download(args.model_download, args.model_out, args.model_sources)
    if args.uninstall:
        return run_uninstall(args.silent)
    if args.mirror:
        return run_mirror_cli(args.mirror)
    if args.diagnose:
        import diagnose
        return diagnose.run(args.diagnose, args.out)
    if args.doctor:
        return run_doctor(args.port, args.out)
    if args.selftest_gui:
        run_gui(args.port, selftest=True)
        return 0
    apply_settings()
    if args.no_split:
        SPLIT_ENABLED = False
    if args.split_strategy:
        SPLIT_STRATEGY = args.split_strategy
    if args.headless or args.selftest:
        return run_headless(args.port, args.selftest, args.out or os.path.join(os.getcwd(), "selftest.json"))
    try:
        run_gui(args.port)
    except Exception:  # noqa: BLE001
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(os.path.join(DATA_DIR, "error.log"), "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S\n") + traceback.format_exc() + "\n")
        return 1
    return 0


# routes.py 里的探测 / 测速全部通过本模块的同名函数执行（测试替换它们仍然生效）。
routes.configure(sys.modules[__name__])


if __name__ == "__main__":
    sys.exit(main())
