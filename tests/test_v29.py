# -*- coding: utf-8 -*-
"""v2.9.0 回归测试：镜像 IP 优选与分段数收敛。

- 优选 IP 读取（内置种子 / 用户 mirror_ips.json 覆盖）；
- rank_channels 把优选 IP 传给探测，并把探测成功的 IP 带进候选；
- download_candidate 把 IP 继续传给 Range 探测与单连接/分段下载；
- 分段数从 8 收敛到 4：小文件 2 段、中大文件 3 段、大文件 4 段。

全部打桩、不联网：python -m unittest tests.test_v29 -v
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest import mock

import downloader_ui as du
import github_accelerator as ga
import mirrors
import transfer


class PreferredIp(unittest.TestCase):
    URL = "https://github.com/o/r/releases/download/v1/f.bin"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_v29_")
        self._dir = ga.DATA_DIR
        ga.DATA_DIR = self.tmp
        self.addCleanup(lambda: setattr(ga, "DATA_DIR", self._dir))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_builtin_seed_for_gh_proxy(self):
        self.assertEqual(mirrors.preferred_ip("https://gh-proxy.com/"), "172.64.145.93")

    def test_user_file_overrides_builtin(self):
        with open(os.path.join(self.tmp, "mirror_ips.json"), "w", encoding="utf-8") as fh:
            json.dump({"gh-proxy.com": "1.2.3.4"}, fh)
        self.assertEqual(mirrors.preferred_ip("https://gh-proxy.com/"), "1.2.3.4")

    def test_broken_user_file_falls_back_to_builtin(self):
        with open(os.path.join(self.tmp, "mirror_ips.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertEqual(mirrors.preferred_ip("https://gh-proxy.com/"), "172.64.145.93")

    def test_unknown_host_has_no_ip(self):
        self.assertEqual(mirrors.preferred_ip("https://unknown.example/"), "")


class IpPlumbing(unittest.TestCase):
    URL = "https://github.com/o/r/releases/download/v1/f.bin"

    def test_rank_channels_passes_preferred_ip_to_probe(self):
        got = []

        def fake_candidates(*_a, **_kw):
            return [("原始地址", self.URL), ("gh-proxy.com", "https://gh-proxy.com/" + self.URL)]

        def fake_probe(url, proxy=None, **kwargs):
            got.extend(kwargs.get("ips") or [])
            return {"ok": True, "speed": 500.0, "status": 200, "error": "", "ip": "9.9.9.9"}

        with mock.patch.object(ga, "download_candidates", side_effect=fake_candidates), \
                mock.patch.object(du, "_probe", side_effect=fake_probe), \
                mock.patch.object(du, "_load_ui_config", return_value={}), \
                mock.patch.object(du, "university_candidates", return_value=[]), \
                mock.patch.object(du, "preferred_ips", return_value=["9.9.9.9"]):
            ranked = du.rank_channels(self.URL, 8787, emit=lambda _m: None, routes=[])
        self.assertIn("9.9.9.9", got)
        self.assertIn("9.9.9.9", [row["ip"] for row in ranked])
        self.assertIn("9.9.9.9", [ip for row in ranked for ip in row.get("ips", [])])

    def test_download_candidate_passes_ip_to_stream(self):
        calls = []
        with mock.patch.object(transfer, "_probe_range", return_value=(False, 0, "")), \
                mock.patch.object(transfer, "_download_stream",
                                  side_effect=lambda *a, **kw: calls.append(kw)):
            transfer.download_candidate({"url": "https://x.example/f", "proxy": None, "ip": "1.2.3.4"},
                                        os.path.join(tempfile.gettempdir(), "ga_v29_noop.bin"),
                                        lambda _m: None, threading.Event())
        self.assertEqual(calls[0].get("ip"), "1.2.3.4")

    def test_download_candidate_passes_ip_to_parts(self):
        calls = []
        with mock.patch.object(transfer, "_probe_range", return_value=(True, 2 * 1024 * 1024, "")), \
                mock.patch.object(transfer, "_download_parts",
                                  side_effect=lambda *a, **kw: calls.append(kw)):
            transfer.download_candidate({"url": "https://x.example/f", "proxy": None, "ip": "1.2.3.4"},
                                        os.path.join(tempfile.gettempdir(), "ga_v29_noop2.bin"),
                                        lambda _m: None, threading.Event())
        self.assertEqual(calls[0].get("ip"), "1.2.3.4")


class SegmentSizing(unittest.TestCase):
    def test_two_three_four_parts(self):
        self.assertEqual(transfer._parts_for_size(1 * 1024 * 1024), 2)
        self.assertEqual(transfer._parts_for_size(20 * 1024 * 1024), 3)
        self.assertEqual(transfer._parts_for_size(100 * 1024 * 1024), 4)


if __name__ == "__main__":
    unittest.main()