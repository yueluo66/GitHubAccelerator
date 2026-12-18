"""下载镜像与线路池：内置线路表、远端线路池缓存、历次成功率统计、单条线路测速。

v2.5.0 从 downloader_ui.py 拆出来。这里回答三个问题——「有哪些线路」「它们以前表现如何」
「这一刻哪条快」，不含任何与下载文件本身有关的逻辑。
刷新线路池的策略（什么时候拉、失败退到哪一级）与「按测速结果排序展示」仍在 downloader_ui.py，
因为那是界面层的决策；本模块只提供它需要的材料。
"""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse

import github_accelerator as ga

from transfer import _open


POOL_MAX_PROBE = 12                   # 每轮最多实测多少条线路（线路池 20 条全测太慢）
SKIP_STREAK = 3                       # 连续失败达到这个次数的线路本轮不再实测（全挂时仍兜底测）

# 系统 DNS 对少数镜像会返回「能连上但不响应」的坏 IP。这里放实测可用的种子 IP，
# 用户可在 %APPDATA%\GitHubAccelerator\mirror_ips.json 里按域名覆盖；IP 失效时自动回退域名。
DEFAULT_MIRROR_IPS = {
    "gh-proxy.com": ("172.64.145.93", "172.64.145.202", "104.18.42.54"),
}


# 思路来自开源项目 release-downloader（Apache-2.0）：线路表放在仓库里的 routes.json，
# 客户端定期拉取，镜像换域名/下线不用发版；拉不到就依次退到本地缓存、内置表。
# 本地还能放 routes.txt 补充私有线路（一行一条：名称|https://前缀/，或只写前缀）。
BUILTIN_ROUTES = (
    ("直连", ""),
    ("gh-proxy.com", "https://gh-proxy.com/"),
    ("ghproxy.net", "https://ghproxy.net/"),
    ("ghfast.top", "https://ghfast.top/"),
    ("gh-proxy.org", "https://gh-proxy.org/"),
    ("moeyy", "https://github.moeyy.xyz/"),
    ("ghproxy.cc", "https://ghproxy.cc/"),
    ("gh.llkk.cc", "https://gh.llkk.cc/"),
    ("gitmirror", "https://hub.gitmirror.com/"),
    ("cors.isteed", "https://cors.isteed.cc/"),
    ("gh-proxy.net", "https://gh-proxy.net/"),
    ("ghproxy.cfd", "https://ghproxy.cfd/"),
    ("ghproxy.homeboyc", "https://ghproxy.homeboyc.cn/"),
    ("gh.xxooo.cf", "https://gh.xxooo.cf/"),
    ("gitproxy.click", "https://gitproxy.click/"),
    ("ghp.ci", "https://ghp.ci/"),
    ("ghfile.geek", "https://ghfile.geekbang.fun/"),
    ("gh.api.99988866", "https://gh.api.99988866.xyz/"),
    ("gh.ddlc.top", "https://gh.ddlc.top/"),
    ("ghproxy.markxu", "https://ghproxy.markxu.icu/"),
)
POOL_URLS = (
    "https://raw.githubusercontent.com/ziyuanhuishequ/release-downloader/main/routes.json",
    # jsDelivr 作为同一份 routes.json 的备用订阅源，raw 被阻断时还能拿到线路表
    "https://cdn.jsdelivr.net/gh/ziyuanhuishequ/release-downloader@main/routes.json",
)
# 拉线路池时可以借用的通道：直连优先，不通就借已有镜像去取 raw 文件
POOL_FETCH_PREFIXES = ("", "https://gh-proxy.com/", "https://ghfast.top/",
                       "https://ghproxy.net/", "https://gh.llkk.cc/")
POOL_TTL = 12 * 3600                  # 线路池缓存有效期（秒）
POOL_FILE = "routes.pool.json"
STATS_FILE = "routes.stats.json"

# 「这条线路自己不可用」的状态码：换 IP 重试没用，应该立刻换下一条线路。
# 504 是镜像网关请求 GitHub 上游超时，在它身上补试只会继续白等。
ROUTE_DEAD_CODES = frozenset((403, 404, 408, 410, 425, 429, 500, 502, 503, 504,
                              520, 521, 522, 523, 524))


_pool_lock = threading.Lock()
_pool_state = {"routes": [], "source": "builtin", "fetched": 0.0, "updated": ""}


_stats_lock = threading.Lock()

# 高校开源镜像站的 GitHub Release 镜像（只收录官方/高校维护的公开镜像站，不含任何来源不明的服务）。
# 它们只镜像部分热门项目的 release 附件，路径为 <base>/<owner>/<repo>/<tag|LatestRelease>/<file>；
# 未收录的仓库会返回 404，测速阶段自动跳过；仓库源码 zip（codeload archive）不在高校镜像里。
UNIVERSITY_RELEASE_MIRRORS = (
    ("清华镜像", "https://mirrors.tuna.tsinghua.edu.cn/github-release/"),
    ("中科大镜像", "https://mirrors.ustc.edu.cn/github-release/"),
    ("北外镜像", "https://mirrors.bfsu.edu.cn/github-release/"),
    ("南大镜像", "https://mirrors.nju.edu.cn/github-release/"),
)


def _normalize_prefix(value: str) -> str:
    """把线路前缀统一成「https://…/」的形式；空前缀表示直连，原样返回空串。"""
    p = (value or "").strip()
    if not p:
        return ""
    if not p.lower().startswith(("http://", "https://")):
        p = "https://" + p
    return p if p.endswith("/") else p + "/"


def _parse_pool(payload) -> list[tuple[str, str]]:
    """解析 routes.json：{"routes":[{"name","prefix"}, ...]}；格式不对的条目直接跳过。"""
    rows: list[tuple[str, str]] = []
    raw = payload.get("routes") if isinstance(payload, dict) else None
    for entry in raw or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        prefix = _normalize_prefix(str(entry.get("prefix") or ""))
        if not name:
            continue
        if prefix and not prefix.lower().startswith(("http://", "https://")):
            continue
        if any(existing == prefix for _n, existing in rows):
            continue
        rows.append((name, prefix))
    return rows


def _pool_cache_path() -> str:
    return os.path.join(ga.DATA_DIR, POOL_FILE)


def _stats_path() -> str:
    return os.path.join(ga.DATA_DIR, STATS_FILE)


def _read_pool_cache() -> dict:
    try:
        with open(_pool_cache_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_pool_cache(routes: list[tuple[str, str]], updated: str) -> None:
    try:
        os.makedirs(ga.DATA_DIR, exist_ok=True)
        with open(_pool_cache_path(), "w", encoding="utf-8") as fh:
            json.dump({"fetched": time.time(), "updated": updated,
                       "routes": [{"name": n, "prefix": p} for n, p in routes]},
                      fh, ensure_ascii=False)
    except OSError:
        pass


def _fetch_pool() -> tuple[list[tuple[str, str]], str]:
    """按多个订阅源、多个通道拉一次远端线路池；全失败返回 ([], "")。"""
    for pool_url in POOL_URLS:
        for prefix in POOL_FETCH_PREFIXES:
            try:
                with _open(prefix + pool_url, None, timeout=8.0) as resp:
                    if resp.status >= 400:
                        continue
                    payload = json.loads(resp.read(262144).decode("utf-8", "replace"))
            except Exception:  # noqa: BLE001
                continue
            routes = _parse_pool(payload)
            if routes:
                updated = str(payload.get("updated") or "") if isinstance(payload, dict) else ""
                return routes, updated
    return [], ""


def custom_routes() -> list[tuple[str, str]]:
    """读 exe（或源码目录）旁边的 routes.txt，一行一条：名称|https://前缀/ 。"""
    base = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
    try:
        with open(os.path.join(base, "routes.txt"), "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return []
    out: list[tuple[str, str]] = []
    for line in text.splitlines():
        t = line.strip()
        if not t or t.startswith("#") or t.startswith("//"):
            continue
        name, prefix = (t.split("|", 1) + [""])[:2] if "|" in t else (t, t)
        prefix = _normalize_prefix(prefix or name)
        if not prefix.startswith(("http://", "https://")):
            continue
        out.append((name.strip() or urllib.parse.urlsplit(prefix).hostname or prefix, prefix))
    return out


def pool_summary() -> str:
    """给界面用的一句话说明线路池来源。"""
    state = dict(_pool_state)
    label = {"remote": "远端更新", "cache": "本地缓存", "builtin": "内置表"}.get(state["source"], "内置表")
    count = len(state["routes"]) or len(BUILTIN_ROUTES)
    updated = f"，{state['updated']}" if state.get("updated") else ""
    return f"线路池 {count} 条（{label}{updated}）"


def _load_stats() -> dict:
    try:
        with open(_stats_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_stats(data: dict) -> None:
    try:
        os.makedirs(ga.DATA_DIR, exist_ok=True)
        with open(_stats_path(), "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
    except OSError:
        pass


def note_route(prefix: str, ok: bool, speed_kbps: float = 0.0) -> None:
    """累计线路健康度（跨文件、跨天）：成功记速度，失败记连挂次数与最后失败时间。"""
    with _stats_lock:
        data = _load_stats()
        row = data.get(prefix) if isinstance(data.get(prefix), dict) else {}
        stat = {"ok": int(row.get("ok") or 0), "fail": int(row.get("fail") or 0),
                "sum": float(row.get("sum") or 0.0), "streak": int(row.get("streak") or 0),
                "last": float(row.get("last") or 0.0)}
        if ok:
            stat["ok"] += 1
            stat["streak"] = 0
            stat["sum"] += max(0.0, speed_kbps)
        else:
            stat["fail"] += 1
            stat["streak"] += 1
        stat["last"] = time.time()
        data[prefix] = stat
        _save_stats(data)


def route_health(prefix: str) -> dict:
    """返回某条线路的历史表现：成功率、平均速度、连挂次数与冷却状态（线路池面板也拿它显示）。"""
    with _stats_lock:
        row = _load_stats().get(prefix)
    if not isinstance(row, dict):
        return {"score": 0.0, "rate": 0.0, "avg": 0.0, "streak": 0, "ok": 0, "fail": 0,
                "last": 0.0, "cooling": False, "cooldown": 0.0}
    ok, fail = int(row.get("ok") or 0), int(row.get("fail") or 0)
    total = ok + fail
    rate = ok / total if total else 0.0
    avg = float(row.get("sum") or 0.0) / ok if ok else 0.0
    streak = int(row.get("streak") or 0)
    last = float(row.get("last") or 0.0)
    # 连挂两次起指数退避：5 / 10 / 20 / 30 分钟（上限 30 分钟），到期自动回到测速池
    cooldown = min(1800.0, 300.0 * (2 ** min(max(streak - 2, 0), 6))) if streak >= 2 else 0.0
    cooling = bool(last) and cooldown > 0 and (time.time() - last) < cooldown
    score = -1.0 if cooling else rate * avg
    return {"score": score, "rate": rate, "avg": avg, "streak": streak, "ok": ok, "fail": fail,
            "last": last, "cooling": cooling, "cooldown": cooldown}



def _http_status(exc: BaseException):
    """从异常里取 HTTP 状态码；不是 HTTP 错误返回 None。"""
    if isinstance(exc, urllib.error.HTTPError):
        return int(exc.code)
    text = str(exc)
    match = re.search(r"\bHTTP\s+(\d{3})\b", text)
    return int(match.group(1)) if match else None


def http_hint(code) -> str:
    """把状态码翻译成人话，别让用户对着一串数字猜。"""
    return {
        403: "访问被拒（可能需要 Token 或线路被封）",
        404: "文件不存在（可能已被作者删除或改名）",
        408: "请求超时",
        410: "文件已删除",
        425: "线路拒绝服务（过早请求）",
        429: "请求太频繁（稍等几分钟或填 Token）",
        500: "线路服务端出错",
        502: "线路网关错误",
        503: "线路暂不可用",
        504: "线路超时（镜像请求 GitHub 没拿到数据）",
        520: "线路异常",
        521: "线路异常",
        522: "线路异常",
        523: "线路异常",
        524: "线路异常",
    }.get(code, "请求失败")


def summarize_failures(errs: list[tuple[str, str]]) -> str:
    """所有线路都失败时，给一句能指导下一步的说法，而不是只丢一个状态码。"""
    if not errs:
        return "所有线路均失败"
    timeout_like = sum(1 for _n, e in errs
                       if any(k in e for k in ("504", "502", "503", "超时", "timed out", "timeout")))
    missing = sum(1 for _n, e in errs if "404" in e or "410" in e or "不存在" in e)
    if timeout_like == len(errs):
        return "所有线路都超时（HTTP 504）· 网络受限或镜像临时故障，稍后再点「开始下载」可续传"
    if missing == len(errs):
        return "所有线路都返回 404 · 该文件可能已被作者删除"
    name, err = errs[-1]
    return f"{len(errs)} 条线路均失败，最后一条（{name}）：{err}"


def university_candidates(url: str) -> list[tuple[str, str]]:
    """给 release 附件链接生成高校镜像候选：github.com/<owner>/<repo>/releases/download/<tag>/<file>。"""
    parts = urllib.parse.urlsplit(url or "")
    if (parts.hostname or "").lower() not in ("github.com", "www.github.com"):
        return []
    seg = [s for s in parts.path.split("/") if s]
    if not (len(seg) == 6 and seg[2] == "releases" and seg[3] == "download"):
        return []
    owner, repo, tag, asset = seg[0], seg[1], seg[4], seg[5]
    q_owner = urllib.parse.quote(owner)
    q_repo = urllib.parse.quote(repo)
    q_tag = urllib.parse.quote(tag)
    q_asset = urllib.parse.quote(asset)
    out = []
    for name, base in UNIVERSITY_RELEASE_MIRRORS:
        out.append((f"{name}·{tag}", f"{base}{q_owner}/{q_repo}/{q_tag}/{q_asset}"))
        out.append((f"{name}·最新版", f"{base}{q_owner}/{q_repo}/LatestRelease/{q_asset}"))
    return out



def preferred_ips(prefix: str) -> list[str]:
    """返回某条镜像的优选 IP 列表：用户配置优先，其次内置种子；没有则空列表（走域名）。"""
    host = urllib.parse.urlsplit(prefix or "").hostname
    if not host:
        return []
    value = None
    try:
        with open(os.path.join(ga.DATA_DIR, "mirror_ips.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            value = data.get(host)
    except (OSError, ValueError):
        pass
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    seed = DEFAULT_MIRROR_IPS.get(host) or ()
    return list(seed) if isinstance(seed, (list, tuple)) else ([seed] if seed else [])


def preferred_ip(prefix: str) -> str:
    """兼容旧调用：返回优选 IP 列表的第一项。"""
    ips = preferred_ips(prefix)
    return ips[0] if ips else ""


def _friendly_error(exc: BaseException) -> str:
    """把探测异常压成一句短中文，避免界面上出现整段 URLError / SSL 堆栈。"""
    reason = getattr(exc, "reason", None)
    text = f"{exc} {reason or ''}".lower()
    if isinstance(reason, socket.gaierror) or any(key in text for key in (
            "getaddrinfo failed", "name or service not known", "nodename nor servname",
            "temporary failure in name resolution")):
        return "域名解析失败"
    if "sslv3_alert_handshake_failure" in text or "handshake failure" in text:
        return "TLS 握手失败"
    if "unexpected_eof_while_reading" in text or "eof occurred in violation of protocol" in text:
        return "TLS 连接被中断"
    if (isinstance(exc, (TimeoutError, socket.timeout))
            or isinstance(reason, (TimeoutError, socket.timeout))
            or "timed out" in text or "timeout" in text):
        return "连接超时"
    if (isinstance(exc, ConnectionResetError) or isinstance(reason, ConnectionResetError)
            or "connection reset" in text):
        return "连接被重置"
    if "ssl" in text:
        return "TLS 握手失败"
    return f"{type(exc).__name__}: {str(exc)[:30]}"


def _probe_one(url: str, proxy: str | None = None, timeout: float = 10.0,
               read_seconds: float = 4.0, ip: str | None = None) -> dict:
    """实测一个通道的速度：最多读 64KB 就断开；ip 非空时固定 IP（保留域名 SNI）。"""
    info = {"ok": False, "speed": 0.0, "status": None, "error": "", "ip": ip or ""}
    started = time.perf_counter()
    try:
        with _open(url, proxy, headers={"Range": "bytes=0-65535"}, timeout=timeout, ip=ip) as resp:
            info["status"] = resp.status
            received = len(resp.read(16384))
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
        info["error"] = _friendly_error(exc)
    return info


def _probe(url: str, proxy: str | None = None, timeout: float = 10.0, read_seconds: float = 4.0,
           ip: str | None = None, ips: list[str] | None = None) -> dict:
    """探测一个通道：依次尝试 IP 池，全部失败后回退域名，避免单个 IP 过期误判整条线路。"""
    candidates: list[str] = [str(item).strip() for item in (ips or []) if str(item).strip()]
    if ip and ip not in candidates:
        candidates.insert(0, ip)
    if not candidates:
        return _probe_one(url, proxy, timeout, read_seconds)
    per_timeout = min(timeout, 4.0) if len(candidates) > 1 else timeout
    per_read = min(read_seconds, 2.0) if len(candidates) > 1 else read_seconds
    last = None
    for pinned in candidates:
        info = _probe_one(url, proxy, per_timeout, per_read, ip=pinned)
        if info["ok"]:
            return info
        last = info
    fallback = _probe_one(url, proxy, timeout, read_seconds)
    if fallback["ok"]:
        fallback["ip"] = ""
        return fallback
    return last or fallback


def _channel_kind(name: str) -> str:
    """给通道分类，用于界面展示：第三方镜像 / 高校镜像 / jsDelivr / 自定义 / 本工具直连。"""
    if name == "原始地址":
        return "本工具直连"
    if name == "jsDelivr":
        return "jsDelivr"
    if name.startswith("自定义·"):
        return "自定义"
    if any(name.startswith(u + "·") for u, _ in UNIVERSITY_RELEASE_MIRRORS):
        return "高校镜像"
    return "第三方镜像"


def _prefix_of(link: str, url: str) -> str:
    """候选链接是「前缀 + 原始链接」拼出来的，反推前缀用于查线路健康度。"""
    return link[:-len(url)] if url and link.endswith(url) else ""
