# -*- coding: utf-8 -*-
"""A/B 计时：两个本地代理端口交替请求同一批地址（每轮交换先后顺序），输出中位数对比。
用法: python tools/compare_urls.py <端口A> <端口B> [轮数]"""
import statistics
import sys
import time
import urllib.error
import urllib.request

A, B = int(sys.argv[1]), int(sys.argv[2])
ROUNDS = int(sys.argv[3]) if len(sys.argv) > 3 else 5
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")
TARGETS = [
    ("官网首页", "https://github.com/"),
    ("仓库页面", "https://github.com/torvalds/linux"),
    ("搜索结果页", "https://github.com/search?q=linux"),
    ("API", "https://api.github.com/repos/torvalds/linux"),
    ("头像图片", "https://avatars.githubusercontent.com/u/1024025?v=4"),
    ("raw(6KB)", "https://raw.githubusercontent.com/octocat/Hello-World/master/README"),
    ("ZIP(小)", "https://github.com/octocat/Hello-World/archive/refs/heads/master.zip"),
]


def make_opener(port):
    url = f"http://127.0.0.1:{port}"
    return urllib.request.build_opener(urllib.request.ProxyHandler({"http": url, "https": url}))


OPENERS = {A: make_opener(A), B: make_opener(B)}


def fetch(port, url):
    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
        with OPENERS[port].open(req, timeout=40) as resp:
            n = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                n += len(chunk)
        return resp.status, n, time.perf_counter() - t0
    except urllib.error.HTTPError as exc:
        return exc.code, 0, time.perf_counter() - t0
    except Exception:  # noqa: BLE001
        return None, 0, time.perf_counter() - t0


results = {p: {name: [] for name, _ in TARGETS} for p in (A, B)}
for rnd in range(ROUNDS):
    order = (A, B) if rnd % 2 == 0 else (B, A)
    for name, url in TARGETS:
        for port in order:
            st, n, secs = fetch(port, url)
            results[port][name].append((st, secs))
    print(f"round {rnd + 1} done", flush=True)

print(f"\n{'项目':<10} {f'旧({A}) 中位数':>14} {f'新({B}) 中位数':>14} {'变化':>7}   成功率 旧/新")
for name, _ in TARGETS:
    row = {}
    for p in (A, B):
        good = [s for st, s in results[p][name] if st and st < 400]
        row[p] = (statistics.median(good) if good else float("nan"), len(good), len(results[p][name]))
    ma, mb = row[A][0], row[B][0]
    ratio = f"{(1 - mb / ma) * 100:+.0f}%" if ma == ma and mb == mb and ma > 0 else "  n/a"
    print(f"{name:<10} {ma:>12.2f}s {mb:>12.2f}s {ratio:>8}   {row[A][1]}/{row[A][2]}  {row[B][1]}/{row[B][2]}")
