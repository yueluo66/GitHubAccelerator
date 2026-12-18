# -*- coding: utf-8 -*-
"""v3.1.0 回归测试：多镜像分片、IP 池轮换、线路池多订阅源。

全部打桩、不联网：python -m unittest tests.test_v31 -v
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


class PreferredIpPool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_v31_")
        self._dir = ga.DATA_DIR
        ga.DATA_DIR = self.tmp
        self.addCleanup(lambda: setattr(ga, "DATA_DIR", self._dir))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_seed_is_a_list(self):
        self.assertGreaterEqual(len(mirrors.preferred_ips("https://gh-proxy.com/")), 2)

    def test_user_can_override_with_list(self):
        with open(os.path.join(self.tmp, "mirror_ips.json"), "w", encoding="utf-8") as fh:
            json.dump({"gh-proxy.com": ["1.1.1.1", "2.2.2.2"]}, fh)
        self.assertEqual(mirrors.preferred_ips("https://gh-proxy.com/"), ["1.1.1.1", "2.2.2.2"])

    def test_probe_tries_next_ip_after_first_failure(self):
        calls = []

        def fake_one(_url, _proxy=None, timeout=10.0, read_seconds=4.0, ip=None):
            calls.append(ip)
            return {"ok": ip == "2.2.2.2", "speed": 100.0, "status": 200,
                    "error": "", "ip": ip or ""}

        with mock.patch.object(mirrors, "_probe_one", side_effect=fake_one):
            info = mirrors._probe("https://m.example/file", ips=["1.1.1.1", "2.2.2.2"])
        self.assertEqual(calls, ["1.1.1.1", "2.2.2.2"])
        self.assertTrue(info["ok"])
        self.assertEqual(info["ip"], "2.2.2.2")


class MultiplePoolSources(unittest.TestCase):
    def test_falls_back_to_jsdelivr_subscription(self):
        calls = []

        class Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _size=0):
                return b'{"updated":"2026-12-18","routes":[{"name":"m","prefix":"https://m.example/"}]}'

        def fake_open(url, *_a, **_kw):
            calls.append(url)
            if "raw.githubusercontent.com" in url:
                raise OSError("blocked")
            return Resp()

        with mock.patch.object(mirrors, "_open", side_effect=fake_open):
            routes, updated = mirrors._fetch_pool()
        self.assertEqual(routes, [("m", "https://m.example/")])
        self.assertEqual(updated, "2026-12-18")
        self.assertTrue(any("cdn.jsdelivr.net" in url for url in calls))


class MultiMirrorDownload(unittest.TestCase):
    def test_download_candidate_passes_peers_as_sources(self):
        calls = []

        def fake_probe(_url, _proxy, ip=None, timeout=20.0):
            return True, 2 * 1024 * 1024, ""

        def fake_parts(*_a, **kw):
            calls.append(kw)

        with mock.patch.object(transfer, "_probe_range", side_effect=fake_probe), \
                mock.patch.object(transfer, "_download_parts", side_effect=fake_parts):
            transfer.download_candidate(
                {"url": "https://a.example/f", "proxy": None, "ip": "1.1.1.1",
                 "peers": [{"url": "https://b.example/f", "proxy": None, "ip": "2.2.2.2"}]},
                os.path.join(tempfile.gettempdir(), "ga_v31_multi.bin"),
                lambda _m: None, threading.Event())
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0]["sources"]), 2)
        self.assertEqual(calls[0]["sources"][1]["url"], "https://b.example/f")

    def test_try_round_attaches_peers(self):
        seen = []
        ranked = [
            {"name": "a", "url": "https://a/", "proxy": None, "ok": True, "speed": 10.0},
            {"name": "b", "url": "https://b/", "proxy": None, "ok": True, "speed": 9.0},
        ]

        def fake_download(cand, *_a, **_kw):
            seen.append(cand)

        with mock.patch.object(du, "download_candidate", side_effect=fake_download), \
                mock.patch.object(du, "note_route"):
            du._try_round(ranked, os.path.join(tempfile.gettempdir(), "ga_v31_noop.bin"),
                          lambda _m: None, threading.Event(), "")
        self.assertEqual(seen[0]["peers"][0]["url"], "https://b/")


if __name__ == "__main__":
    unittest.main()