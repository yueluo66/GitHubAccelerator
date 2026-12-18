# -*- coding: utf-8 -*-
"""v3.5.0 回归测试：999MB 大文件截断保护。

    python -m unittest tests.test_v35 -v
"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from unittest import mock

import downloader_ui as du
import transfer

MB = 1024 * 1024


class LargeFileSafeguards(unittest.TestCase):
    def test_large_threshold_and_stall_budget(self):
        self.assertEqual(transfer.LARGE_FILE_BYTES, 512 * MB)
        self.assertGreaterEqual(transfer.MAX_STALL_RECONNECTS, 12)
        self.assertGreaterEqual(transfer.MAX_SHARD_RECONNECTS, 12)

    def test_prefer_ranged_moves_segmented_candidate_first(self):
        rows = [{"name": "notange", "url": "https://a/f", "proxy": None, "ip": ""},
                {"name": "range", "url": "https://b/f", "proxy": None, "ip": ""}]

        def fake_probe(url, proxy=None, ip=None, timeout=20.0):
            return (url == "https://b/f", 999 * MB, "")

        msgs = []
        with mock.patch.object(du, "_probe_range", side_effect=fake_probe):
            ranked = du._prefer_ranged_for_large(rows, 999 * MB, msgs.append)
        self.assertEqual(ranked[0]["name"], "range")
        self.assertTrue(any("支持分段" in str(m) for m in msgs))

    def test_large_no_range_warns_instead_of_silent_break(self):
        rows = [{"name": "a", "url": "https://a/f", "proxy": None, "ip": ""}]
        msgs = []
        with mock.patch.object(du, "_probe_range", return_value=(False, 0, "")):
            ranked = du._prefer_ranged_for_large(rows, 999 * MB, msgs.append)
        self.assertEqual(ranked, rows)
        self.assertTrue(any("1GB" in str(m) for m in msgs))

    def test_download_candidate_uses_peer_when_primary_has_no_range(self):
        calls = []

        def fake_probe(url, proxy=None, ip=None, timeout=20.0):
            if url == "https://peer/f":
                return True, 999 * MB, ""
            return False, 0, ""

        def fake_parts(*_a, **kw):
            calls.append(kw)

        with mock.patch.object(transfer, "_probe_range", side_effect=fake_probe), \
                mock.patch.object(transfer, "_download_parts", side_effect=fake_parts):
            transfer.download_candidate(
                {"url": "https://primary/f", "proxy": None, "ip": "", "size": 999 * MB,
                 "peers": [{"url": "https://peer/f", "proxy": None, "ip": ""}]},
                os.path.join(tempfile.gettempdir(), "ga_v35_noop.bin"),
                lambda _m: None, threading.Event())
        self.assertTrue(calls)
        self.assertEqual(calls[0]["sources"][0]["url"], "https://peer/f")


if __name__ == "__main__":
    unittest.main()