# -*- coding: utf-8 -*-
"""判断 githubusercontent.com 一族是被「按 IP」还是「按握手域名(SNI)」拦截。"""
import os
import socket
import ssl
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import github_accelerator as ga  # noqa: E402

IPS = ["185.199.108.133", "185.199.109.133", "185.199.110.133", "185.199.111.133",
       "185.199.108.215", "185.199.109.215", "151.101.108.133", "199.232.28.133", "146.75.77.133"]
NAMES = ["avatars.githubusercontent.com", "github.githubassets.com", "raw.githubusercontent.com"]


def tcp(ip):
    t0 = time.perf_counter()
    try:
        s = socket.create_connection((ip, 443), timeout=5)
        s.close()
        return f"TCP ok {time.perf_counter() - t0:.2f}s"
    except OSError as exc:
        return f"TCP {type(exc).__name__} {time.perf_counter() - t0:.2f}s"


print("=== DNS answers ===")
for name in NAMES[:2] + ["user-images.githubusercontent.com", "camo.githubusercontent.com"]:
    print(f"  {name:36s} doh={ga.doh_query(name)}  system={sorted({a[4][0] for a in socket.getaddrinfo(name, 443, socket.AF_INET)})}")
print("=== TCP reachability ===")
for ip in IPS:
    print(f"  {ip:16s} {tcp(ip)}")
print("=== TLS handshake (record split) : IP x SNI ===")
for ip in IPS:
    row = []
    for name in NAMES:
        t0 = time.perf_counter()
        c = ga._timed_connect(name, ip, 443, 6)
        row.append(f"{name.split('.')[0][:8]:8s}={'OK' if c else 'x'}{time.perf_counter() - t0:.2f}s")
        if c:
            c.close()
    print(f"  {ip:16s} " + "  ".join(row))
