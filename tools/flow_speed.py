# -*- coding: utf-8 -*-
"""测量各候选线路的「单连接实际下载速度」（浏览器通常只用一条连接，所以这个指标比延迟更重要）。

用法:  python tools/flow_speed.py fastly     # githubusercontent 族的 Fastly 替代地址
       python tools/flow_speed.py github     # github.com 的各条线路
"""
import concurrent.futures as cf
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import github_accelerator as ga  # noqa: E402

FASTLY = ["23.235.37.133", "104.156.85.133", "146.75.0.133", "146.75.28.133", "146.75.44.133", "146.75.60.133",
          "146.75.76.133", "146.75.92.133", "146.75.112.133", "146.75.116.133", "146.75.120.133", "146.75.124.133",
          "167.82.0.133", "167.82.4.133", "167.82.8.133", "167.82.12.133", "167.82.16.133", "167.82.20.133",
          "167.82.24.133", "167.82.28.133", "199.232.28.133", "199.232.64.133", "199.232.96.133", "199.232.128.133",
          "199.232.160.133", "199.232.192.133", "199.232.224.133", "185.199.108.133"]
RAW_BIG = ("raw.githubusercontent.com", "/torvalds/linux/master/MAINTAINERS")
GITHUB_BIG = ("github.com", "/torvalds/linux")


def flow(host, ip, path, cap, seconds=12.0):
    t0 = time.perf_counter()
    c = ga._timed_connect(host, ip, 443, 6)
    if c is None:
        return None, None, None, "connect"
    tls = time.perf_counter() - t0
    try:
        c.request("GET", path, accept_encoding="gzip")
        first = c.read(65536)
        ttfb = time.perf_counter() - t0
        n, t1 = len(first), time.perf_counter()
        while n < cap and time.perf_counter() - t1 < seconds:
            chunk = c.read(65536)
            if not chunk:
                break
            n += len(chunk)
        return n, tls, ttfb, (n - len(first)) / max(time.perf_counter() - t1, 1e-3) / 1024
    except Exception as exc:  # noqa: BLE001
        return None, tls, None, type(exc).__name__
    finally:
        c.close()


def main():
    which = sys.argv[1]
    if which == "fastly":
        host, path, cap = RAW_BIG[0], RAW_BIG[1], 400_000
        jobs = [(ip,) for ip in FASTLY]
    else:
        host, path, cap = GITHUB_BIG[0], GITHUB_BIG[1], 400_000
        ips = list(dict.fromkeys(ga.doh_query(host) + ga.seed_ips_for(host)))
        jobs = [(ip,) for ip in ips]
    print(f"{which}: {host}{path}  single-flow, {len(jobs)} lines, 4 in parallel")
    with cf.ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(lambda j: (j[0],) + flow(host, j[0], path, cap), jobs))
    rows.sort(key=lambda r: -(r[4] if isinstance(r[4], float) else -1))
    for ip, n, tls, ttfb, rate in rows:
        if n is None:
            print(f"  {ip:16s} FAIL {rate} (tls {tls and round(tls, 2)}s)")
        else:
            print(f"  {ip:16s} {n / 1024:6.0f}KB  tls={tls:.2f}s ttfb={ttfb:.2f}s  {rate:6.0f} KB/s")


if __name__ == "__main__":
    main()
