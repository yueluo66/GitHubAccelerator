# -*- coding: utf-8 -*-
"""多轮计时：每个地址重复取 N 次，报告中位数。用法: python tools/bench.py <端口> [轮数]"""
import concurrent.futures as cf
import statistics
import sys
import time
import urllib.error
import urllib.request

PORT = int(sys.argv[1])
ROUNDS = int(sys.argv[2]) if len(sys.argv) > 2 else 4
PROXY = f"http://127.0.0.1:{PORT}"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")
TARGETS = [
    ("官网首页", "https://github.com/"),
    ("仓库页面", "https://github.com/torvalds/linux"),
    ("搜索结果页", "https://github.com/search?q=linux"),
    ("API", "https://api.github.com/repos/torvalds/linux"),
    ("头像图片", "https://avatars.githubusercontent.com/u/1024025?v=4"),
    ("raw 文件(6KB)", "https://raw.githubusercontent.com/octocat/Hello-World/master/README"),
    ("raw 文件(700KB)", "https://raw.githubusercontent.com/torvalds/linux/master/MAINTAINERS"),
    ("仓库 ZIP(小)", "https://github.com/octocat/Hello-World/archive/refs/heads/master.zip"),
    ("Pages", "https://pages.github.com/"),
]
opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": PROXY, "https": PROXY}))


def fetch(url):
    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
        with opener.open(req, timeout=40) as resp:
            n = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                n += len(chunk)
            return resp.status, n, time.perf_counter() - t0
    except urllib.error.HTTPError as exc:
        return exc.code, 0, time.perf_counter() - t0
    except Exception as exc:  # noqa: BLE001
        return None, 0, time.perf_counter() - t0


history = {name: [] for name, _ in TARGETS}
for rnd in range(1, ROUNDS + 1):
    print(f"round {rnd}")
    with cf.ThreadPoolExecutor(max_workers=3) as pool:   # 一个页面通常会同时请求 2-3 个域名，这里保持同样的并发度
        for (name, url), (status, n, secs) in zip(TARGETS, pool.map(lambda t: fetch(t[1]), TARGETS)):
            size = f"{n / 1024:6.0f}KB" if n else "        "
            print(f"  {name:16s} http={status} {size} {secs:5.2f}s")
            history[name].append((status, secs))
    time.sleep(2)
print(f"\n== median of {ROUNDS} rounds via port {PORT} ==")
for name, _ in TARGETS:
    good = [s for st, s in history[name] if st and st < 400]
    med = f"{statistics.median(good):5.2f}s" if good else "  ----"
    print(f"  {name:16s} ok {len(good)}/{len(history[name])}  median {med}")
