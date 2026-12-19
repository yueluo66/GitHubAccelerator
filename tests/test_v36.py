# -*- coding: utf-8 -*-
"""v3.6.0 回归测试：自动更新（版本比较、资产选择、SHA256 校验、下载、引导脚本）。

    python -m unittest tests.test_v36 -v
"""
from __future__ import annotations

import hashlib
import http.server
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

import updater


class FakeHandler(http.server.BaseHTTPRequestHandler):
    payload = b""
    digest = ""
    release = {}

    def log_message(self, *args):  # 静音
        pass

    def do_GET(self):  # noqa: N802
        if self.path == "/releases/latest":
            body = json.dumps(self.release).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/download":
            body = self.payload
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/truncated":
            body = self.payload
            self.send_response(200)
            self.send_header("Content-Length", str(len(body) + 50))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/releases.atom":
            body = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<feed xmlns="http://www.w3.org/2005/Atom">'
                '<entry><title>v9.9.9</title>'
                '<link href="https://github.com/owner/repo/releases/tag/v9.9.9"/>'
                '<updated>2026-12-19T00:00:00Z</updated>'
                '<content type="html">&lt;p&gt;notes&lt;/p&gt;</content></entry>'
                '</feed>'
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/atom+xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


class UpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.payload = b"x" * 100_000
        self.digest = hashlib.sha256(self.payload).hexdigest()
        FakeHandler.payload = self.payload
        FakeHandler.digest = self.digest
        FakeHandler.release = {
            "tag_name": "v9.9.9",
            "name": "v9.9.9",
            "body": "notes",
            "html_url": "https://example.invalid/release",
            "assets": [
                {"name": "GitHubAccelerator.exe", "browser_download_url": "http://127.0.0.1/x/a.exe",
                 "size": 10, "digest": "sha256:" + self.digest},
                {"name": "GitHubAccelerator-Setup-3.6.0.exe",
                 "browser_download_url": f"http://127.0.0.1:{self.port}/download",
                 "size": len(self.payload), "digest": "sha256:" + self.digest},
                {"name": "SHA256SUMS.txt", "browser_download_url": "http://127.0.0.1/sums",
                 "size": 0, "digest": ""},
            ],
        }

    # ---- 版本比较

    def test_version_compare(self):
        self.assertTrue(updater.is_newer("v3.6.0", "3.5.1"))
        self.assertFalse(updater.is_newer("3.5.1", "3.5.1"))
        self.assertFalse(updater.is_newer("3.5.0", "3.5.1"))
        self.assertTrue(updater.is_newer("3.5.10", "3.5.9"))
        self.assertEqual(updater.parse_version("v3.5.1-rc1"), (3, 5, 1))
        self.assertEqual(updater.normalize_tag("V3.5.1"), "3.5.1")

    # ---- 资产选择

    def test_pick_asset_prefers_setup_then_portable(self):
        rel = self.release()
        self.assertEqual(updater.pick_asset(rel)["name"], "GitHubAccelerator-Setup-3.6.0.exe")
        only_portable = {"assets": [rel["assets"][0]]}
        self.assertEqual(updater.pick_asset(only_portable)["name"], "GitHubAccelerator.exe")
        self.assertEqual(updater.pick_asset(only_portable, prefer="portable")["name"],
                         "GitHubAccelerator.exe")
        self.assertIsNone(updater.pick_asset({"assets": []}))

    def release(self):
        return {
            "assets": [
                {"name": "GitHubAccelerator.exe", "url": "u1", "size": 10, "digest": ""},
                {"name": "GitHubAccelerator-Setup-3.6.0.exe", "url": "u2", "size": 20, "digest": ""},
            ]
        }

    # ---- 校验

    def test_parse_sha256sums_and_verify(self):
        text = f"{self.digest}  GitHubAccelerator-Setup-3.6.0.exe\n{'0' * 64} *other.exe\n# comment\n"
        sums = updater.parse_sha256sums(text)
        self.assertEqual(sums["GitHubAccelerator-Setup-3.6.0.exe"], self.digest)
        self.assertEqual(sums["other.exe"], "0" * 64)
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "f.bin")
            with open(path, "wb") as fh:
                fh.write(self.payload)
            self.assertTrue(updater.verify_sha256(path, self.digest))
            self.assertTrue(updater.verify_sha256(path, "sha256:" + self.digest))
            self.assertFalse(updater.verify_sha256(path, "0" * 64))

    # ---- 检查与下载（本地 HTTP，无网络依赖）

    def test_check_latest_and_download(self):
        rel = updater.check_latest("owner/repo", proxy=None,
                                   api_url=f"http://127.0.0.1:{self.port}/releases/latest")
        self.assertEqual(rel["version"], "9.9.9")
        self.assertTrue(updater.is_newer(rel["version"]))
        asset = updater.pick_asset(rel)
        with tempfile.TemporaryDirectory() as td:
            seen = []
            path = updater.download_asset(asset, dest_dir=td, proxy=None,
                                          progress=lambda d, t: seen.append((d, t)))
            self.assertTrue(os.path.isfile(path))
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), self.payload)
            self.assertEqual(seen[-1], (len(self.payload), len(self.payload)))
            self.assertFalse(os.path.exists(path + ".part"))

    def test_download_rejects_truncated_and_bad_digest(self):
        asset = {"name": "a.exe", "url": f"http://127.0.0.1:{self.port}/truncated",
                 "size": len(self.payload), "digest": ""}
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(updater.UpdateError):
                updater.download_asset(asset, dest_dir=td, proxy=None)
            bad = {"name": "b.exe", "url": f"http://127.0.0.1:{self.port}/download",
                   "size": len(self.payload), "digest": "sha256:" + "0" * 64}
            with self.assertRaises(updater.UpdateError):
                updater.download_asset(bad, dest_dir=td, proxy=None)
            self.assertEqual(os.listdir(td), [])

    def test_atom_fallback(self):
        rel = updater._check_latest_atom(
            "owner/repo", None, 5.0,
            atom_url=f"http://127.0.0.1:{self.port}/releases.atom")
        self.assertEqual(rel["version"], "9.9.9")
        self.assertEqual(rel["html_url"], "https://github.com/owner/repo/releases/tag/v9.9.9")
        names = [a["name"] for a in rel["assets"]]
        self.assertIn("GitHubAccelerator-Setup-9.9.9.exe", names)
        self.assertEqual(rel["assets"][0]["url"],
                         "https://github.com/owner/repo/releases/download/v9.9.9/"
                         "GitHubAccelerator-Setup-9.9.9.exe")

    # ---- 自动检查节流

    def test_should_auto_check(self):
        self.assertFalse(updater.should_auto_check({"auto_check_update": False, "update_repo": "a/b"}))
        with mock.patch.object(updater, "UPDATE_REPO", ""):
            self.assertFalse(updater.should_auto_check({"auto_check_update": True}))
        self.assertTrue(updater.should_auto_check(
            {"auto_check_update": True, "update_repo": "a/b", "last_update_check": 0}, now=10_000_000))
        self.assertFalse(updater.should_auto_check(
            {"auto_check_update": True, "update_repo": "a/b", "last_update_check": 9_999_000},
            now=10_000_000, interval=3600))

    # ---- 安装引导脚本

    def test_apply_script_contents(self):
        script = updater.build_apply_script("installer", 4321, r"C:\Apps\GitHubAccelerator.exe",
                                            installer=r"C:\Temp\Setup.exe",
                                            install_dir=r"C:\Apps")
        self.assertIn("Get-Process -Id $pid_to_wait", script)
        self.assertIn("$pid_to_wait = 4321", script)
        self.assertIn("Start-Process -FilePath 'C:\\Temp\\Setup.exe'", script)
        self.assertIn("'--silent', '--dir', 'C:\\Apps', '--run'", script)
        portable = updater.build_apply_script("portable", 7, r"C:\x\GitHubAccelerator.exe",
                                              installer=r"C:\Temp\new.exe")
        self.assertIn("Copy-Item -LiteralPath 'C:\\Temp\\new.exe'", portable)
        self.assertIn("Start-Process -FilePath 'C:\\x\\GitHubAccelerator.exe'", portable)
        self.assertIn("''", updater.ps_quote("it's"))

    def test_is_installed(self):
        local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        installed = os.path.join(local, "Programs", "GitHubAccelerator", "GitHubAccelerator.exe")
        self.assertTrue(updater.is_installed(installed))
        self.assertFalse(updater.is_installed(r"D:\dist\GitHubAccelerator.exe"))


if __name__ == "__main__":
    unittest.main()
