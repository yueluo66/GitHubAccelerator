# -*- coding: utf-8 -*-
"""A/B 页面加载：交替用两个端口运行 tools/pageload.py 模拟浏览器加载页面，输出中位数对比。
用法: python tools/compare_pages.py <端口A> <端口B> [轮数] [URL]"""
import os
import re
import statistics
import subprocess
import sys
import time

A, B = int(sys.argv[1]), int(sys.argv[2])
ROUNDS = int(sys.argv[3]) if len(sys.argv) > 3 else 5
URL = sys.argv[4] if len(sys.argv) > 4 else "https://github.com/torvalds/linux"
PY = sys.executable
SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pageload.py")


def run(port):
    try:
        out = subprocess.run([PY, SCRIPT, str(port), URL], capture_output=True, text=True, timeout=180).stdout
    except subprocess.TimeoutExpired:
        return None
    m_main = re.search(r"main document: http=(\d+) (\d+)KB ([0-9.]+)s", out)
    m_all = re.search(r"all resources finished in ([0-9.]+)s", out)
    if not m_main or not m_all:
        return None
    ok = fail = 0
    for line in out.splitlines():
        m = re.search(r"^\S+\s+(\d+)\s+(\d+)\s+\d+KB\s+[0-9.]+s", line)
        if m:
            ok += int(m.group(1))
            fail += int(m.group(2))
    return float(m_main.group(3)), float(m_all.group(1)), int(m_main.group(2)), ok, fail


data = {p: [] for p in (A, B)}
for rnd in range(ROUNDS):
    order = (A, B) if rnd % 2 == 0 else (B, A)
    for port in order:
        r = run(port)
        data[port].append(r)
        print(f"round {rnd + 1} port {port}: {r}", flush=True)
        time.sleep(2)

print(f"\n== {URL} ==")
for label, idx in (("首文档(s)", 0), ("全部资源(s)", 1)):
    print(f"{label:<12}" + "  ".join(
        f"port{p}={statistics.median([x[idx] for x in data[p] if x]):.2f}s" for p in (A, B)))
for p in (A, B):
    ok = [x for x in data[p] if x]
    print(f"port {p}: 成功轮次 {len(ok)}/{ROUNDS}，资源 ok/fail 合计 "
          f"{sum(x[3] for x in ok)}/{sum(x[4] for x in ok)}，主文档 {sum(x[2] for x in ok)}KB")
