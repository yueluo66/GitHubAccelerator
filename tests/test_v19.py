# -*- coding: utf-8 -*-
"""v1.9.0 融合项的回归测试（纯标准库，无第三方依赖、不联网）。

覆盖：
  * 线路池解析与三级兜底（远端 → 缓存 → 内置）、routes.txt 私有线路合并；
  * 线路健康度统计（连续失败沉底）；
  * 状态码分级（504/5xx 换线、5xx 补试一次）与失败说明；
  * 自适应分段数、分卷识别与合并、SHA256SUMS 解析与校验；
  * 多策略 TLS 握手拆分（classic / sni / multi）的切分位置与可拼回原样。

运行：python -m unittest tests.test_v19 -v
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import github_accelerator as ga  # noqa: E402
import downloader_ui as du  # noqa: E402


# ---------------------------------------------------------------- 握手拆分

def build_client_hello(host: str = b"github.com") -> tuple[bytes, bytes]:
    """构造一条带 SNI 的 ClientHello 记录，返回 (完整 TLS 记录, 记录里的 handshake payload)。"""
    sni_body = b"\x00" + len(host).to_bytes(2, "big") + host
    sni_ext = b"\x00\x00" + (len(sni_body) + 2).to_bytes(2, "big") + \
        len(sni_body).to_bytes(2, "big") + sni_body
    exts = sni_ext
    body = (b"\x03\x03" + b"\x11" * 32 + b"\x00" + b"\x00\x02\x13\x01" + b"\x01\x00" +
            len(exts).to_bytes(2, "big") + exts)
    payload = b"\x01" + len(body).to_bytes(3, "big") + body
    return b"\x16\x03\x01" + len(payload).to_bytes(2, "big") + payload, payload


def record_payload(record: bytes) -> bytes:
    return record[5:]


class HandshakeSplit(unittest.TestCase):
    def setUp(self):
        self.record, self.payload = build_client_hello()
        self.sni_start = self.payload.index(b"github.com")
        self.sni_end = self.sni_start + len(b"github.com")

    def test_sni_range_is_located(self):
        self.assertEqual(ga._client_hello_sni_range(self.payload), (self.sni_start, self.sni_end))

    def test_classic_splits_after_first_byte(self):
        parts = ga.split_first_handshake(self.record, "classic")
        self.assertEqual(len(parts), 2)
        self.assertEqual(record_payload(parts[0]), self.payload[:1])
        self.assertEqual(b"".join(record_payload(p) for p in parts), self.payload)

    def test_sni_strategy_splits_at_hostname(self):
        parts = ga.split_first_handshake(self.record, "sni")
        self.assertEqual(len(parts), 2)
        self.assertEqual(len(record_payload(parts[0])), self.sni_start)
        self.assertTrue(record_payload(parts[1]).startswith(b"github.com"))

    def test_multi_strategy_keeps_payload_intact(self):
        parts = ga.split_first_handshake(self.record, "multi")
        self.assertEqual(len(parts), 3)
        self.assertEqual(b"".join(record_payload(p) for p in parts), self.payload)
        # 三条记录都是合法的 TLS 记录头（0x16 + 长度与内容一致）
        for part in parts:
            self.assertEqual(part[0], 0x16)
            self.assertEqual(int.from_bytes(part[3:5], "big"), len(part) - 5)

    def test_unknown_strategy_falls_back_to_classic(self):
        parts = ga.split_first_handshake(self.record, "nonsense")
        self.assertEqual(len(parts), 2)
        self.assertEqual(len(record_payload(parts[0])), 1)

    def test_plain_record_passes_through(self):
        record = b"\x17\x03\x03\x00\x03abc"
        parts = ga.split_first_handshake(record, "sni")
        self.assertEqual(parts, [record])

    def test_splitter_tracks_fragmented_records(self):
        splitter = ga.HandshakeSplitter("sni")
        first = splitter.feed(self.record[:10])
        self.assertEqual(first, [])                      # 记录还没收全：先缓存
        rest = splitter.feed(self.record[10:])
        self.assertEqual(b"".join(record_payload(p) for p in rest), self.payload)


# ---------------------------------------------------------------- 线路池

class RoutePool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_pool_")
        self._dir = ga.DATA_DIR
        ga.DATA_DIR = self.tmp
        self.addCleanup(lambda: setattr(ga, "DATA_DIR", self._dir))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._fetch = du._fetch_pool
        self.addCleanup(lambda: setattr(du, "_fetch_pool", self._fetch))
        self._custom = du.custom_routes
        self.addCleanup(lambda: setattr(du, "custom_routes", self._custom))
        du._pool_state.update(routes=[], source="builtin", fetched=0.0, updated="")

    def test_parse_filters_bad_entries(self):
        rows = du._parse_pool({"routes": [
            {"name": "直连", "prefix": ""},
            {"name": "good", "prefix": "https://good.example"},
            {"name": "", "prefix": "https://noname.example/"},
            {"name": "dup", "prefix": "https://good.example/"},
            "not-a-dict",
        ]})
        self.assertEqual(rows, [("直连", ""), ("good", "https://good.example/")])

    def test_falls_back_to_builtin_when_everything_fails(self):
        du._fetch_pool = lambda: ([], "")
        state = du.refresh_routes(force=True)
        self.assertEqual(state["source"], "builtin")
        self.assertTrue(du.all_routes())
        self.assertEqual(len(du.all_routes()), len(du.BUILTIN_ROUTES))

    def test_remote_pool_is_used_and_cached(self):
        du._fetch_pool = lambda: ([("mine", "https://mine.example/")], "2026-12-17")
        state = du.refresh_routes(force=True)
        self.assertEqual(state["source"], "remote")
        self.assertTrue(os.path.exists(os.path.join(self.tmp, du.POOL_FILE)))
        # 再读一次（不强制刷新）应该命中缓存，且不再调用远端
        du._fetch_pool = lambda: (_ for _ in ()).throw(AssertionError("不应再拉远端"))
        cached = du.refresh_routes(force=False)
        self.assertEqual(cached["source"], "cache")
        self.assertEqual(cached["routes"], [("mine", "https://mine.example/")])

    def test_custom_routes_are_merged_without_duplicates(self):
        du._fetch_pool = lambda: ([("a", "https://a.example/")], "")
        du.custom_routes = lambda: [("私有", "https://a.example/"), ("我的", "https://mine.example/")]
        routes = du.all_routes(force=True)
        self.assertIn(("a", "https://a.example/"), routes)
        self.assertIn(("我的", "https://mine.example/"), routes)
        self.assertEqual(sum(1 for _n, p in routes if p == "https://a.example/"), 1)


class RouteHealth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_stats_")
        self._dir = ga.DATA_DIR
        ga.DATA_DIR = self.tmp
        self.addCleanup(lambda: setattr(ga, "DATA_DIR", self._dir))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_success_rate_and_average_speed(self):
        du.note_route("https://x.example/", True, 100.0)
        du.note_route("https://x.example/", True, 300.0)
        du.note_route("https://x.example/", False)
        health = du.route_health("https://x.example/")
        self.assertAlmostEqual(health["rate"], 2 / 3)
        self.assertAlmostEqual(health["avg"], 200.0)

    def test_two_failures_in_a_row_sink_the_route(self):
        du.note_route("https://dead.example/", True, 500.0)
        du.note_route("https://dead.example/", False)
        du.note_route("https://dead.example/", False)
        self.assertEqual(du.route_health("https://dead.example/")["score"], -1.0)
        du.note_route("https://dead.example/", True, 500.0)      # 成功一次就复位
        self.assertGreaterEqual(du.route_health("https://dead.example/")["streak"], 0)


# ---------------------------------------------------------------- 状态码与失败说明

class StatusCodes(unittest.TestCase):
    def test_route_dead_set(self):
        for code in (403, 404, 429, 500, 502, 503, 504, 520, 524):
            self.assertIn(code, du.ROUTE_DEAD_CODES)
        self.assertNotIn(200, du.ROUTE_DEAD_CODES)
        self.assertNotIn(416, du.ROUTE_DEAD_CODES)

    def test_status_from_http_error(self):
        err = urllib.error.HTTPError("http://x", 504, "Gateway Timeout", None, None)
        self.assertEqual(du._http_status(err), 504)
        self.assertIsNone(du._http_status(RuntimeError("boom")))

    def test_human_hints(self):
        self.assertIn("超时", du.http_hint(504))
        self.assertIn("不存在", du.http_hint(404))
        self.assertEqual(du.http_hint(999), "请求失败")

    def test_summaries(self):
        all_timeout = [("a", "HTTP 504"), ("b", "HTTP 504")]
        self.assertIn("所有线路都超时", du.summarize_failures(all_timeout))
        all_missing = [("a", "HTTP 404"), ("b", "HTTP 410")]
        self.assertIn("404", du.summarize_failures(all_missing))
        mixed = [("a", "HTTP 500"), ("b", "连接被重置")]
        self.assertIn("b", du.summarize_failures(mixed))


class Failover(unittest.TestCase):
    def setUp(self):
        self._download = du.download_candidate
        self.addCleanup(lambda: setattr(du, "download_candidate", self._download))
        self._sleep = du.time.sleep
        du.time.sleep = lambda _s: None
        self.addCleanup(lambda: setattr(du.time, "sleep", self._sleep))
        self.msgs = []
        self.cancel = threading.Event()

    def cand(self, name: str) -> dict:
        return {"name": name, "url": f"https://{name}/f.bin", "proxy": None,
                "prefix": f"https://{name}/", "kind": "第三方镜像"}

    def test_504_switches_route_without_retrying_it(self):
        calls = []

        def fake(cand, dest, emit, cancel):
            calls.append(cand["name"])
            if cand["name"] == "bad":
                raise urllib.error.HTTPError(cand["url"], 504, "Gateway Timeout", None, None)

        du.download_candidate = fake
        used, failures = du.download_with_failover(
            [self.cand("bad"), self.cand("good")], "/tmp/never-written.bin", self.msgs.append, self.cancel)
        self.assertEqual(used["name"], "good")
        self.assertEqual(calls.count("bad"), 1)          # 504 不补试，立刻换线
        self.assertEqual(len(failures), 1)
        self.assertIn("504", failures[0][1])

    def test_5xx_is_retried_once_on_the_same_route(self):
        calls = []

        def fake(cand, dest, emit, cancel):
            calls.append(cand["name"])
            if cand["name"] == "flaky":
                raise urllib.error.HTTPError(cand["url"], 503, "Unavailable", None, None)

        du.download_candidate = fake
        du.download_with_failover([self.cand("flaky"), self.cand("good")],
                                  "/tmp/never-written.bin", self.msgs.append, self.cancel)
        self.assertEqual(calls.count("flaky"), 2)        # 5xx 同一线路补试一次

    def test_all_fail_raises_with_summary(self):
        def fake(cand, dest, emit, cancel):
            raise urllib.error.HTTPError(cand["url"], 504, "Gateway Timeout", None, None)

        du.download_candidate = fake
        with self.assertRaises(RuntimeError) as ctx:
            du.download_with_failover([self.cand("a"), self.cand("b")],
                                      "/tmp/never-written.bin", self.msgs.append, self.cancel)
        self.assertIn("所有线路都超时", str(ctx.exception))


# ---------------------------------------------------------------- 分段、分卷与校验

class PartsSizing(unittest.TestCase):
    def test_parts_grow_with_size(self):
        self.assertEqual(du._parts_for_size(1 * 1024 * 1024), du.PARALLEL_PARTS)
        self.assertEqual(du._parts_for_size(20 * 1024 * 1024), 3)
        self.assertEqual(du._parts_for_size(100 * 1024 * 1024), du.PARALLEL_MAX)


class Volumes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_vol_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.msgs = []

    def test_volume_name_parsing(self):
        self.assertEqual(du._volume_parts("ComfyUI-aki-v3.2.7z.part001"), ("ComfyUI-aki-v3.2.7z", 1))
        self.assertEqual(du._volume_parts("pkg.part002"), ("pkg", 2))
        self.assertIsNone(du._volume_parts("pkg.zip"))
        self.assertIsNone(du._volume_parts("pkg.part001.txt"))

    def test_annotate_sorts_by_group_and_part(self):
        items = [{"name": "b.part002"}, {"name": "a.zip"}, {"name": "b.part001"}]
        out = du._annotate_volumes(items)
        self.assertEqual([i["name"] for i in out], ["a.zip", "b.part001", "b.part002"])
        self.assertEqual(out[1]["group"], "b")
        self.assertEqual(out[2]["part"], 2)

    def test_merge_writes_in_part_order(self):
        p1 = os.path.join(self.tmp, "x.part001")
        p2 = os.path.join(self.tmp, "x.part002")
        with open(p1, "wb") as fh:
            fh.write(b"ABC")
        with open(p2, "wb") as fh:
            fh.write(b"DEF")
        dest = os.path.join(self.tmp, "x.7z")
        du._merge_volumes([p1, p2], dest, self.msgs.append)
        with open(dest, "rb") as fh:
            self.assertEqual(fh.read(), b"ABCDEF")
        self.assertFalse(os.path.exists(dest + ".merging"))

    def test_merge_failure_leaves_no_half_file(self):
        p1 = os.path.join(self.tmp, "x.part001")
        with open(p1, "wb") as fh:
            fh.write(b"ABC")
        dest = os.path.join(self.tmp, "x.7z")
        with self.assertRaises(OSError):
            du._merge_volumes([p1, os.path.join(self.tmp, "missing.part002")], dest, self.msgs.append)
        self.assertFalse(os.path.exists(dest))
        self.assertFalse(os.path.exists(dest + ".merging"))

    def test_parse_sha256sums(self):
        digest = "a" * 64
        text = f"{digest} *SHA256SUMS.txt\n# comment\n{b'x' * 0}\nnot-a-hash  file.zip\n"
        sums = du._parse_sha256sums(text + f"{'b' * 64}  other.zip\n")
        self.assertEqual(sums.get("SHA256SUMS.txt"), digest)
        self.assertEqual(sums.get("other.zip"), "b" * 64)
        self.assertNotIn("file.zip", sums)

    def test_verify_against_sums(self):
        path = os.path.join(self.tmp, "pkg.7z")
        with open(path, "wb") as fh:
            fh.write(b"hello")
        good = du._sha256_of(path)
        self.assertEqual(du.verify_against_sums(path, {"pkg.7z": good}, self.msgs.append), good)
        self.assertTrue(os.path.exists(path))
        with self.assertRaises(RuntimeError):
            du.verify_against_sums(path, {"pkg.7z": "c" * 64}, self.msgs.append)
        self.assertFalse(os.path.exists(path))          # 校验不过要删掉，不能把坏文件留给用户


class ResolveVolumes(unittest.TestCase):
    """只贴一个分卷链接时，要通过 API 把同组其它卷一起取回来。"""

    def setUp(self):
        self._release_items = du._release_items
        self.addCleanup(lambda: setattr(du, "_release_items", self._release_items))

    def test_direct_part_link_expands_whole_group(self):
        du._release_items = lambda owner, repo, tag, port, token="": [
            {"name": "pkg.7z.part001", "url": "https://x/1", "group": "pkg.7z", "part": 1},
            {"name": "pkg.7z.part002", "url": "https://x/2", "group": "pkg.7z", "part": 2},
            {"name": "other.zip", "url": "https://x/3"},
        ]
        items = du.resolve_input("https://github.com/o/r/releases/download/v1/pkg.7z.part002", 8787)
        self.assertEqual([i["name"] for i in items], ["pkg.7z.part001", "pkg.7z.part002"])

    def test_plain_asset_keeps_repo_and_ref(self):
        items = du.resolve_input("https://github.com/o/r/releases/download/v1/tool.exe", 8787)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["repo"], "o/r")
        self.assertEqual(items[0]["ref"], "v1")


class Classify(unittest.TestCase):
    def test_platforms(self):
        self.assertEqual(du.classify_asset("setup.exe"), "Windows")
        self.assertEqual(du.classify_asset("app.dmg"), "macOS")
        self.assertEqual(du.classify_asset("tool.AppImage"), "Linux")
        self.assertEqual(du.classify_asset("app-release.apk"), "Android")
        self.assertEqual(du.classify_asset("PowerToysUserSetup-0.85.1-x64.exe"), "Windows")
        self.assertEqual(du.classify_asset("source.tar.gz"), "其他")


if __name__ == "__main__":
    unittest.main(verbosity=2)
