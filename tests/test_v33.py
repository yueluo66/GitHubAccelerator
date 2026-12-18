# -*- coding: utf-8 -*-
"""v3.3.0 P1 回归测试：下载历史、限速接口、链路诊断。

全部打桩、不联网：python -m unittest tests.test_v33 -v
"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

import diagnose
import downloader_ui as du
import github_accelerator as ga
import transfer


class DownloadHistory(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_v33_")
        self._appdata = os.environ.get("APPDATA")
        os.environ["APPDATA"] = self.tmp
        self.addCleanup(self._restore)

    def _restore(self):
        if self._appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self._appdata

    def test_append_and_load(self):
        du._append_history(["D:/a.zip"], ["abcdef"], "D:/downloads")
        rows = du._load_history()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["files"][0]["name"], "a.zip")
        self.assertEqual(rows[0]["files"][0]["sha256"], "abcdef")

    def test_history_keeps_latest_50(self):
        for i in range(55):
            du._append_history([f"D:/{i}.zip"], [str(i)], "D:/downloads")
        self.assertEqual(len(du._load_history()), 50)


class SpeedLimit(unittest.TestCase):
    def tearDown(self):
        transfer.set_speed_limit(0)

    def test_zero_does_not_throttle(self):
        transfer.set_speed_limit(0)
        transfer._throttle(1024 * 1024)          # 不应明显阻塞

    def test_negative_clamped(self):
        transfer.set_speed_limit(-100)
        self.assertEqual(transfer._speed_limit_kbps, 0.0)


class Diagnose(unittest.TestCase):
    def test_collect_combines_local_and_mirrors(self):
        with mock.patch.object(diagnose, "local_bandwidth", return_value={"ok": True, "MBps": 10.0}), \
                mock.patch.object(ga, "download_candidates", return_value=[("m", "https://m/f")]), \
                mock.patch.object(diagnose.mirrors, "_probe",
                                  return_value={"ok": True, "speed": 123.0, "status": 200,
                                                "error": ""}):
            data = diagnose.collect("https://github.com/o/r/f")
        self.assertEqual(data["local"]["MBps"], 10.0)
        self.assertEqual(data["mirrors"][0]["speed_kbps"], 123.0)

    def test_render_marks_failed_channel(self):
        text = diagnose.render({"url": "u", "local": {"ok": False, "error": "x"},
                                "mirrors": [{"name": "m", "ok": False, "error": "timeout",
                                            "speed_kbps": 0, "status": None}]})
        self.assertIn("[失败]", text)
        self.assertIn("timeout", text)


if __name__ == "__main__":
    unittest.main()