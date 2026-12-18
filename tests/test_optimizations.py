# -*- coding: utf-8 -*-
"""优化项回归测试（纯标准库，无第三方依赖）。

覆盖：
  * 代理转发明文请求时剥离逐跳头（含会泄露代理凭据的 Proxy-Authorization），但保留 Transfer-Encoding；
  * 直连 DNS 解析结果缓存（命中缓存不再重复解析，解析失败不缓存）；
  * 日志轮转恰好保留 LOG_BACKUPS 份历史。

分段续传「脏分片重置」在 tests/test_download_resume.py 里用本地 HTTP 服务验证。

运行：python tests/test_optimizations.py
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import github_accelerator as ga  # noqa: E402
import downloader_ui as du  # noqa: E402


class CleanRequestHead(unittest.TestCase):
    def test_strips_hop_by_hop_keeps_end_to_end(self):
        head = (
            b"GET /repo HTTP/1.1\r\n"
            b"Host: example.com\r\n"
            b"Proxy-Authorization: Basic c2VjcmV0\r\n"
            b"Proxy-Connection: keep-alive\r\n"
            b"Connection: keep-alive\r\n"
            b"Keep-Alive: timeout=5\r\n"
            b"TE: trailers\r\n"
            b"Upgrade: websocket\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"User-Agent: UA\r\n"
        )
        out = ga._clean_request_head("GET", "/repo", head)
        text = out.decode("latin-1")
        self.assertTrue(text.startswith("GET /repo HTTP/1.1\r\n"))
        # 逐跳头全部剥离（Connection 原值被删除后统一改写为 close）
        for gone in ("Proxy-Authorization", "Proxy-Connection", "Keep-Alive",
                     "TE:", "Upgrade:", "Connection: keep-alive"):
            self.assertNotIn(gone, text)
        # 端到端头保留
        self.assertIn("Host: example.com", text)
        self.assertIn("User-Agent: UA", text)
        # Transfer-Encoding 不能删：body 按原始字节转发，删掉会让 chunked 无法解析
        self.assertIn("Transfer-Encoding: chunked", text)
        # 统一改写为单次连接
        self.assertIn("Connection: close", text)
        self.assertTrue(out.endswith(b"\r\n\r\n"))

    def test_rewrites_request_line_to_origin_form(self):
        # 绝对形式（http://host/path）由 _handle_plain 解析出 path 后传入，这里验证请求行被重建为 origin-form
        head = b"GET http://example.com/a?b=1 HTTP/1.1\r\nHost: example.com\r\n"
        out = ga._clean_request_head("GET", "/a?b=1", head)
        self.assertTrue(out.startswith(b"GET /a?b=1 HTTP/1.1\r\n"))


class DnsCache(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self._orig_ga = ga.socket.getaddrinfo
        self._orig_doh = ga.doh_query
        self._orig_doh6 = ga.doh_query6
        ga.doh_query6 = lambda host: []                # IPv6 候选默认不联网
        ga._dns_cache.clear()

        def fake(host, port, *a, **k):
            self.calls.append((host, port))
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        ga.socket.getaddrinfo = fake
        self.addCleanup(lambda: setattr(ga.socket, "getaddrinfo", self._orig_ga))
        self.addCleanup(lambda: setattr(ga, "doh_query", self._orig_doh))
        self.addCleanup(lambda: setattr(ga, "doh_query6", self._orig_doh6))
        self.addCleanup(ga._dns_cache.clear)

    def test_second_lookup_hits_cache(self):
        first = ga._resolve("example.com", 443)
        second = ga._resolve("example.com", 443)
        self.assertEqual(len(self.calls), 1)          # 第二次命中缓存，没有再解析
        self.assertEqual(first, second)

    def test_different_port_is_cached_separately(self):
        ga._resolve("example.com", 443)
        ga._resolve("example.com", 8443)
        self.assertEqual(len(self.calls), 2)

    def test_failure_is_not_cached(self):
        def boom(host, port, *a, **k):
            self.calls.append((host, port))
            raise OSError("no dns")

        ga.socket.getaddrinfo = boom
        ga.doh_query = lambda host: []                 # 避免真的联网
        ga._resolve("nope.example", 443)
        ga._resolve("nope.example", 443)
        self.assertEqual(len(self.calls), 2)          # 失败不缓存，两次都重新解析


class LogRotationKeepsBackupCount(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._dir, self._file = ga.DATA_DIR, ga.LOG_FILE
        self._max = ga.LOG_MAX_BYTES
        ga.DATA_DIR = self.tmp.name
        ga.LOG_FILE = os.path.join(self.tmp.name, "app.log")
        self.addCleanup(lambda: setattr(ga, "DATA_DIR", self._dir))
        self.addCleanup(lambda: setattr(ga, "LOG_FILE", self._file))
        self.addCleanup(lambda: setattr(ga, "LOG_MAX_BYTES", self._max))
        self.addCleanup(self.tmp.cleanup)

    def test_keeps_exactly_backup_count(self):
        ga.LOG_MAX_BYTES = 5
        for i in range(ga.LOG_BACKUPS + 5):
            ga.file_log(f"line-{i}-padding-padding", "info")
        n = ga.LOG_BACKUPS
        self.assertTrue(os.path.exists(f"{ga.LOG_FILE}.1"))
        self.assertTrue(os.path.exists(f"{ga.LOG_FILE}.{n}"))
        self.assertFalse(os.path.exists(f"{ga.LOG_FILE}.{n + 1}"),
                         "不应保留超过 LOG_BACKUPS 份历史日志")


class DownloadLinkResolution(unittest.TestCase):
    """下载链接解析边界：新 Release 附件域名要能生成候选；www.github.com 的 /blob/ 不能无限递归。"""

    def test_release_assets_link_has_candidates(self):
        url = "https://release-assets.githubusercontent.com/github-production-release-asset-2e65be/1/2/file.zip"
        names = [n for n, _ in ga.download_candidates(url)]
        self.assertIn("原始地址", names)           # 至少本工具直连通道可用，不再返回空
        self.assertGreater(len(names), 1)           # 镜像通道也一并生成

    def test_blob_to_raw_handles_www(self):
        self.assertEqual(
            ga._blob_to_raw("https://www.github.com/o/r/blob/main/f.txt"),
            "https://raw.githubusercontent.com/o/r/main/f.txt")

    def test_resolve_input_www_blob_no_recursion(self):
        # 以前 www.github.com 的 /blob/ 被原样返回、再次进入 blob 分支而死循环（RecursionError）
        items = du.resolve_input("https://www.github.com/octocat/Hello-World/blob/master/README", 8787)
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["url"].startswith("https://raw.githubusercontent.com/"))


class VerifyFileSize(unittest.TestCase):
    """下载结果按记录大小校验：不符则删除并报错（防镜像返回错误页 / 半截内容）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "f.bin")
        with open(self.path, "wb") as fh:
            fh.write(b"x" * 100)

    def test_match_ok(self):
        du._verify_file_size(self.path, 100)          # 大小一致：不抛、不删
        self.assertTrue(os.path.exists(self.path))

    def test_mismatch_removes_and_raises(self):
        with self.assertRaises(RuntimeError):
            du._verify_file_size(self.path, 999)      # 不符：报错并删除
        self.assertFalse(os.path.exists(self.path))

    def test_zero_expected_is_noop(self):
        du._verify_file_size(self.path, 0)            # 未知大小（0）不校验
        self.assertTrue(os.path.exists(self.path))


if __name__ == "__main__":
    unittest.main(verbosity=2)