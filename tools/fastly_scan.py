# -*- coding: utf-8 -*-
"""扫描 Fastly 的共享节点地址，找出能真正取到 avatars / raw 文件的替代线路。"""
import concurrent.futures as cf
import os
import socket
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import github_accelerator as ga  # noqa: E402

CHECKS = [("avatars.githubusercontent.com", "/u/1024025?v=4", b"\x89PNG"),
          ("raw.githubusercontent.com", "/octocat/Hello-World/master/README", b"Hello World")]


def candidates():
    ips = set()
    for third in list(range(0, 256, 1)):
        for last in (133,):
            ips.add(f"199.232.{third}.{last}")
    for second in (0, 1, 2, 3, 64, 65, 66, 67, 128, 129, 130, 131, 192, 193, 194, 195):
        for last in (133, 140, 164):
            ips.add(f"151.101.{second}.{last}")
    for third in (0, 1, 2, 28, 29, 30, 31, 34, 44, 55, 56, 57, 58, 59, 60, 61, 62, 63, 76, 77, 78, 79,
                  90, 91, 92, 93, 94, 95, 112, 113, 114, 115, 116, 117, 118, 119, 120, 121, 122, 123, 124, 125, 126, 127):
        for last in (133, 164):
            ips.add(f"146.75.{third}.{last}")
    for third in range(64, 128, 2):
        ips.add(f"140.248.{third}.133")
    for third in (16, 17, 18, 19):
        for last in (133, 164):
            ips.add(f"185.31.{third}.{last}")
    for third in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23,
                  24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 64, 80, 96, 112):
        ips.add(f"167.82.{third}.133")
    for third in (72, 73, 74, 75):
        for last in (133, 164):
            ips.add(f"43.249.{third}.{last}")
    for third in range(32, 48):
        ips.add(f"23.235.{third}.133")
    for third in range(80, 96):
        ips.add(f"104.156.{third}.133")
    for third in (64, 65, 66, 67, 80, 81, 82, 83, 96, 97, 98, 99, 112, 113, 114, 115):
        ips.add(f"157.52.{third}.133")
    for third in (64, 65, 66, 67, 72, 73, 74, 75, 80, 81, 82, 83, 88, 89, 90, 91, 96, 97, 98, 99, 104, 105, 106, 107, 112, 113, 114, 115, 120, 121, 122, 123):
        ips.add(f"172.111.{third}.133")
    for third in (50,):
        for last in (0, 32, 64, 96, 133, 160, 192, 224):
            ips.add(f"103.244.{third}.{last}")
    for second in (222, 223, 224):
        for last in (0, 32, 64, 96, 133, 160, 192, 224):
            ips.add(f"103.245.{second}.{last}")
    return sorted(ips, key=lambda s: [int(x) for x in s.split(".")])


def tcp(ip):
    try:
        s = socket.create_connection((ip, 443), timeout=2.5)
        s.close()
        return True
    except OSError:
        return False


def verify(ip):
    out = []
    for host, path, marker in CHECKS:
        t0 = time.perf_counter()
        c = ga._timed_connect(host, ip, 443, 6)
        if c is None:
            out.append("x")
            continue
        try:
            c.request("GET", path, accept_encoding="identity")
            head = c.read(4096)
            status = head.split(b"\r\n", 1)[0].decode(errors="replace")
            ok = status.startswith("HTTP/1.1 200") or status.startswith("HTTP/2 200")
            out.append(f"OK{time.perf_counter() - t0:.2f}s" if ok else status[9:12] + "!")
        except Exception as exc:  # noqa: BLE001
            out.append(type(exc).__name__)
        finally:
            c.close()
    return "  ".join(out)


if __name__ == "__main__":
    ips = candidates()
    print(f"scanning {len(ips)} candidate addresses (TCP)…", flush=True)
    t0 = time.perf_counter()
    with cf.ThreadPoolExecutor(max_workers=64) as pool:
        alive = [ip for ip, ok in zip(ips, pool.map(tcp, ips)) if ok]
    print(f"TCP reachable: {len(alive)} in {time.perf_counter() - t0:.1f}s: {alive}", flush=True)
    for ip in alive:
        print(f"  {ip:18s} {verify(ip)}", flush=True)
