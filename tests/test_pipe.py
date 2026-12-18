# -*- coding: utf-8 -*-
"""pipe.py 的回归测试：用真实 loopback socket 跑双向转发，不再只靠「进程能起来」。

覆盖的分支都是整机冒烟碰不到、改坏了却很难发现的：大块数据不丢字节、
慢读对端时的背压（PIPE_HIGH_WATER）、半关闭后仍把剩余数据写完、上游被重置时的故障回调、
以及握手拆分开启后字节流仍原样透传。

    python -m unittest tests.test_pipe -v
"""
from __future__ import annotations

import hashlib
import os
import socket
import struct
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import handshake  # noqa: E402
import pipe as pipe_mod  # noqa: E402
from config import METER_GAP, METER_MIN_ACTIVE, METER_MIN_BYTES  # noqa: E402
from pipe import PIPE_HIGH_WATER, ConnMeter  # noqa: E402


class Harness:
    """一组「客户端 ↔ 转发器 ↔ 上游」的 loopback 连接，转发器跑在后台线程里。"""

    def __init__(self, split: bool = False, on_upstream_error=None, meter=None):
        self.errors: list[int] = []
        self.client_side, client = socket.socketpair()
        self.upstream_side, upstream = socket.socketpair()
        self._inner = (client, upstream)
        callback = on_upstream_error or (lambda: self.errors.append(1))
        self.thread = threading.Thread(
            target=pipe_mod.pipe, args=(client, upstream, split),
            kwargs={"on_upstream_error": callback, "meter": meter}, daemon=True)
        self.thread.start()
        for sock in (self.client_side, self.upstream_side):
            sock.settimeout(15)

    def send(self, data: bytes, chunk: int = 32 * 1024) -> None:
        for start in range(0, len(data), chunk):
            self.client_side.sendall(data[start:start + chunk])

    def send_upstream(self, data: bytes, chunk: int = 32 * 1024) -> None:
        for start in range(0, len(data), chunk):
            self.upstream_side.sendall(data[start:start + chunk])

    def recv_exact(self, sock: socket.socket, size: int, pause: float = 0.0) -> bytes:
        buf = bytearray()
        while len(buf) < size:
            chunk = sock.recv(min(65536, size - len(buf)))
            if not chunk:
                break
            buf += chunk
            if pause:
                time.sleep(pause)
        return bytes(buf)

    def close(self) -> None:
        for sock in (self.client_side, self.upstream_side):
            try:
                sock.close()
            except OSError:
                pass
        self.thread.join(10)
        for sock in self._inner:               # 转发线程里的两个 socket 由它自己用完，这里只负责收尾
            try:
                sock.close()
            except OSError:
                pass


class Forwarding(unittest.TestCase):
    def setUp(self):
        self.pipe = Harness()
        self.addCleanup(self.pipe.close)

    def test_bytes_pass_through_both_directions_unchanged(self):
        up = bytes(range(256)) * 512          # 128 KB，含全部字节值
        down = hashlib.sha256(b"down").digest() * 4096
        self.pipe.send(up)
        self.assertEqual(self.pipe.recv_exact(self.pipe.upstream_side, len(up)), up)
        self.pipe.send_upstream(down)
        self.assertEqual(self.pipe.recv_exact(self.pipe.client_side, len(down)), down)

    def test_large_transfer_with_slow_reader_loses_nothing(self):
        """上游读得很慢时，背压应当让发送方等一等，而不是丢数据或假死。"""
        payload = os.urandom(2 * 1024 * 1024)
        sender = threading.Thread(target=self.pipe.send, args=(payload,), daemon=True)
        sender.start()
        got = self.pipe.recv_exact(self.pipe.upstream_side, len(payload), pause=0.002)
        sender.join(15)
        self.assertEqual(len(got), len(payload))
        self.assertEqual(got, payload)
        self.assertTrue(self.pipe.thread.is_alive(), "还有一侧没关，转发线程不该提前退出")

    def test_half_close_forwards_eof_then_keeps_the_other_direction(self):
        request = b"GET / HTTP/1.1\r\nHost: x\r\n\r\n"
        response = b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\npong"
        self.pipe.send(request)
        self.pipe.client_side.shutdown(socket.SHUT_WR)          # 浏览器发完请求就关写方向
        self.assertEqual(self.pipe.recv_exact(self.pipe.upstream_side, len(request)), request)
        self.assertEqual(self.pipe.upstream_side.recv(16), b"")  # 上游看到了 EOF
        self.pipe.send_upstream(response)                        # 上游仍能回数据
        self.assertEqual(self.pipe.recv_exact(self.pipe.client_side, len(response)), response)
        self.pipe.upstream_side.shutdown(socket.SHUT_WR)
        self.assertEqual(self.pipe.client_side.recv(16), b"")    # 客户端也拿到了 EOF
        self.pipe.thread.join(10)
        self.assertFalse(self.pipe.thread.is_alive(), "两端都关了之后转发线程应当自己退出")

    def test_upstream_reset_triggers_error_callback(self):
        """连接刚建立就被重置（RST）要通知线路表换 IP；空闲连接被回收则不该乱报。"""
        sock = self.pipe.upstream_side
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()
        self.pipe.send(b"x" * 4096)
        deadline = time.time() + 5
        while time.time() < deadline and not self.pipe.errors:
            time.sleep(0.02)
        self.assertTrue(self.pipe.errors, "上游被重置后应当回调 on_upstream_error")

    def test_no_error_callback_for_clean_eof(self):
        self.pipe.upstream_side.shutdown(socket.SHUT_WR)
        self.pipe.send(b"x" * 1024)
        time.sleep(0.2)
        self.assertEqual(self.pipe.errors, [])


class SplitHandshake(unittest.TestCase):
    def setUp(self):
        handshake.reset_stats()
        self.pipe = Harness(split=True)
        self.addCleanup(self.pipe.close)

    def test_client_hello_still_arrives_byte_for_byte(self):
        """拆的是 TLS 记录边界：线上多了一个记录头，但重拼后的内容必须与原样一致。"""
        body = b"\x01" + b"\x00\x00\x04" + b"abcd"
        hello = b"\x16\x03\x01" + len(body).to_bytes(2, "big") + body
        self.pipe.send(hello)
        wire = self.pipe.recv_exact(self.pipe.upstream_side, len(hello) + 5)   # 拆成两条记录 = 多一个 5 字节头
        payloads, pos = [], 0
        while pos + 5 <= len(wire):
            size = int.from_bytes(wire[pos + 3:pos + 5], "big")
            payloads.append(wire[pos + 5:pos + 5 + size])
            pos += 5 + size
        self.assertEqual(pos, len(wire), "线上字节必须能按 TLS 记录边界切干净")
        self.assertEqual(len(payloads), 2, "classic 策略应该把 ClientHello 拆成两条记录")
        self.assertEqual(b"".join(payloads), body)          # 两条记录的内容拼回去就是原 ClientHello
        self.assertEqual(handshake.split_stats()["split"], 1)


class Metering(unittest.TestCase):
    def test_small_samples_report_no_speed(self):
        meter = ConnMeter()
        meter.feed(1024, 1.0)
        meter.feed(1024, 1.05)
        self.assertIsNone(meter.speed(), "样本太小时不应给出速度，避免误判成线路很慢")

    def test_gap_is_not_counted_as_transfer_time(self):
        meter = ConnMeter()
        meter.feed(METER_MIN_BYTES, 10.0)
        meter.feed(METER_MIN_BYTES, 10.0 + METER_MIN_ACTIVE * 2)   # 正常传输一段时间
        speed_before = meter.speed()
        self.assertIsNotNone(speed_before)
        meter.feed(METER_MIN_BYTES, 10.0 + METER_MIN_ACTIVE * 2 + METER_GAP + 5)   # 长时间停顿：不计入
        self.assertAlmostEqual(meter.speed(), speed_before, places=6)

    def test_speed_reflects_observed_throughput(self):
        meter = ConnMeter()
        now = 0.0
        meter.feed(0, now)
        for _ in range(10):
            now += 0.1
            meter.feed(1024 * 100, now)                            # 每秒 1 MB
        speed = meter.speed()
        self.assertIsNotNone(speed)
        self.assertAlmostEqual(speed, 1000.0, delta=25.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
