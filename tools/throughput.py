# -*- coding: utf-8 -*-
"""吞吐对比：A 经由本地代理单连接；B 绕过代理直连（同样的拆分握手）；C 经由代理多连接并发。每项限时下载并统计字节数。"""
import concurrent.futures as cf
import http.client
import os
import socket
import ssl
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import github_accelerator as ga  # noqa: E402

PORT = int(sys.argv[1])
SECONDS = float(sys.argv[2]) if len(sys.argv) > 2 else 10.0
URL = "/microsoft/vscode/zip/refs/heads/main"


def via_proxy():
    conn = http.client.HTTPSConnection("127.0.0.1", PORT, context=ssl._create_unverified_context(), timeout=30)
    conn.set_tunnel("codeload.github.com", 443)
    conn.request("GET", URL, headers={"User-Agent": ga.USER_AGENT, "Accept-Encoding": "identity"})
    resp = conn.getresponse()
    t0 = time.perf_counter()
    n = 0
    while time.perf_counter() - t0 < SECONDS:
        chunk = resp.read(65536)
        if not chunk:
            break
        n += len(chunk)
    conn.close()
    return resp.status, n


def direct(ip):
    ctx = ga.ssl_context()
    sock = socket.create_connection((ip, 443), timeout=8)
    c = ga._TlsConn.__new__(ga._TlsConn)
    c.sock = sock
    c.incoming, c.outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    c.tls = ctx.wrap_bio(c.incoming, c.outgoing, server_hostname="codeload.github.com")
    sock.settimeout(15)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        c.tls.do_handshake()
    except ssl.SSLWantReadError:
        pass
    for i, part in enumerate(ga.split_first_handshake(c.outgoing.read())):
        if i:
            time.sleep(ga.SPLIT_DELAY)
        sock.sendall(part)
    while True:
        try:
            c.tls.do_handshake()
            break
        except ssl.SSLWantReadError:
            c.incoming.write(sock.recv(16384))
    c.request("GET", URL, accept_encoding="identity")
    status = c.read(200).split(b"\r\n")[0]
    t0 = time.perf_counter()
    n = 0
    while time.perf_counter() - t0 < SECONDS:
        chunk = c.read(262144)
        if not chunk:
            break
        n += len(chunk)
    c.close()
    return status.decode(errors="replace"), n


def run(label, fn, workers):
    t0 = time.perf_counter()
    with cf.ThreadPoolExecutor(max_workers=workers) as pool:
        out = list(pool.map(lambda _: fn(), range(workers)))
    el = time.perf_counter() - t0
    total = sum(n for _, n in out)
    print(f"{label:34s} {workers} conn  {total / 1024 / 1024:6.2f} MB in {el:5.1f}s => {total / el / 1024:7.0f} KB/s total, "
          f"{total / el / 1024 / workers:6.0f} KB/s per conn   [{out[0][0]}]")
    return total / el


if __name__ == "__main__":
    ip = ga.doh_query("codeload.github.com")
    print("codeload DoH:", ip)
    ip = ip[0] if ip else "20.205.243.165"
    run("A  via local proxy", via_proxy, 1)
    run("B  direct, same handshake method", lambda: direct(ip), 1)
    run("A' via local proxy", via_proxy, 1)
    run("C  via local proxy", via_proxy, 4)
    run("B' direct", lambda: direct(ip), 4)
