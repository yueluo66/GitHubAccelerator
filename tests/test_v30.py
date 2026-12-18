# -*- coding: utf-8 -*-
"""v3.0.0 回归测试：融合 ComfyUI 分卷摘要约定与 release-downloader 线路冷却。

- SHA256SUMS.parts.txt：逐卷定位坏卷，只重下坏卷；
- 线路冷却：连挂 2 次起 5–30 分钟指数退避，到期自动回测。

全部打桩、不联网：python -m unittest tests.test_v30 -v
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

import github_accelerator as ga
import mirrors
import verify


class PartsChecksums(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_v30_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        verify._sums_cache.clear()

    def test_part_mismatches_only_returns_bad_volume(self):
        good = os.path.join(self.tmp, "pkg.7z.part001")
        bad = os.path.join(self.tmp, "pkg.7z.part002")
        with open(good, "wb") as fh:
            fh.write(b"good")
        with open(bad, "wb") as fh:
            fh.write(b"bad")
        sums = {
            "pkg.7z.part001": hashlib.sha256(b"good").hexdigest(),
            "pkg.7z.part002": hashlib.sha256(b"different").hexdigest(),
        }
        bad_names = verify.part_mismatches([(good, "pkg.7z.part001"), (bad, "pkg.7z.part002")], sums)
        self.assertEqual(bad_names, ["pkg.7z.part002"])

    def test_part_mismatches_skips_unlisted_volume(self):
        path = os.path.join(self.tmp, "x.bin")
        with open(path, "wb") as fh:
            fh.write(b"x")
        self.assertEqual(verify.part_mismatches([(path, "x.bin")], {}), [])

    def test_fetch_parts_reads_parts_file(self):
        class Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _size=0):
                return b"7BC7C21174488355EB549471E7DF028114482A2F80296A1DEF2A1AEFA74E3FB5 *pkg.7z.part001\n"

        with mock.patch.object(verify, "_open", return_value=Resp()):
            sums = verify.fetch_parts_sha256sums("o/r", "v1", 8787)
        self.assertIn("pkg.7z.part001", sums)
        self.assertEqual(sums["pkg.7z.part001"][:8], "7bc7c211")

    def test_parts_and_final_sums_use_separate_cache_keys(self):
        calls = []

        class Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _size=0):
                return b"7BC7C21174488355EB549471E7DF028114482A2F80296A1DEF2A1AEFA74E3FB5 *pkg.7z.part001\n"

        def fake_open(url, *_a, **_kw):
            calls.append(url.rsplit("/", 1)[-1])
            return Resp()

        with mock.patch.object(verify, "_open", side_effect=fake_open):
            verify.fetch_sha256sums("o/r", "v1", 8787)
            verify.fetch_parts_sha256sums("o/r", "v1", 8787)
        self.assertIn("SHA256SUMS.parts.txt", calls)


class RouteCooling(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_v30_stats_")
        self._dir = ga.DATA_DIR
        ga.DATA_DIR = self.tmp
        self.addCleanup(lambda: setattr(ga, "DATA_DIR", self._dir))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_two_failures_enter_cooling(self):
        mirrors.note_route("https://x/", False)
        first = mirrors.route_health("https://x/")
        self.assertFalse(first["cooling"])
        mirrors.note_route("https://x/", False)
        second = mirrors.route_health("https://x/")
        self.assertTrue(second["cooling"])
        self.assertGreaterEqual(second["cooldown"], 300)

    def test_cooling_expires(self):
        mirrors.note_route("https://x/", False)
        mirrors.note_route("https://x/", False)
        path = os.path.join(self.tmp, "routes.stats.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        data["https://x/"]["last"] = time.time() - 31 * 60
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        self.assertFalse(mirrors.route_health("https://x/")["cooling"])

    def test_success_clears_cooling(self):
        mirrors.note_route("https://x/", False)
        mirrors.note_route("https://x/", False)
        mirrors.note_route("https://x/", True, 100.0)
        self.assertFalse(mirrors.route_health("https://x/")["cooling"])


if __name__ == "__main__":
    unittest.main()