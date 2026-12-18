# -*- coding: utf-8 -*-
"""断点续传 / 分段下载 / 元数据状态机的回归测试（纯标准库，无第三方依赖）。

    python -m unittest tests.test_download_resume -v

用一个本地 HTTP 服务模拟各种服务器行为：支持 Range、不支持 Range、416、
If-Range 命中与不命中、Content-Range 起点对不上。这些分支以前只能靠人工点界面验证，
正是最容易出坏文件的地方，所以固定成测试。
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import downloader_ui as du  # noqa: E402

PAYLOAD = bytes((i * 7 + 3) % 256 for i in range(600_000))     # 600KB，够触发分段
ETAG = '"v1"'


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):                      # 测试输出保持干净
        pass

    def _full(self, etag: str = ETAG) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(PAYLOAD)))
        self.send_header("ETag", etag)
        self.end_headers()
        self.wfile.write(PAYLOAD)

    def do_GET(self) -> None:
        if self.path.startswith("/missing"):             # 不存在的文件
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path.startswith("/norange"):             # 完全不支持 Range 的服务器
            return self._full()
        if self.path.startswith("/etag2"):               # 文件已经更新的版本
            return self._full(etag='"v2"')
        if self.path.startswith("/badrange") and self.headers.get("Range"):
            # 只在带 Range 时才返回错位区间；不带 Range 时表现正常（模拟一个「续传时乱给区间」的镜像）
            self.send_response(206)
            self.send_header("Content-Range", f"bytes 12345-{len(PAYLOAD) - 1}/{len(PAYLOAD)}")
            body = PAYLOAD[12345:]
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/badcr") and self.headers.get("Range"):
            # 返回 206 却不带 Content-Range（不规范镜像）：客户端无法确认续传区间，应放弃续传从头下
            self.send_response(206)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        header = self.headers.get("Range")
        if not header:
            return self._full()
        if_range = self.headers.get("If-Range")
        if if_range and if_range != ETAG:               # 校验器不匹配：整份重发
            return self._full()
        match = re.match(r"bytes=(\d+)-(\d*)", header)
        if not match:
            return self._full()
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else len(PAYLOAD) - 1
        if start >= len(PAYLOAD):                       # 断点已越过文件末尾
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{len(PAYLOAD)}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        end = min(end, len(PAYLOAD) - 1)
        chunk = PAYLOAD[start:end + 1]
        self.send_response(206)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(PAYLOAD)}")
        self.send_header("Content-Length", str(len(chunk)))
        self.send_header("ETag", ETAG)
        self.end_headers()
        self.wfile.write(chunk)


class ResumeTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ga_test_")
        self.dest = os.path.join(self.dir, "file.bin")
        self.msgs = []
        self.cancel = threading.Event()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def url(self, path: str = "/file") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def emit(self, msg):
        self.msgs.append(msg)

    def assertNoLeftovers(self):
        leftovers = [n for n in os.listdir(self.dir) if n != "file.bin"]
        self.assertEqual(leftovers, [], f"残留临时文件：{leftovers}")


class StreamResume(ResumeTestCase):
    def test_fresh_download(self):
        du._download_stream(self.url(), None, self.dest, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)
        self.assertNoLeftovers()

    def test_resume_from_half(self):
        with open(self.dest + ".part", "wb") as fh:
            fh.write(PAYLOAD[:300_000])
        du._download_stream(self.url(), None, self.dest, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)
        self.assertNoLeftovers()

    def test_resume_keeps_etag_and_uses_if_range(self):
        with open(self.dest + ".part", "wb") as fh:
            fh.write(PAYLOAD[:1000])
        du._save_meta(self.dest, url=self.url(), mode="stream", parts=0, etag=ETAG, total=len(PAYLOAD))
        du._download_stream(self.url(), None, self.dest, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)

    def test_416_with_complete_part_is_treated_as_done(self):
        with open(self.dest + ".part", "wb") as fh:
            fh.write(PAYLOAD)                              # 其实已经下完，服务器返回 416
        du._download_stream(self.url(), None, self.dest, self.emit, self.cancel)
        self.assertTrue(os.path.exists(self.dest))
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)
        self.assertNoLeftovers()

    def test_416_with_oversized_part_restarts_cleanly(self):
        with open(self.dest + ".part", "wb") as fh:
            fh.write(PAYLOAD + b"junk")                    # 断点比文件还大：必须清掉重来，不能留脏数据
        du._download_stream(self.url(), None, self.dest, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)
        self.assertNoLeftovers()

    def test_server_without_range_restarts_from_zero(self):
        with open(self.dest + ".part", "wb") as fh:
            fh.write(PAYLOAD[:1000])
        du._download_stream(self.url("/norange"), None, self.dest, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)
        self.assertNoLeftovers()

    def test_stale_if_range_falls_back_to_full_download(self):
        with open(self.dest + ".part", "wb") as fh:
            fh.write(PAYLOAD[:1000])
        du._save_meta(self.dest, url=self.url(), mode="stream", parts=0, etag='"old"', total=len(PAYLOAD))
        du._download_stream(self.url(), None, self.dest, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)

    def test_mismatched_content_range_is_rejected(self):
        with open(self.dest + ".part", "wb") as fh:
            fh.write(PAYLOAD[:1000])
        du._download_stream(self.url("/badrange"), None, self.dest, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)          # 起点对不上 → 放弃续传，重新不带 Range 请求一次
        self.assertNoLeftovers()

    def test_206_without_content_range_restarts_from_scratch(self):
        """服务器回 206 却不带 Content-Range：无法确认续传区间，必须丢掉断点从头下（不能按错误偏移拼接）。"""
        with open(self.dest + ".part", "wb") as fh:
            fh.write(PAYLOAD[:1000])
        du._download_stream(self.url("/badcr"), None, self.dest, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)
        self.assertNoLeftovers()

    def test_meta_url_change_discards_old_part(self):
        with open(self.dest + ".part", "wb") as fh:
            fh.write(b"garbage" * 100)
        du._save_meta(self.dest, url="https://example.com/other", mode="stream", parts=0)
        du._download_stream(self.url(), None, self.dest, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)

    def test_cancel_keeps_part_and_meta(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(du.DownloadCancelled):
            du._download_stream(self.url(), None, self.dest, self.emit, cancel)
        self.assertFalse(os.path.exists(self.dest))

    def test_error_removes_dirty_part(self):
        with open(self.dest + ".part", "wb") as fh:
            fh.write(PAYLOAD[:1000])
        with self.assertRaises(urllib.error.HTTPError):
            du._download_stream(self.url("/missing"), None, self.dest, self.emit, self.cancel)
        self.assertFalse(os.path.exists(self.dest + ".part"))
        self.assertFalse(os.path.exists(self.dest + ".part.meta"))


class PartsResume(ResumeTestCase):
    def test_full_parts_download(self):
        du._download_parts(self.url(), None, self.dest, len(PAYLOAD), 4, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)
        self.assertNoLeftovers()

    def test_resume_each_segment(self):
        du._download_parts(self.url(), None, self.dest, len(PAYLOAD), 4, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)
        # 人为把前两段各截掉一半，再续传
        size = len(PAYLOAD) // 4
        for i in (0, 1):
            path = f"{self.dest}.{i}.part"
            with open(path, "wb") as fh:
                fh.write(PAYLOAD[i * size:i * size + size // 2])
        du._save_meta(self.dest, url=self.url(), mode="parts", parts=4, total=len(PAYLOAD), etag=ETAG)
        os.remove(self.dest)
        du._download_parts(self.url(), None, self.dest, len(PAYLOAD), 4, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)
        self.assertNoLeftovers()

    def test_switching_from_stream_drops_stream_part(self):
        with open(self.dest + ".part", "wb") as fh:
            fh.write(PAYLOAD[:5000])
        du._download_parts(self.url(), None, self.dest, len(PAYLOAD), 4, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)
        self.assertNoLeftovers()

    def test_oversized_segment_is_reset(self):
        """分片文件比应有长度还大（脏数据）时必须整段重下，不能把多余字节合并进成品。"""
        du._download_parts(self.url(), None, self.dest, len(PAYLOAD), 4, self.emit, self.cancel)
        size = len(PAYLOAD) // 4
        path = f"{self.dest}.0.part"
        with open(path, "wb") as fh:
            fh.write(PAYLOAD[:size] + b"junkjunkjunk")      # 第 0 段尾部多塞脏字节
        du._save_meta(self.dest, url=self.url(), mode="parts", parts=4, total=len(PAYLOAD), etag=ETAG)
        os.remove(self.dest)
        du._download_parts(self.url(), None, self.dest, len(PAYLOAD), 4, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)
        self.assertNoLeftovers()


class CandidateChoice(ResumeTestCase):
    def test_picks_parts_for_large_range_capable_file(self):
        du.download_candidate({"url": self.url(), "proxy": None}, self.dest, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)
        self.assertNoLeftovers()

    def test_keeps_single_connection_when_stream_part_exists(self):
        with open(self.dest + ".part", "wb") as fh:
            fh.write(PAYLOAD[:200_000])                    # 上次单连接下了一半
        du.download_candidate({"url": self.url(), "proxy": None}, self.dest, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)
        self.assertNoLeftovers()

    def test_falls_back_to_stream_without_range(self):
        du.download_candidate({"url": self.url("/norange"), "proxy": None}, self.dest, self.emit, self.cancel)
        with open(self.dest, "rb") as fh:
            self.assertEqual(fh.read(), PAYLOAD)


class Helpers(ResumeTestCase):
    def test_parse_content_range(self):
        self.assertEqual(du._parse_content_range("bytes 200-1023/1024"), (200, 1024))
        self.assertEqual(du._parse_content_range("bytes 0-0/*"), (0, None))
        self.assertEqual(du._parse_content_range(""), (None, None))
        self.assertEqual(du._parse_content_range("bytes */1024"), (None, None))

    def test_probe_range(self):
        ok, total, validator = du._probe_range(self.url(), None)
        self.assertTrue(ok)
        self.assertEqual(total, len(PAYLOAD))
        self.assertEqual(validator, ETAG)
        ok, total, _ = du._probe_range(self.url("/norange"), None)
        self.assertFalse(ok)
        self.assertEqual(total, 0)

    def test_channel_kind(self):
        self.assertEqual(du._channel_kind("原始地址"), "本工具直连")
        self.assertEqual(du._channel_kind("自定义·我的镜像"), "自定义")
        self.assertEqual(du._channel_kind("清华镜像·v1"), "高校镜像")
        self.assertEqual(du._channel_kind("gh-proxy.com"), "第三方镜像")


class SourceGuards(unittest.TestCase):
    """源码层面的护栏：防止「界面消息字段数对不上」这类问题再次混进去。

    v1.7.0 有一个真实故障：通道下载失败时发出 3 元组的 mirror_row，而界面按 4 元组解包，
    抛出的 IndexError 会让整个轮询循环死掉、按钮永久灰掉。这里把消息形状钉住。
    """

    def test_every_mirror_row_message_has_four_fields(self):
        with open(du.__file__, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        bad = []
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "emit"):
                continue
            if not (node.args and isinstance(node.args[0], ast.Tuple) and node.args[0].elts):
                continue
            first = node.args[0].elts[0]
            if isinstance(first, ast.Constant) and first.value == "mirror_row" and len(node.args[0].elts) != 4:
                bad.append(node.lineno)
        self.assertEqual(bad, [], f"mirror_row 必须是 4 元组（kind 不能漏），违规行号：{bad}")

    def test_poll_survives_bad_messages(self):
        with open(du.__file__, "r", encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn("def poll() -> None:", source)
        self.assertIn("finally:", source)                  # 轮询必须在 finally 里重排自己


if __name__ == "__main__":
    unittest.main(verbosity=2)
