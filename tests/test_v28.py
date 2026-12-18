# -*- coding: utf-8 -*-
"""v2.8.0 回归测试：下载通道测速的可用性优化。

- 探测失败不再把整段 URLError / SSL 堆栈塞进界面，统一压成短中文；
- 连续失败 3 次以上的线路本轮跳过（有其它候选时），不再每次下载都挨个等超时；
- 不可用通道在界面最多显示 3 条，其余折叠成一行汇总。

全部打桩、不联网：python -m unittest tests.test_v28 -v
"""
from __future__ import annotations

import os
import shutil
import socket
import ssl
import tempfile
import unittest
import urllib.error
from unittest import mock

import github_accelerator as ga
import downloader_ui as du
import mirrors


class FriendlyErrors(unittest.TestCase):
    """异常 → 短中文：界面列宽有限，长堆栈会把状态列撑爆。"""

    def test_dns_failure(self):
        exc = urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))
        self.assertEqual(mirrors._friendly_error(exc), "域名解析失败")

    def test_tls_handshake_failure(self):
        exc = ssl.SSLError(1, "[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE] sslv3 alert handshake failure")
        self.assertEqual(mirrors._friendly_error(exc), "TLS 握手失败")

    def test_tls_unexpected_eof(self):
        exc = ssl.SSLError(1, "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol")
        self.assertEqual(mirrors._friendly_error(exc), "TLS 连接被中断")

    def test_timeout(self):
        self.assertEqual(mirrors._friendly_error(TimeoutError("The read operation timed out")), "连接超时")

    def test_connection_reset(self):
        self.assertEqual(mirrors._friendly_error(ConnectionResetError(10054, "连接被重置")), "连接被重置")

    def test_unknown_keeps_type_and_short_text(self):
        self.assertTrue(mirrors._friendly_error(ValueError("x" * 100)).startswith("ValueError: "))

    def test_probe_maps_dns_error(self):
        def boom(*_a, **_kw):
            raise urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))

        with mock.patch.object(mirrors, "_open", side_effect=boom):
            info = mirrors._probe("https://no-such.invalid/x")
        self.assertFalse(info["ok"])
        self.assertEqual(info["error"], "域名解析失败")

    def test_probe_keeps_http_status(self):
        exc = urllib.error.HTTPError("https://x/", 429, "Too Many Requests", {}, None)
        with mock.patch.object(mirrors, "_open", side_effect=exc):
            info = mirrors._probe("https://x/")
        self.assertEqual(info["status"], 429)
        self.assertEqual(info["error"], "HTTP 429")


class RankSkipsColdRoutes(unittest.TestCase):
    """连续失败 3 次以上的镜像不再每轮都测；所有候选都冷时仍兜底全测。"""

    URL = "https://github.com/o/r/releases/download/v1/f.bin"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_v28_")
        self._dir = ga.DATA_DIR
        ga.DATA_DIR = self.tmp
        self.addCleanup(lambda: setattr(ga, "DATA_DIR", self._dir))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.probed: list[str] = []
        self.msgs: list[tuple] = []

    def _candidates(self, *_a, **_kw):
        return [("原始地址", self.URL), ("dead", "https://dead/" + self.URL),
                ("ok", "https://ok/" + self.URL), ("slow", "https://slow/" + self.URL)]

    def _probe(self, link, proxy=None, **_kw):
        self.probed.append(link)
        return {"ok": True, "speed": 100.0, "status": 200, "error": ""}

    def _rank(self):
        with mock.patch.object(ga, "download_candidates", side_effect=self._candidates), \
                mock.patch.object(du, "_probe", side_effect=self._probe), \
                mock.patch.object(du, "_load_ui_config", return_value={}), \
                mock.patch.object(du, "university_candidates", return_value=[]):
            return du.rank_channels(self.URL, 8787, emit=self.msgs.append, routes=[])

    def test_cold_route_is_skipped(self):
        for _ in range(mirrors.SKIP_STREAK):
            du.note_route("https://dead/", False)
        ranked = self._rank()
        self.assertFalse(any("dead" in link for link in self.probed))
        self.assertTrue(any("已跳过 1 条" in str(m) for m in self.msgs))
        self.assertIn("ok", [row["name"] for row in ranked])
        self.assertTrue(any("通道测速完成" in str(m) for m in self.msgs))

    def test_all_cold_still_probed_as_fallback(self):
        for prefix in ("https://dead/", "https://ok/", "https://slow/"):
            for _ in range(mirrors.SKIP_STREAK):
                du.note_route(prefix, False)
        self._rank()
        self.assertEqual(len([link for link in self.probed if "dead" in link]), 1)

    def test_warm_route_is_not_skipped(self):
        du.note_route("https://dead/", False)
        du.note_route("https://dead/", False)
        du.note_route("https://dead/", True, 10.0)      # 连挂两次后成功，计数清零
        self._rank()
        self.assertTrue(any("dead" in link for link in self.probed))


class CollapseUnavailable(unittest.TestCase):
    def test_only_first_three_unavailable_rows_are_kept(self):
        rows = [("a", "第三方镜像", "12.0 KB/s"),
                ("b", "第三方镜像", "不可用（域名解析失败）"),
                ("c", "本工具直连", "19.8 KB/s")]
        rows += [(f"x{i}", "第三方镜像", "不可用（连接超时）") for i in range(8)]
        visible, hidden = du._collapse_unavailable(rows, 3)
        self.assertEqual([row[0] for row in visible[:2]], ["a", "c"])
        self.assertEqual(len([row for row in visible if "不可用" in row[2]]), 3)
        self.assertEqual(hidden, 6)

    def test_nothing_to_collapse(self):
        rows = [("a", "第三方镜像", "12.0 KB/s"), ("b", "第三方镜像", "不可用（连接超时）")]
        visible, hidden = du._collapse_unavailable(rows, 3)
        self.assertEqual(len(visible), 2)
        self.assertEqual(hidden, 0)


if __name__ == "__main__":
    unittest.main()