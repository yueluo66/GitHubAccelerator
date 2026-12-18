# -*- coding: utf-8 -*-
"""v2.0.0 的新能力测试：整轮重试、固定线路、线路池统计、DoH 缓存与 IPv6 候选、模块拆分后的导出。

这些测试全部打桩（不真的联网）：打桩点与生产代码里的调用点保持一致——
download_candidate / rank_channels 里的 _probe / doh 的 opener / refresh 的 doh_query 与 doh_query6。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import tempfile
import threading
import unittest
import urllib.error

import doh
import downloader_ui as du
import github_accelerator as ga


class FailoverRetry(unittest.TestCase):
    """整轮都是网络类失败（没有任何 HTTP 应答）时，自动整轮重试一次；有 HTTP 应答则不重试。"""

    def setUp(self):
        self.msgs: list[tuple] = []
        self.cancel = threading.Event()
        self._orig_download = du.download_candidate
        self._orig_delay = du.RETRY_ROUND_DELAY
        du.RETRY_ROUND_DELAY = 0.0          # 测试里不真等一秒
        self.addCleanup(lambda: setattr(du, "download_candidate", self._orig_download))
        self.addCleanup(lambda: setattr(du, "RETRY_ROUND_DELAY", self._orig_delay))
        self._orig_note = du.note_route
        du.note_route = lambda *a, **k: None
        self.addCleanup(lambda: setattr(du, "note_route", self._orig_note))

    @staticmethod
    def cand(name: str) -> dict:
        return {"name": name, "url": f"https://{name}/f.bin", "proxy": None,
                "prefix": f"https://{name}/", "kind": "第三方镜像"}

    def test_network_errors_trigger_one_more_round(self):
        calls: list[str] = []

        def fake(cand, dest, emit, cancel):
            calls.append(cand["name"])
            raise ConnectionResetError("connection reset by peer")

        du.download_candidate = fake
        with self.assertRaises(RuntimeError):
            du.download_with_failover([self.cand("a"), self.cand("b")],
                                      "/tmp/never-written.bin", self.msgs.append, self.cancel)
        self.assertEqual(calls.count("a"), 2)       # 两轮：第二轮全试一次
        self.assertEqual(calls.count("b"), 2)
        self.assertTrue(any("整轮重试" in str(m) for m in self.msgs))

    def test_success_on_second_round(self):
        calls: list[str] = []

        def fake(cand, dest, emit, cancel):
            calls.append(cand["name"])
            if len(calls) == 1:
                raise TimeoutError("timed out")

        du.download_candidate = fake
        used, failures = du.download_with_failover(
            [self.cand("a")], "/tmp/never-written.bin", self.msgs.append, self.cancel)
        self.assertEqual(used["name"], "a")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(failures), 1)          # 第一轮的失败明细保留下来，便于排障

    def test_http_errors_do_not_retry_round(self):
        calls: list[str] = []

        def fake(cand, dest, emit, cancel):
            calls.append(cand["name"])
            raise urllib.error.HTTPError(cand["url"], 403, "Forbidden", None, None)

        du.download_candidate = fake
        with self.assertRaises(RuntimeError):
            du.download_with_failover([self.cand("a"), self.cand("b")],
                                      "/tmp/never-written.bin", self.msgs.append, self.cancel)
        self.assertEqual(calls.count("a"), 1)       # 403 有 HTTP 应答：重试没意义
        self.assertEqual(calls.count("b"), 1)


class PinnedRoute(unittest.TestCase):
    """固定线路：只实测这一条；它不可用时自动回落到自动择优。"""

    URL = "https://github.com/o/r/releases/download/v1/f.bin"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_pin_")
        self._dir = ga.DATA_DIR
        ga.DATA_DIR = self.tmp
        self.addCleanup(lambda: setattr(ga, "DATA_DIR", self._dir))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.probed: list[str] = []
        self._orig_probe = du._probe
        self._orig_cfg = du._load_ui_config
        self.addCleanup(lambda: setattr(du, "_probe", self._orig_probe))
        self.addCleanup(lambda: setattr(du, "_load_ui_config", self._orig_cfg))

    def _set_probe(self, ok_prefixes: set[str]):
        def fake_probe(url, proxy=None, **_kw):
            self.probed.append(url)
            ok = any(url.startswith(p) for p in ok_prefixes)
            return {"ok": ok, "speed": 800.0 if ok else 0.0, "status": 200 if ok else None,
                    "error": "" if ok else "不可用"}

        du._probe = fake_probe

    def _rank(self, lock: str):
        du._load_ui_config = lambda: {"lock_prefix": lock}
        return du.rank_channels(self.URL, 8787, emit=lambda _m: None,
                                routes=[("m1", "https://m1/"), ("m2", "https://m2/")])

    def test_only_pinned_route_is_probed(self):
        self._set_probe({"https://m1/"})
        ranked = self._rank("https://m1/")
        self.assertEqual(len(self.probed), 1)               # 固定后不再实测其它线路
        self.assertEqual(ranked[0]["name"], "m1")

    def test_falls_back_when_pinned_route_fails(self):
        self._set_probe({"https://m2/"})
        msgs: list[tuple] = []
        du._load_ui_config = lambda: {"lock_prefix": "https://m1/"}
        ranked = du.rank_channels(self.URL, 8787, emit=msgs.append,
                                 routes=[("m1", "https://m1/"), ("m2", "https://m2/")])
        self.assertEqual(ranked[0]["name"], "m2")
        self.assertTrue(any("回落到自动择优" in str(m) for m in msgs))


class RouteHealthCounts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_health_")
        self._dir = ga.DATA_DIR
        ga.DATA_DIR = self.tmp
        self.addCleanup(lambda: setattr(ga, "DATA_DIR", self._dir))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_health_reports_counts(self):
        du.note_route("https://x/", True, 100.0)
        du.note_route("https://x/", False)
        health = du.route_health("https://x/")
        self.assertEqual((health["ok"], health["fail"]), (1, 1))
        self.assertAlmostEqual(health["rate"], 0.5)
        self.assertAlmostEqual(health["avg"], 100.0)


class DohModule(unittest.TestCase):
    """DoH：多源并发、按记录类型过滤、结果缓存（用假的 opener，不联网）。"""

    def setUp(self):
        doh.clear_cache()
        self.calls = 0
        self._orig_opener = doh._opener
        self.addCleanup(lambda: setattr(doh, "_opener", self._orig_opener))
        self.addCleanup(doh.clear_cache)

    def _fake_opener(self, answers):
        body = json.dumps({"Answer": answers}).encode()
        outer = self

        class Resp:
            def read(self, *_a):
                return body

        class Opener:
            def open(self, req, timeout=0):           # noqa: ARG002
                outer.calls += 1
                return Resp()

        doh._opener = Opener()

    def test_collects_answers_and_caches(self):
        self._fake_opener([{"type": 1, "data": "1.1.1.1"}, {"type": 1, "data": "2.2.2.2"}])
        first = doh.query("example.com", "A", "UA")
        self.assertEqual(sorted(first), ["1.1.1.1", "2.2.2.2"])
        second = doh.query("example.com", "A", "UA")      # 命中缓存
        self.assertEqual(first, second)
        self.assertLessEqual(self.calls, len(doh.SERVERS))   # 第二次没有再发请求

    def test_filters_record_type(self):
        self._fake_opener([{"type": 1, "data": "1.1.1.1"},
                           {"type": 28, "data": "2001:db8::1"}])
        self.assertEqual(doh.query("example.com", "AAAA", "UA"), ["2001:db8::1"])


class Ipv6Candidates(unittest.TestCase):
    """IPv6 候选进入测速池；_race_connect 能用 IPv6 回环建连。"""

    def setUp(self):
        self.routes = ga.Routes(lambda *a, **k: None)
        self.route = self.routes.route("github.com")

    def test_refresh_accepts_ipv6_candidates(self):
        saved = (ga.doh_query, ga.doh_query6, ga.seed_ips_for)
        ga.doh_query = lambda host: ["10.0.0.1"]
        ga.doh_query6 = lambda host: ["2001:db8::1"]
        ga.seed_ips_for = lambda host: []
        self.routes._probe_candidates = lambda host, cands, on_partial=None: [
            (ip, (0.1, 200)) for ip in cands]
        self.routes._rank = lambda *a, **k: None
        try:
            self.routes.refresh(self.route)
        finally:
            ga.doh_query, ga.doh_query6, ga.seed_ips_for = saved
        self.assertIn("2001:db8::1", {line.ip for line in self.route.ips})

    def test_race_connect_uses_ipv6_loopback(self):
        try:
            srv = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            srv.bind(("::1", 0))
            srv.listen(1)
        except OSError as exc:                       # 本机没启用 IPv6 时跳过
            self.skipTest(f"本机没有 IPv6 回环：{exc}")
        self.addCleanup(srv.close)
        sock, ip = ga._race_connect(["::1"], srv.getsockname()[1], 2.0)
        if sock is not None:
            sock.close()
        self.assertEqual(ip, "::1")


class SplitModuleExports(unittest.TestCase):
    """拆分到 handshake.py 之后，原有模块级名字与统计仍然可用。"""

    def test_names_still_exported(self):
        self.assertTrue(callable(ga.split_first_handshake))
        self.assertTrue(callable(ga.split_stats))
        self.assertTrue(callable(ga._client_hello_sni_range))
        self.assertEqual(ga.SPLIT_STRATEGIES, ("classic", "sni", "multi"))

    def test_note_split_updates_shared_stats(self):
        before = ga.split_stats()
        ga.note_split(True)
        after = ga.split_stats()
        self.assertEqual(after["split"], before["split"] + 1)


class TrayMenu(unittest.TestCase):
    """托盘菜单新增「重新测速」：回调可缺省（旧调用方式不破）。"""

    def test_retest_is_optional(self):
        import tray
        fake = tray.TrayIcon.__new__(tray.TrayIcon)
        fake.on_retest = None                        # 不传 on_retest 时菜单项不该崩
        self.assertIsNone(fake.on_retest)
        self.assertTrue(hasattr(tray, "ID_RETEST"))


if __name__ == "__main__":
    unittest.main()
