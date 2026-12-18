# -*- coding: utf-8 -*-
"""v2.4.0 回归测试：`--doctor` 自检（端口、系统代理、PAC、加密 DNS、路径、文本/JSON 输出）。

运行：python tests/test_v24.py
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import doctor  # noqa: E402
import github_accelerator as ga  # noqa: E402


def free_port_run(count: int) -> list[int]:
    for base in range(23000, 46000, 13):
        socks = []
        try:
            for offset in range(count):
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.bind(("127.0.0.1", base + offset))
                socks.append(sock)
            return [sock.getsockname()[1] for sock in socks]
        except OSError:
            continue
        finally:
            for sock in socks:
                sock.close()
    raise unittest.SkipTest("找不到连续可用的本机端口")


class FakeRegistry:
    def __init__(self, values=None):
        self.values = dict(values or {})

    def install(self):
        self._read = ga.SystemProxy._read
        ga.SystemProxy._read = staticmethod(lambda: dict(self.values))
        self.add = True

    def restore(self):
        ga.SystemProxy._read = self._read


class Ports(unittest.TestCase):
    def test_free_range_is_reported_ok(self):
        ports = free_port_run(ga.PORT_FALLBACK_TRIES + 1)
        item = doctor.check_ports(ports[0])
        self.assertEqual(item["level"], "ok")
        self.assertEqual(item["data"]["busy"], [])

    def test_busy_default_port_is_a_warning(self):
        ports = free_port_run(2)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", ports[0]))
        sock.listen(4)
        self.addCleanup(sock.close)
        self.assertEqual(doctor.check_ports(ports[0])["level"], "warn")


class SystemProxyCheck(unittest.TestCase):
    def setUp(self):
        self.reg = FakeRegistry({"ProxyEnable": 0, "ProxyServer": None,
                                 "ProxyOverride": None, "AutoConfigURL": None})
        self.reg.install()
        self.addCleanup(self.reg.restore)

    def test_direct_is_not_ours(self):
        item, _current = doctor.check_system_proxy(ga, 8787)
        self.assertFalse(item["data"]["ours"])
        self.assertIn("直连", item["detail"])

    def test_our_pac_counts_as_ours(self):
        self.reg.values["AutoConfigURL"] = "http://127.0.0.1:8787/proxy.pac"
        item, _current = doctor.check_system_proxy(ga, 8787)
        self.assertTrue(item["data"]["ours"])

    def test_foreign_local_proxy_is_not_ours(self):
        """别的本地代理（例如 1080）不该被当成「本程序已接管」。"""
        self.reg.values.update({"ProxyEnable": 1, "ProxyServer": "127.0.0.1:1080"})
        item, _current = doctor.check_system_proxy(ga, 8787)
        self.assertFalse(item["data"]["ours"])
        self.assertIn("1080", item["detail"])


class PacCheck(unittest.TestCase):
    def test_skipped_when_proxy_is_not_running(self):
        item = doctor.check_pac(8787, running=False)
        self.assertEqual(item["level"], "ok")
        self.assertIn("跳过", item["detail"])

    def test_reports_status_and_port(self):
        original = doctor._http_get
        doctor._http_get = lambda port, path, timeout=3.0: (200, 'return "PROXY 127.0.0.1:8787; DIRECT";')
        try:
            self.assertEqual(doctor.check_pac(8787, running=True)["level"], "ok")
            item = doctor.check_pac(8999, running=True)          # 脚本里的端口不是 8999
            self.assertEqual(item["level"], "fail")
        finally:
            doctor._http_get = original

    def test_http_error_fails(self):
        original = doctor._http_get
        doctor._http_get = lambda port, path, timeout=3.0: (404, "")
        try:
            self.assertEqual(doctor.check_pac(8787, running=True)["level"], "fail")
        finally:
            doctor._http_get = original


class CollectOffline(unittest.TestCase):
    """collect() 的顺序与关键判定（不联网：TLS / DoH / 线路快照都打桩）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._saved = (doctor.check_tls, doctor.check_doh, doctor.check_lines, doctor._listening,
                       doctor._http_get)
        doctor.check_tls = lambda *a, **k: doctor._item("证书握手", "ok", "打桩")
        doctor.check_doh = lambda: doctor._item("加密 DNS", "ok", "打桩")
        doctor.check_lines = lambda: [doctor._item("线路 · github.com", "ok", "打桩")]
        doctor._http_get = lambda port, path, timeout=3.0: (200, f'return "PROXY 127.0.0.1:{port}; DIRECT";')
        self._data = (ga.DATA_DIR, ga.SETTINGS_FILE, ga.LOG_FILE)
        ga.DATA_DIR = self.tmp.name
        ga.SETTINGS_FILE = os.path.join(self.tmp.name, "settings.json")
        ga.LOG_FILE = os.path.join(self.tmp.name, "app.log")
        self.reg = FakeRegistry({"ProxyEnable": 0, "ProxyServer": None,
                                 "ProxyOverride": None, "AutoConfigURL": None})
        self.reg.install()
        self.addCleanup(self._restore)

    def _restore(self):
        (doctor.check_tls, doctor.check_doh, doctor.check_lines, doctor._listening,
         doctor._http_get) = self._saved
        ga.DATA_DIR, ga.SETTINGS_FILE, ga.LOG_FILE = self._data
        self.reg.restore()

    def _names(self, items):
        return [item["name"] for item in items]

    def test_order_and_names(self):
        doctor._listening = lambda port, timeout=0.3: False
        items = doctor.collect(8787, ga)
        self.assertEqual(self._names(items)[:4], ["运行环境", "本地端口", "系统代理", "代理服务"])
        self.assertIn("设置与日志", self._names(items))

    def test_proxy_pointing_at_dead_local_proxy_is_a_failure(self):
        """系统代理指着本程序、但代理没在跑：这是最该报故障的状态。"""
        self.reg.values["AutoConfigURL"] = "http://127.0.0.1:8787/proxy.pac"
        doctor._listening = lambda port, timeout=0.3: False
        items = doctor.collect(8787, ga)
        proxy_item = next(item for item in items if item["name"] == "系统代理")
        self.assertEqual(proxy_item["level"], "fail")

    def test_running_proxy_is_not_a_failure(self):
        doctor._listening = lambda port, timeout=0.3: True
        items = doctor.collect(8787, ga)
        self.assertNotIn("fail", [item["level"] for item in items])


class RenderAndRun(unittest.TestCase):
    def _items(self):
        return [doctor._item("运行环境", "ok", "一切正常"),
                doctor._item("系统代理", "fail", "指向本机但代理没在运行"),
                doctor._item("线路 · github.com", "warn", "只有内置候选")]

    def test_text_lists_every_item_and_conclusion(self):
        text = doctor.render_text(self._items())
        for name in ("运行环境", "系统代理", "线路 · github.com"):
            self.assertIn(name, text)
        self.assertIn("[故障]", text)
        self.assertIn("结论：", text)
        self.assertIn("系统代理", text.split("结论：", 1)[1])

    def test_json_output_and_exit_code(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = os.path.join(tmp.name, "doctor.json")
        saved = doctor.collect
        doctor.collect = lambda port, deps: self._items()
        try:
            code = doctor.run(8787, ga, out)
        finally:
            doctor.collect = saved
        self.assertEqual(code, 1)                      # 有故障项
        with open(out, encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(payload["port"], 8787)
        self.assertEqual([item["name"] for item in payload["items"]], [i["name"] for i in self._items()])

    def test_exit_code_zero_without_failures(self):
        ok_items = [doctor._item("运行环境", "ok", "一切正常")]
        saved = doctor.collect
        doctor.collect = lambda port, deps: ok_items
        try:
            self.assertEqual(doctor.run(8787, ga, None), 0)
        finally:
            doctor.collect = saved


class Wiring(unittest.TestCase):
    def test_main_exposes_doctor(self):
        self.assertTrue(callable(ga.run_doctor))

    def test_doh_reports_each_source(self):
        """probe_sources 每个源一行（自检要能看出哪个源不行）。"""
        saved = doctor.doh.probe_sources
        doctor.doh.probe_sources = lambda domain="github.com", user_agent="": [
            {"server": "AliDNS", "seconds": 0.2, "ips": 3, "error": ""},
            {"server": "Cloudflare", "seconds": 2.5, "ips": 0, "error": "URLError: timed out"}]
        try:
            item = doctor.check_doh()
        finally:
            doctor.doh.probe_sources = saved
        self.assertEqual(item["level"], "ok")
        self.assertEqual(len(item["data"]["sources"]), 2)
        self.assertIn("1/2", item["detail"])

    def test_all_doh_sources_down_is_a_failure(self):
        saved = doctor.doh.probe_sources
        doctor.doh.probe_sources = lambda domain="github.com", user_agent="": [
            {"server": "AliDNS", "seconds": 2.5, "ips": 0, "error": "URLError: timed out"}]
        try:
            self.assertEqual(doctor.check_doh()["level"], "fail")
        finally:
            doctor.doh.probe_sources = saved


if __name__ == "__main__":
    unittest.main()
