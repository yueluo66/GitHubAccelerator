"""加密 DNS（DoH）解析：多源并发、快速失败、结果缓存（纯标准库）。

为什么不直接用系统 DNS：解析被污染时系统 DNS 会给出错误地址，而线路层拿到的地址必须真实。
这里的每个源都是「能返回 JSON 的 DoH 接口」，并发问一遍，谁先回来先用谁的；
某个源被网络阻断只会白等一个很短的超时，不影响其它源的结果。
同时查询 A（IPv4）和 AAAA（IPv6）：IPv6 线路一旦能连通，往往比 IPv4 更顺（换线、绕开拥塞）。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FutureTimeout

DOH_TIMEOUT = 2.5          # 单个源的超时（秒）。比以前收紧：慢源不该拖住整个解析
DOH_ENOUGH = 6             # 凑够这么多个地址就提前返回，不等慢源
DOH_CACHE_TTL = 300.0      # 同一个 (域名, 类型) 的解析结果缓存多久（秒）
DOH_TYPES = {"A": 1, "AAAA": 28}

# (名称, 模板, 额外请求头)；模板里的 {q} 是域名、{t} 是查询类型
SERVERS = (
    ("DNSPod", "https://doh.pub/dns-query?name={q}&type={t}", {"Accept": "application/dns-json"}),
    ("AliDNS", "https://223.5.5.5/resolve?name={q}&type={t}", {}),
    ("DNSPod-IP", "https://1.12.12.12/dns-query?name={q}&type={t}", {"Accept": "application/dns-json"}),
    ("AliDNS-DoH", "https://dns.alidns.com/resolve?name={q}&type={t}", {}),
    ("Cloudflare", "https://1.1.1.1/dns-query?name={q}&type={t}", {"Accept": "application/dns-json"}),
)

# 不走系统代理：DoH 的意义就是在代理还没生效时也能拿到真实地址
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_pool = ThreadPoolExecutor(max_workers=max(4, len(SERVERS) * 2), thread_name_prefix="doh")
_cache: dict[tuple[str, str], tuple[float, list[str]]] = {}
_cache_lock = threading.Lock()


def _query_one(domain: str, template: str, headers: dict, rtype: str, ua: str) -> list[str]:
    url = template.format(q=urllib.parse.quote(domain), t=rtype)
    req = urllib.request.Request(url, headers=dict(headers, **({"User-Agent": ua} if ua else {})))
    body = json.loads(_opener.open(req, timeout=DOH_TIMEOUT).read().decode("utf-8", "replace"))
    want = DOH_TYPES.get(rtype, 1)
    return [a["data"] for a in body.get("Answer", []) if a.get("type") == want and a.get("data")]


def query(domain: str, rtype: str = "A", user_agent: str = "") -> list[str]:
    """并发问所有源，返回去重后的地址列表；全失败返回 []。结果按 TTL 缓存。"""
    domain = (domain or "").strip().lower().rstrip(".")
    rtype = rtype.upper()
    if not domain:
        return []
    now = time.time()
    with _cache_lock:
        hit = _cache.get((domain, rtype))
        if hit and now - hit[0] < DOH_CACHE_TTL:
            return list(hit[1])
    found: list[str] = []
    try:
        futures = [_pool.submit(_query_one, domain, url, headers, rtype, user_agent)
                   for _name, url, headers in SERVERS]
        # 谁先答出来先用谁的：凑够 DOH_ENOUGH 个地址就立刻返回，不再等被阻断的慢源把超时耗完。
        try:
            for future in as_completed(futures, timeout=DOH_TIMEOUT + 0.3):
                try:
                    ips = future.result()
                except Exception:  # noqa: BLE001  单个源失败不影响其它源
                    continue
                for ip in ips:
                    if ip not in found:
                        found.append(ip)
                if len(found) >= DOH_ENOUGH:
                    break
        except FutureTimeout:               # 所有源都没在时限内答出来：用已经拿到的结果
            pass
    except RuntimeError:                    # 解释器正在退出、线程池已关闭：这次解析直接放弃
        return found
    if found:
        with _cache_lock:
            _cache[(domain, rtype)] = (now, list(found))
    return found


def query6(domain: str, user_agent: str = "") -> list[str]:
    """只取 IPv6（AAAA）地址。"""
    return query(domain, "AAAA", user_agent)


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def cache_info() -> dict:
    """给「连接诊断」看的统计：缓存条目数。"""
    with _cache_lock:
        return {"entries": len(_cache), "servers": len(SERVERS), "timeout": DOH_TIMEOUT}


def probe_sources(domain: str = "github.com", user_agent: str = "") -> list[dict]:
    """逐个源实测一次，返回每个源的耗时与结果（供 `--doctor` 自检用）。

    和 query() 不同：每个源单独计时、不提前返回、不读缓存，目的是看清「哪个源在这个网络里能用」，
    而不是尽快拿到地址。全部源并发跑，最慢也就一个 DOH_TIMEOUT。
    """
    rows: list[dict] = []
    lock = threading.Lock()

    def one(name: str, template: str, headers: dict) -> None:
        started = time.perf_counter()
        try:
            ips = _query_one(domain, template, headers, "A", user_agent)
            error = ""
        except Exception as exc:  # noqa: BLE001  自检要把失败原因显示出来，这里必须捕获
            ips, error = [], f"{type(exc).__name__}: {str(exc)[:120]}"
        with lock:
            rows.append({"server": name, "seconds": round(time.perf_counter() - started, 2),
                         "ips": len(ips), "error": error})

    threads = [threading.Thread(target=one, args=item, daemon=True) for item in SERVERS]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(DOH_TIMEOUT + 1.0)
    rows.sort(key=lambda row: (bool(row["error"]), row["seconds"]))
    return rows
