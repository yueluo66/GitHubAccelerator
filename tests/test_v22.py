# -*- coding: utf-8 -*-
"""v2.2.0 回归测试：端口被占用自动顺延、系统代理归属判定与加速期间的巡检。

运行：python tests/test_v22.py
"""
from __future__ import annotations

import http.client
import os
import socket
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import github_accelerator as ga  # noqa: E402


def free_port_run(count: int) -> list[int]:
    """找一段连续可用（此刻没人监听）的本机端口。

    测试要断言「端口被占用时顺延」，必须自己先占住几个真实端口；
    随机挑一个端口再假设相邻端口空闲，在有其它程序监听时就会偶发失败。
    """
    for base in range(21000, 45000, 11):
        socks = []
        try:
            for offset in range(count):
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.bind(("127.0.0.1", base + offset))     # 不设 SO_REUSEADDR：Windows 上这样才算真的占用
                socks.append(sock)
            return [sock.getsockname()[1] for sock in socks]
        except OSError:
            continue
        finally:
            for sock in socks:
                sock.close()
    raise unittest.SkipTest("找不到连续可用的本机端口")


def occupy(ports: list[int]) -> list[socket.socket]:
    sockets = []
    for port in ports:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", port))
        sock.listen(8)
        sockets.append(sock)
    return sockets


class DummyRoutes:
    """ProxyServer 只需要线路表提供连接能力，测端口/ PAC 时用不到。"""


class PortFallback(unittest.TestCase):
    def setUp(self):
        self.logs: list[str] = []
        self._tries = ga.PORT_FALLBACK_TRIES
        self.addCleanup(lambda: setattr(ga, "PORT_FALLBACK_TRIES", self._tries))

    def log(self, message, level="info"):
        self.logs.append(f"{level}:{message}")

    def test_occupied_port_shifts_to_next(self):
        ports = free_port_run(2)
        occupied = occupy([ports[0]])
        self.addCleanup(lambda: [sock.close() for sock in occupied])
        server = ga.ProxyServer(ports[0], DummyRoutes(), self.log)
        self.addCleanup(server.stop)
        self.assertEqual(server.port, ports[1])
        self.assertTrue(any("已被占用" in line and str(ports[1]) in line for line in self.logs))

    def test_pac_is_served_on_the_actual_port(self):
        """PAC 里必须写自动顺延后的端口，否则浏览器会去连那个没人监听的端口。"""
        ports = free_port_run(2)
        occupied = occupy([ports[0]])
        self.addCleanup(lambda: [sock.close() for sock in occupied])
        server = ga.ProxyServer(ports[0], DummyRoutes(), self.log)
        self.addCleanup(server.stop)
        server.start()
        original = ga.SystemProxy._read
        ga.SystemProxy._read = staticmethod(lambda: {})     # 不读真实注册表（测 PAC 内容用不到）
        self.addCleanup(lambda: setattr(ga.SystemProxy, "_read", original))
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn.request("GET", "/proxy.pac")
        body = conn.getresponse().read().decode("utf-8")
        conn.close()
        self.assertIn(f"PROXY 127.0.0.1:{server.port}", body)
        self.assertNotIn(f"PROXY 127.0.0.1:{ports[0]};", body)

    def test_all_ports_busy_raises(self):
        ga.PORT_FALLBACK_TRIES = 1
        ports = free_port_run(2)
        occupied = occupy(ports)
        self.addCleanup(lambda: [sock.close() for sock in occupied])
        with self.assertRaises(OSError):
            ga.ProxyServer(ports[0], DummyRoutes(), self.log)


class FakeRegistry:
    """把 SystemProxy 的注册表读写换成内存字典（同 tests/test_v18.py）。"""

    def __init__(self, values=None):
        self.values = dict(values or {})

    def install(self):
        self._read = ga.SystemProxy._read
        self._write = ga.SystemProxy._write
        ga.SystemProxy._read = staticmethod(lambda: dict(self.values))

        def write(name, value):
            if value is None:
                self.values.pop(name, None)
            else:
                self.values[name] = value

        ga.SystemProxy._write = staticmethod(write)

    def restore(self):
        ga.SystemProxy._read = self._read
        ga.SystemProxy._write = self._write


class OwnPacValue(unittest.TestCase):
    def test_recognises_our_pac_on_any_port(self):
        self.assertTrue(ga._is_our_pac("http://127.0.0.1:8787/proxy.pac"))
        self.assertTrue(ga._is_our_pac("http://127.0.0.1:8797/proxy.pac"))
        self.assertTrue(ga._is_our_pac("http://localhost:8787/proxy.pac"))
        self.assertTrue(ga._is_our_pac("127.0.0.1:8787/proxy.pac"))     # 没写协议的写法

    def test_rejects_foreign_or_mismatched(self):
        self.assertFalse(ga._is_our_pac(""))
        self.assertFalse(ga._is_our_pac(None))
        self.assertFalse(ga._is_our_pac("http://someone.else/proxy.pac"))
        self.assertFalse(ga._is_our_pac("http://127.0.0.1:8787/other.pac"))
        self.assertFalse(ga._is_our_pac("https://127.0.0.1:8787/proxy.pac"))


class StalePacRepair(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._data_dir = ga.DATA_DIR
        ga.DATA_DIR = self.tmp.name
        self.addCleanup(lambda: setattr(ga, "DATA_DIR", self._data_dir))
        self.addCleanup(self.tmp.cleanup)
        self.reg = FakeRegistry({"ProxyEnable": 1, "ProxyServer": "127.0.0.1:7890",
                                 "ProxyOverride": "<local>", "AutoConfigURL": None})
        self.reg.install()
        self.addCleanup(self.reg.restore)

    def test_repair_cleans_pac_left_by_another_port(self):
        """换端口运行后，旧端口那份 PAC 残留也要清掉：它指向的端口已经没人监听。"""
        self.reg.values["AutoConfigURL"] = "http://127.0.0.1:8788/proxy.pac"
        ga.SystemProxy(8787, lambda *a, **k: None, "pac").repair_stale()
        self.assertIsNone(self.reg.values.get("AutoConfigURL"))
        self.assertEqual(self.reg.values["ProxyServer"], "127.0.0.1:7890")   # 用户自己的手动代理不动

    def test_repair_keeps_foreign_pac(self):
        self.reg.values["AutoConfigURL"] = "http://someone.else/proxy.pac"
        ga.SystemProxy(8787, lambda *a, **k: None, "pac").repair_stale()
        self.assertEqual(self.reg.values["AutoConfigURL"], "http://someone.else/proxy.pac")

    def test_disable_clears_our_pac_on_a_stale_port(self):
        proxy = ga.SystemProxy(8787, lambda *a, **k: None, "pac")
        self.reg.values["AutoConfigURL"] = "http://127.0.0.1:8788/proxy.pac"
        proxy.disable()
        self.assertIsNone(self.reg.values.get("AutoConfigURL"))


class DriftDetection(unittest.TestCase):
    """加速期间的巡检：判断「系统代理还是不是我们写的」，恢复动作由界面按次数决定。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._data_dir = ga.DATA_DIR
        ga.DATA_DIR = self.tmp.name
        self.addCleanup(lambda: setattr(ga, "DATA_DIR", self._data_dir))
        self.addCleanup(self.tmp.cleanup)
        self.reg = FakeRegistry({"ProxyEnable": 0, "ProxyServer": None,
                                 "ProxyOverride": None, "AutoConfigURL": None})
        self.reg.install()
        self.addCleanup(self.reg.restore)

    def test_pac_mode_ok_after_enable(self):
        proxy = ga.SystemProxy(8787, lambda *a, **k: None, "pac")
        proxy.enable()
        self.assertEqual(proxy.drifted(), "")

    def test_pac_mode_reports_foreign_change(self):
        proxy = ga.SystemProxy(8787, lambda *a, **k: None, "pac")
        proxy.enable()
        self.reg.values["AutoConfigURL"] = "http://127.0.0.1:7890/other.pac"
        self.assertIn("7890", proxy.drifted())
        self.reg.values["AutoConfigURL"] = None
        self.assertTrue(proxy.drifted())          # 被清空也算走样

    def test_pac_mode_tolerates_port_shift(self):
        """端口顺延后，PAC 里的端口和构造时传的不同，仍是「我们的」设置，不该误报。"""
        proxy = ga.SystemProxy(8788, lambda *a, **k: None, "pac")
        self.reg.values["AutoConfigURL"] = "http://127.0.0.1:8790/proxy.pac"
        self.assertEqual(proxy.drifted(), "")

    def test_global_mode_reports_foreign_change(self):
        proxy = ga.SystemProxy(8787, lambda *a, **k: None, "global")
        proxy.enable()
        self.assertEqual(proxy.drifted(), "")
        self.reg.values["ProxyEnable"] = 0
        self.assertTrue(proxy.drifted())
        self.reg.values["ProxyEnable"] = 1
        self.reg.values["ProxyServer"] = "127.0.0.1:1080"
        self.assertIn("1080", proxy.drifted())


class WatchdogBudget(unittest.TestCase):
    def test_budget_is_small_and_positive(self):
        # 恢复次数要有限：有的代理软件会不停改回设置，无限对抢只会让两边都不可用
        self.assertGreater(ga.PROXY_WATCH_MAX_FIX, 0)
        self.assertLessEqual(ga.PROXY_WATCH_MAX_FIX, 5)
        self.assertGreater(ga.PROXY_WATCH_INTERVAL, 0)


if __name__ == "__main__":
    unittest.main()
