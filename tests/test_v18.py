# -*- coding: utf-8 -*-
"""v1.8.0 回归测试：PAC 脚本、代理范围、线路锁定、非阻塞转发、设置与日志。

运行：python tests/test_v18.py
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import github_accelerator as ga  # noqa: E402


class PacScript(unittest.TestCase):
    def test_github_hosts_go_through_proxy(self):
        script = ga.pac_script(8787)
        self.assertIn("PROXY 127.0.0.1:8787", script)
        for suffix in ga.ACCELERATED_SUFFIXES:
            self.assertIn(f'"{suffix}"', script)
            self.assertIn(f'dnsDomainIs(host, ".{suffix}")', script)

    def test_other_hosts_are_direct(self):
        self.assertIn('return "DIRECT";', ga.pac_script(8787))

    def test_fallback_keeps_user_proxy(self):
        script = ga.pac_script(9000, "PROXY 127.0.0.1:7890")
        self.assertIn('return "PROXY 127.0.0.1:7890";', script)

    def test_local_addresses_never_proxied(self):
        script = ga.pac_script(8787)
        self.assertIn("isPlainHostName(host)", script)
        self.assertIn('shExpMatch(host, "127.*")', script)

    def test_pac_url(self):
        self.assertEqual(ga.pac_url(8787), "http://127.0.0.1:8787/proxy.pac")


class ProxyServerValue(unittest.TestCase):
    def test_plain_value(self):
        self.assertEqual(ga._proxy_server_to_pac("127.0.0.1:7890"), "PROXY 127.0.0.1:7890")

    def test_per_scheme_value_prefers_https(self):
        value = "http=1.2.3.4:8080;https=5.6.7.8:8443"
        self.assertEqual(ga._proxy_server_to_pac(value), "PROXY 5.6.7.8:8443")

    def test_empty_and_invalid(self):
        self.assertEqual(ga._proxy_server_to_pac(""), "")
        self.assertEqual(ga._proxy_server_to_pac("garbage"), "")


class FakeRegistry:
    """把 SystemProxy 的注册表读写换成内存字典，避免测试动用户的真实系统代理。"""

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


class SystemProxyModes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._data_dir = ga.DATA_DIR
        ga.DATA_DIR = self.tmp.name
        self.reg = FakeRegistry({"ProxyEnable": 1, "ProxyServer": "127.0.0.1:7890",
                                 "ProxyOverride": "<local>", "AutoConfigURL": None})
        self.reg.install()
        self.addCleanup(self.reg.restore)
        self.addCleanup(lambda: setattr(ga, "DATA_DIR", self._data_dir))
        self.addCleanup(self.tmp.cleanup)

    def test_pac_mode_only_touches_autoconfig(self):
        proxy = ga.SystemProxy(8787, lambda *a, **k: None, "pac")
        proxy.enable()
        self.assertEqual(self.reg.values["AutoConfigURL"], "http://127.0.0.1:8787/proxy.pac")
        # 用户原有的手动代理一个字节都没动：PAC 取不到时系统退回原状
        self.assertEqual(self.reg.values["ProxyServer"], "127.0.0.1:7890")
        self.assertEqual(self.reg.values["ProxyEnable"], 1)
        proxy.disable()
        self.assertIsNone(self.reg.values.get("AutoConfigURL"))
        self.assertEqual(self.reg.values["ProxyServer"], "127.0.0.1:7890")

    def test_global_mode_sets_manual_proxy(self):
        proxy = ga.SystemProxy(8787, lambda *a, **k: None, "global")
        proxy.enable()
        self.assertEqual(self.reg.values["ProxyServer"], "127.0.0.1:8787")
        self.assertEqual(self.reg.values["ProxyEnable"], 1)
        proxy.disable()
        self.assertEqual(self.reg.values["ProxyServer"], "127.0.0.1:7890")

    def test_pac_mode_does_not_overwrite_foreign_change(self):
        proxy = ga.SystemProxy(8787, lambda *a, **k: None, "pac")
        proxy.enable()
        self.reg.values["AutoConfigURL"] = "http://someone.else/proxy.pac"   # 别的软件改了设置
        proxy.disable()
        self.assertEqual(self.reg.values["AutoConfigURL"], "http://someone.else/proxy.pac")

    def test_repair_stale_cleans_leftover_pac(self):
        self.reg.values["AutoConfigURL"] = "http://127.0.0.1:8787/proxy.pac"
        ga.SystemProxy(8787, lambda *a, **k: None, "pac").repair_stale()
        self.assertIsNone(self.reg.values.get("AutoConfigURL"))


class GitProxyKeys(unittest.TestCase):
    def test_pac_mode_is_url_scoped(self):
        proxy = ga.GitProxy(8787, lambda *a, **k: None, "pac")
        self.assertEqual(proxy.active_keys, ga.GitProxy.URL_KEYS)
        self.assertNotIn("http.proxy", proxy.active_keys)

    def test_global_mode_uses_global_keys(self):
        proxy = ga.GitProxy(8787, lambda *a, **k: None, "global")
        self.assertEqual(proxy.active_keys, ga.GitProxy.KEYS)


class RouteLock(unittest.TestCase):
    def setUp(self):
        self.routes = ga.Routes(lambda *a, **k: None)

    def test_locked_line_wins(self):
        route = self.routes.route("github.com")
        route.ips = [ga.Line("1.1.1.1", 0.1), ga.Line("2.2.2.2", 0.2)]
        route.tested_at = 1e18          # 视为新鲜，不会触发重新测速
        self.routes.set_lock("2.2.2.2")
        self.assertEqual(self.routes.get_ip("github.com"), "2.2.2.2")

    def test_locked_line_falls_back_while_cooling(self):
        import time
        route = self.routes.route("github.com")
        route.ips = [ga.Line("1.1.1.1", 0.1)]
        route.tested_at = time.time()
        self.routes.set_lock("2.2.2.2")
        route.cooldown["2.2.2.2"] = time.time() + 60      # 锁定的线路刚失败过
        self.assertEqual(self.routes.get_ip("github.com"), "1.1.1.1")

    def test_unlock_restores_auto(self):
        route = self.routes.route("github.com")
        route.ips = [ga.Line("1.1.1.1", 0.1)]
        route.tested_at = 1e18
        self.routes.set_lock("2.2.2.2")
        self.routes.set_lock("")
        self.assertEqual(self.routes.get_ip("github.com"), "1.1.1.1")


class SniRuntimeDetection(unittest.TestCase):
    def setUp(self):
        # refresh() 调的是模块级的 doh_query，必须打补丁到模块上；否则测试会真的去连加密 DNS
        self._doh = ga.doh_query
        ga.doh_query = lambda host: ["1.1.1.1"]
        self.addCleanup(lambda: setattr(ga, "doh_query", self._doh))

    def test_not_blocked_before_any_probe(self):
        routes = ga.Routes(lambda *a, **k: None)
        self.assertIsNone(routes.sni_blocked_reason("gist.github.com"))

    def test_blocked_only_after_total_failure(self):
        messages = []
        routes = ga.Routes(lambda m, level="info": messages.append((m, level)))
        route = routes.route("gist.github.com")
        routes._probe_candidates = lambda host, candidates, on_partial=None: [(ip, None) for ip in candidates]
        routes.refresh(route)
        self.assertIsNotNone(routes.sni_blocked_reason("gist.github.com"))
        self.assertTrue(any("gist.github.com" in m for m, _ in messages))

    def test_working_host_is_never_marked_blocked(self):
        routes = ga.Routes(lambda *a, **k: None)
        route = routes.route("gist.github.com")
        routes._probe_candidates = lambda host, candidates, on_partial=None: [(ip, (0.2, 200)) for ip in candidates]
        routes._rank = lambda *a, **k: None
        routes.refresh(route)
        self.assertIsNone(routes.sni_blocked_reason("gist.github.com"))


class DegradedNotice(unittest.TestCase):
    """测速降级要看得见，但「样本本来就短、测不出速度」是正常情况，不能误报。"""

    def setUp(self):
        self.messages = []
        self.routes = ga.Routes(lambda m, level="info": self.messages.append((m, level)))
        self._measure_line = ga.measure_line
        self.addCleanup(lambda: setattr(ga, "measure_line", self._measure_line))

    def _rank(self, result):
        ga.measure_line = lambda *a, **k: result
        lines = [ga.Line("10.0.0.1", 0.2), ga.Line("10.0.0.2", 0.3)]
        self.routes._rank("api.github.com", lines)
        return lines

    def test_broken_sample_is_reported(self):
        self._rank((0.2, None, 404))                  # 样本资源失效（返回 404）
        self.assertIn("api.github.com", self.routes.degraded)
        self.assertIn("404", self.routes.degraded["api.github.com"])
        self.assertTrue(any(level == "warn" for _, level in self.messages))

    def test_short_sample_is_not_reported(self):
        self._rank((0.2, None, 200))                  # 状态正常但内容太短，测不出速度：正常情况
        self.assertNotIn("api.github.com", self.routes.degraded)

    def test_working_sample_clears_notice(self):
        self.routes.degraded["api.github.com"] = "旧原因"
        lines = self._rank((0.2, 120.0, 200))         # 测出了速度
        self.assertNotIn("api.github.com", self.routes.degraded)
        self.assertTrue(all(line.score is not None for line in lines))

    def test_note_is_keyed_by_host(self):
        self.routes._note_degraded("github.com", "原因 A")
        self.routes._note_degraded("api.github.com", "原因 B")
        self.assertEqual(self.routes.degraded["github.com"], "原因 A")
        self.assertEqual(self.routes.degraded["api.github.com"], "原因 B")


class RaceConnect(unittest.TestCase):
    """阶梯式并行建连：首选优先，卡住才并行下一条，失败线路记入回调。"""

    def setUp(self):
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(8)
        self.port = self.server.getsockname()[1]
        self.addCleanup(self.server.close)

    def test_first_line_wins_immediately(self):
        """首选线路正常时应当立刻返回，不该等 delay（否则等于给每个请求白加延迟）。"""
        import time
        started = time.perf_counter()
        sock, ip = ga._race_connect(["127.0.0.1", "192.0.2.1"], self.port, 3.0)
        elapsed = time.perf_counter() - started
        self.assertEqual(ip, "127.0.0.1")
        sock.close()
        self.assertLess(elapsed, ga.RACE_DELAY)

    def test_falls_through_to_next_line(self):
        failed = []
        sock, ip = ga._race_connect(["192.0.2.1", "127.0.0.1"], self.port, 3.0,
                                    on_fail=failed.append)   # 192.0.2.1 是不可达地址
        self.assertIsNotNone(sock)
        self.assertEqual(ip, "127.0.0.1")
        sock.close()
        # 落败的线路只是「慢」，没有被判失败：不该把它打进停用期，否则好线路会被误伤
        self.assertNotIn("127.0.0.1", failed)

    def test_all_fail_returns_none(self):
        failed = []
        sock, ip = ga._race_connect(["192.0.2.1", "192.0.2.2"], self.port, 0.5, on_fail=failed.append)
        self.assertIsNone(sock)
        self.assertIsNone(ip)
        self.assertEqual(sorted(failed), ["192.0.2.1", "192.0.2.2"])

    def test_empty_list(self):
        self.assertEqual(ga._race_connect([], 443, 1.0), (None, None))


class RaceCandidates(unittest.TestCase):
    def setUp(self):
        self.routes = ga.Routes(lambda *a, **k: None)
        self.route = self.routes.route("github.com")
        self.route.ips = [ga.Line("1.1.1.1", 0.1), ga.Line("2.2.2.2", 0.2), ga.Line("3.3.3.3", 0.3)]
        self.route.tested_at = 1e18

    def test_top_ips_respects_limit(self):
        self.assertEqual(self.route.top_ips(2), ["1.1.1.1", "2.2.2.2"])

    def test_cooling_lines_are_skipped(self):
        import time
        self.route.cooldown["1.1.1.1"] = time.time() + 60
        self.assertEqual(self.route.top_ips(3), ["2.2.2.2", "3.3.3.3"])

    def test_locked_line_goes_first(self):
        self.routes.set_lock("3.3.3.3")
        ips = self.routes.race_ips("github.com", 3)
        self.assertEqual(ips[0], "3.3.3.3")
        self.assertNotIn("3.3.3.3", ips[1:])

    def test_note_hit_counts_usage(self):
        before = self.route.hits
        self.routes.note_hit("github.com")
        self.assertEqual(self.route.hits, before + 1)

    def test_live_samples_are_per_line(self):
        import time
        now = time.time()
        self.route.note_speed(now, 100.0, "1.1.1.1")
        self.route.note_speed(now, 10.0, "2.2.2.2")
        self.assertEqual(self.route.live_values(now, "1.1.1.1"), [100.0])
        self.assertEqual(self.route.live_values(now, "2.2.2.2"), [10.0])


class Settings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._file = ga.SETTINGS_FILE
        ga.SETTINGS_FILE = os.path.join(self.tmp.name, "settings.json")
        ga._settings_cache = None
        self.addCleanup(lambda: setattr(ga, "SETTINGS_FILE", self._file))
        self.addCleanup(lambda: setattr(ga, "_settings_cache", None))
        self.addCleanup(self.tmp.cleanup)

    def test_defaults(self):
        settings = ga.load_settings()
        self.assertEqual(settings["proxy_mode"], "pac")
        self.assertTrue(settings["minimize_to_tray"])

    def test_roundtrip(self):
        ga.save_settings(proxy_mode="global", lock_line="1.2.3.4")
        ga._settings_cache = None
        settings = ga.load_settings()
        self.assertEqual(settings["proxy_mode"], "global")
        self.assertEqual(settings["lock_line"], "1.2.3.4")

    def test_corrupt_file_falls_back_to_defaults(self):
        with open(ga.SETTINGS_FILE, "w", encoding="utf-8") as fh:
            fh.write("{ not json")
        ga._settings_cache = None
        self.assertEqual(ga.load_settings()["proxy_mode"], "pac")


class FileLog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._dir, self._file = ga.DATA_DIR, ga.LOG_FILE
        ga.DATA_DIR = self.tmp.name
        ga.LOG_FILE = os.path.join(self.tmp.name, "app.log")
        self.addCleanup(lambda: setattr(ga, "DATA_DIR", self._dir))
        self.addCleanup(lambda: setattr(ga, "LOG_FILE", self._file))
        self.addCleanup(self.tmp.cleanup)

    def test_writes_and_rotates(self):
        ga.file_log("hello", "warn")
        with open(ga.LOG_FILE, encoding="utf-8") as fh:
            self.assertIn("hello", fh.read())
        ga.LOG_MAX_BYTES = 10          # 触发轮转
        ga.file_log("second line that is long enough")
        self.assertTrue(os.path.exists(ga.LOG_FILE + ".1"))

    def test_never_raises(self):
        ga.LOG_FILE = os.path.join(self.tmp.name, "missing-dir", "x", "app.log")
        ga.file_log("should not raise")     # 目录不存在也不该抛异常


class SplitStats(unittest.TestCase):
    def test_counting(self):
        before = ga.split_stats()
        ga.note_split(True)
        ga.note_split(False)
        after = ga.split_stats()
        self.assertEqual(after["split"], before["split"] + 1)
        self.assertEqual(after["intact"], before["intact"] + 1)


def _record(payload: bytes, version: bytes = b"\x03\x01") -> bytes:
    return b"\x16" + version + len(payload).to_bytes(2, "big") + payload


class Pipe(unittest.TestCase):
    """用两对 socketpair 验证非阻塞转发：双向数据、握手拆分、背压、半关闭。"""

    def setUp(self):
        self.client_side, self.proxy_client = socket.socketpair()
        self.proxy_upstream, self.upstream_side = socket.socketpair()
        self.addCleanup(self._close_all)

    def _close_all(self):
        for sock in (self.client_side, self.proxy_client, self.proxy_upstream, self.upstream_side):
            try:
                sock.close()
            except OSError:
                pass

    def _run_pipe(self, split=False, meter=None):
        thread = threading.Thread(
            target=ga._pipe, args=(self.proxy_client, self.proxy_upstream, split, None, meter), daemon=True)
        thread.start()
        return thread

    def _recv_exact(self, sock, size, timeout=10.0):
        sock.settimeout(timeout)
        buf = b""
        while len(buf) < size:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
        return buf

    def test_bidirectional_transfer(self):
        self._run_pipe()
        self.client_side.sendall(b"ping")
        self.assertEqual(self._recv_exact(self.upstream_side, 4), b"ping")
        self.upstream_side.sendall(b"pong")
        self.assertEqual(self._recv_exact(self.client_side, 4), b"pong")

    def test_handshake_is_split_into_two_records(self):
        ga.SPLIT_ENABLED = True
        self._run_pipe(split=True)
        payload = b"\x01" + b"A" * 200
        self.client_side.sendall(_record(payload))
        got = self._recv_exact(self.upstream_side, len(payload) + 10)
        self.assertEqual(got, _record(b"\x01") + _record(payload[1:]))

    def test_split_can_be_disabled(self):
        ga.SPLIT_ENABLED = False
        self.addCleanup(lambda: setattr(ga, "SPLIT_ENABLED", True))
        self._run_pipe(split=True)
        payload = b"\x01" + b"A" * 50
        self.client_side.sendall(_record(payload))
        got = self._recv_exact(self.upstream_side, len(payload) + 5)
        self.assertEqual(got, _record(payload))

    def test_slow_client_does_not_deadlock(self):
        """上游猛发、客户端先不读：以前会卡死在写客户端上；现在靠背压与非阻塞写继续推进。"""
        self._run_pipe()
        total = 4 * 1024 * 1024
        received = []

        def drain():
            received.append(self._recv_exact(self.client_side, total, timeout=30.0))

        reader = threading.Thread(target=drain, daemon=True)
        self.upstream_side.sendall(b"x" * 65536)
        reader.start()                      # 客户端开始读之前先让上游灌一批数据
        self.upstream_side.sendall(b"y" * (total - 65536))
        reader.join(30.0)
        self.assertFalse(reader.is_alive(), "客户端读取超时：转发被卡住了")
        self.assertEqual(len(received[0]), total)

    def test_half_close_propagates(self):
        self._run_pipe()
        self.client_side.sendall(b"bye")
        self.client_side.shutdown(socket.SHUT_WR)
        self.assertEqual(self._recv_exact(self.upstream_side, 3), b"bye")
        # 客户端关了写方向，上游应该读到 EOF，而不是连接被整个掐断
        self.upstream_side.settimeout(5.0)
        self.assertEqual(self.upstream_side.recv(16), b"")

    def test_meter_observes_download(self):
        meter = ga.ConnMeter()
        self._run_pipe(meter=meter)
        self.upstream_side.sendall(b"z" * (ga.METER_MIN_BYTES * 2))
        self._recv_exact(self.client_side, ga.METER_MIN_BYTES * 2)
        self.client_side.shutdown(socket.SHUT_WR)
        self.upstream_side.shutdown(socket.SHUT_WR)


class StreamingPublish(unittest.TestCase):
    """候选池变大后，探测必须边连上边发布，不能等全部探测完——否则启动后第一个请求白等到超时。"""

    def setUp(self):
        self.routes = ga.Routes(lambda *a, **k: None)
        self.route = self.routes.route("github.com")

    @staticmethod
    def _patch_doh():
        """doh_query / seed_ips_for 是模块级函数，测试里要打模块的补丁（否则会真去联网）。"""
        import contextlib

        @contextlib.contextmanager
        def ctx():
            saved = (ga.doh_query, ga.doh_query6, ga.seed_ips_for)
            ga.doh_query = lambda host: []
            ga.doh_query6 = lambda host: []          # IPv6 候选同样要打桩，否则会真的去查加密 DNS
            ga.seed_ips_for = lambda host: []
            try:
                yield
            finally:
                ga.doh_query, ga.doh_query6, ga.seed_ips_for = saved
        return ctx()

    @staticmethod
    def _patch_doh():
        """doh_query / seed_ips_for 是模块级函数，测试里要打模块的补丁（否则会真去联网）。"""
        import contextlib

        @contextlib.contextmanager
        def ctx():
            saved = (ga.doh_query, ga.doh_query6, ga.seed_ips_for)
            ga.doh_query = lambda host: []
            ga.doh_query6 = lambda host: []          # IPv6 候选同样要打桩，否则会真的去查加密 DNS
            ga.seed_ips_for = lambda host: []
            try:
                yield
            finally:
                ga.doh_query, ga.doh_query6, ga.seed_ips_for = saved
        return ctx()

    def test_publishes_each_line_as_it_is_found(self):
        """探测每连上一条就回调发布，最终线路数与候选数一致。"""
        cands = ["10.0.0.1", "10.0.0.2", "10.0.0.3"]
        published: list[str] = []

        def probe(host, candidates, on_partial=None):
            out = []
            for ip in candidates:
                out.append((ip, (0.2, 200)))
                if on_partial:
                    on_partial([(ip, 0.2, 200)])
                    published.append(ip)
            return out

        self.routes._probe_candidates = probe
        original = ga.doh_query
        ga.doh_query = lambda host: cands          # doh_query 是模块级函数，要打模块的补丁
        original6 = ga.doh_query6
        ga.doh_query6 = lambda host: []            # IPv6 候选也要打桩（否则真去查加密 DNS）
        original_seed = ga.seed_ips_for
        ga.seed_ips_for = lambda host: []
        try:
            self.routes._rank = lambda *a, **k: None
            self.routes.refresh(self.route)
        finally:
            ga.doh_query = original
            ga.doh_query6 = original6
            ga.seed_ips_for = original_seed
        self.assertEqual(published, cands)                      # 每条都被单独发布过
        self.assertEqual({line.ip for line in self.route.ips}, set(cands))

    def test_waiting_request_gets_a_line_early(self):
        """模拟「预热还没跑完就有请求进来」：线路应当已经可用，而不是干等到超时。"""
        published = threading.Event()

        def slow_probe(host, cands, on_partial=None):
            for i, ip in enumerate(cands):
                if i == 3:                      # 前 3 条慢，第 4 条立刻连上
                    on_partial([(ip, 0.2, 200)])
                    published.set()
                time.sleep(0.02)
            return [(ip, (0.2, 200)) for ip in cands]

        self.routes._probe_candidates = slow_probe
        # 直接打模块补丁（以前这里只构造了上下文管理器却没 with 进入，实际会去真连加密 DNS，测试变成看网络脸色）
        saved = (ga.doh_query, ga.doh_query6, ga.seed_ips_for)
        ga.doh_query = lambda host: ["10.0.0.1", "10.0.0.2", "10.0.0.3", "10.0.0.4", "10.0.0.5"]
        ga.doh_query6 = lambda host: []
        ga.seed_ips_for = lambda host: []
        try:
            threading.Thread(target=self.routes.refresh, args=(self.route,), daemon=True).start()
            self.assertTrue(published.wait(5), "应当有线路被流式发布")
            self.assertTrue(self.route.wait_ips(5), "等待中的请求应当立刻拿到线路")
        finally:
            ga.doh_query, ga.doh_query6, ga.seed_ips_for = saved

    def test_does_not_clobber_ranked_lines(self):
        """已有排好序的线路时（定期复检），探测期间不覆盖它们。"""
        ranked = ga.Line("1.2.3.4", 0.1)
        ranked.score = 1.5
        self.route.ips = [ranked]
        seen: list[list] = []

        def probe(host, cands, on_partial=None):
            for ip in cands:
                if on_partial:
                    on_partial([(ip, 0.1, 200)])
                    seen.append([line.ip for line in self.route.ips])
            return [(ip, (0.1, 200)) for ip in cands]

        self.routes._probe_candidates = probe
        saved = (ga.doh_query, ga.doh_query6, ga.seed_ips_for)
        ga.doh_query = lambda host: ["5.6.7.8"]
        ga.doh_query6 = lambda host: []
        ga.seed_ips_for = lambda host: []
        try:
            self.routes.refresh(self.route)
        finally:
            ga.doh_query, ga.doh_query6, ga.seed_ips_for = saved
        self.assertTrue(seen, "探测期间应当触发过流式发布回调")
        # 已有评分线路时，探测期间不该被流式发布污染
        self.assertEqual(seen[0], ["1.2.3.4"])


class PipeMeter(unittest.TestCase):
    def test_meter_needs_enough_data(self):
        meter = ga.ConnMeter()
        meter.feed(1024, 0.0)
        meter.feed(1024, 0.1)
        self.assertIsNone(meter.speed())

    def test_meter_reports_speed(self):
        meter = ga.ConnMeter()
        now = 0.0
        for _ in range(40):
            meter.feed(4096, now)
            now += 0.05
        self.assertIsNotNone(meter.speed())


if __name__ == "__main__":
    unittest.main(verbosity=2)
