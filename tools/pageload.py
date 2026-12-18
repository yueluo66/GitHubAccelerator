# -*- coding: utf-8 -*-
"""模拟浏览器加载一个 GitHub 页面：先取 HTML，再并发抓取其中引用的全部资源（每个域名最多 6 并发，与 Chrome 一致）。"""
import concurrent.futures as cf
import html
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8787
URLS = sys.argv[2:] or ["https://github.com/torvalds/linux"]
PROXY = f"http://127.0.0.1:{PORT}"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130.0.0.0 Safari/537.36")
opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": PROXY, "https": PROXY}))
ATTRS = re.compile(r"""([a-zA-Z-]+)\s*=\s*["']([^"']*)["']""", re.S)
TAG = re.compile(r"<([a-zA-Z][\w-]*)\b([^>]*)>", re.S)
LINK_REL = ("stylesheet", "icon", "preload", "prefetch", "manifest", "mask-icon", "apple-touch-icon")
RESOURCE_TAGS = ("script", "img", "iframe", "embed", "source", "include-fragment", "lazy-include", "tracked-include",
                 "image", "poll-include-fragment")


def resource_urls(body, base):
    """只挑浏览器加载页面时真正会去请求的地址（不含页面里的普通链接）。"""
    found = []
    for match in TAG.finditer(body):
        tag, attrs = match.group(1).lower(), match.group(2)
        pairs = {key.lower(): value for key, value in ATTRS.findall(attrs)}
        if tag == "link":
            if not any(r in pairs.get("rel", "").lower() for r in LINK_REL):
                continue
        elif tag not in RESOURCE_TAGS:
            continue
        if "src" in pairs:
            found.append(pairs["src"])
        if "data-src" in pairs:
            found.append(pairs["data-src"])
        if "srcset" in pairs:
            found.append(pairs["srcset"].split(",")[0].split()[0])
    out = []
    for raw in found:
        url = urllib.parse.urljoin(base, html.unescape(raw.strip()))
        if url.startswith("https://") and url != base and url not in out:
            out.append(url)
    return out


def fetch(url, timeout=40, max_bytes=1 << 22):
    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip",
                                                   "Accept": "*/*", "Referer": URLS[0]})
        with opener.open(req, timeout=timeout) as resp:
            n = 0
            while n < max_bytes:
                chunk = resp.read(65536)
                if not chunk:
                    break
                n += len(chunk)
            return resp.status, n, time.perf_counter() - t0, ""
    except urllib.error.HTTPError as exc:
        return exc.code, 0, time.perf_counter() - t0, ""
    except Exception as exc:  # noqa: BLE001
        return None, 0, time.perf_counter() - t0, type(exc).__name__ + (f": {exc}" if str(exc) else "")


for page in URLS:
    print(f"\n=== {page} ===")
    status, n, secs, err = fetch(page)
    print(f"main document: http={status} {n / 1024:.0f}KB {secs:.2f}s {err}")
    if status != 200:
        continue
    req = urllib.request.Request(page, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
    body = opener.open(req, timeout=40).read().decode("utf-8", "replace")
    resources = resource_urls(body, page)
    by_host = defaultdict(list)
    for url in resources:
        by_host[urllib.parse.urlsplit(url).hostname].append(url)
    print(f"resources: {len(resources)} across {len(by_host)} hosts")
    t0 = time.perf_counter()
    results = {}
    with cf.ThreadPoolExecutor(max_workers=48) as pool:
        futures = {}
        for host, urls in by_host.items():
            sem = __import__("threading").Semaphore(6)
            def limited(u, _sem=sem):
                with _sem:
                    return fetch(u)
            for url in urls:
                futures[pool.submit(limited, url)] = url
        for fut in cf.as_completed(futures):
            results[futures[fut]] = fut.result()
    total = time.perf_counter() - t0
    print(f"all resources finished in {total:.2f}s")
    stats = defaultdict(lambda: [0, 0, 0, 0.0, 0.0, defaultdict(int)])  # ok, fail, bytes, max_time, sum_time, errors
    for url, (st, nb, secs, err) in results.items():
        host = urllib.parse.urlsplit(url).hostname
        s = stats[host]
        s[2] += nb
        s[4] += secs
        s[3] = max(s[3], secs)
        if st is not None and st < 400:
            s[0] += 1
        else:
            s[1] += 1
            s[5][err[:60] or f"http {st}"] += 1
    print(f"{'host':38s} {'ok':>3s} {'fail':>4s} {'size':>9s} {'avg':>6s} {'max':>6s}  errors")
    for host, s in sorted(stats.items(), key=lambda kv: -(kv[1][0] + kv[1][1])):
        errs = "; ".join(f"{k} x{v}" for k, v in s[5].items()) if s[1] else ""
        print(f"{host:38s} {s[0]:>3d} {s[1]:>4d} {s[2] / 1024:>7.0f}KB {s[4] / (s[0] + s[1]):>5.2f}s {s[3]:>5.2f}s  {errs}")
