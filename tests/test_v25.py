# -*- coding: utf-8 -*-
"""v2.5.0 的回归测试：模块拆分后的导出面 + 两个新增强（自动续传、校验失败换镜像重下）。

全部打桩、不联网：download_candidate / rank_channels / _load_ui_config 都在 downloader_ui 上打桩，
打桩点与生产代码里的调用点一致（拆分后这些调用仍走 downloader_ui 的全局名，所以桩一定生效）。

    python -m unittest tests.test_v25 -v
"""
from __future__ import annotations

import ast
import hashlib
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error

import downloader_ui as du
import github_accelerator as ga
import mirrors
import transfer
import verify


class FailoverPatches(unittest.TestCase):
    """换线路相关的公共打桩：不真等、不写真实统计文件。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_v25_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dest = os.path.join(self.tmp, "f.bin")
        self.msgs: list = []
        self.cancel = threading.Event()
        self._orig_download = du.download_candidate
        self.addCleanup(lambda: setattr(du, "download_candidate", self._orig_download))
        delay = du.RETRY_ROUND_DELAY
        du.RETRY_ROUND_DELAY = 0.0
        self.addCleanup(lambda: setattr(du, "RETRY_ROUND_DELAY", delay))
        self._orig_note = du.note_route
        du.note_route = lambda *a, **k: None
        self.addCleanup(lambda: setattr(du, "note_route", self._orig_note))
        self._orig_sleep = du.time.sleep
        du.time.sleep = lambda _s: None
        self.addCleanup(lambda: setattr(du.time, "sleep", self._orig_sleep))

    @staticmethod
    def cand(name: str) -> dict:
        return {"name": name, "url": f"https://{name}/f.bin", "proxy": None,
                "prefix": f"https://{name}/", "kind": "第三方镜像"}


class AutoResume(FailoverPatches):
    """整轮都没成功、但磁盘上已攒下可续传的数据时，自动从断点再续一次。"""

    def test_resume_round_after_interrupted_download(self):
        calls: list[str] = []

        def fake(cand, dest, emit, cancel):
            calls.append(cand["name"])
            if len(calls) == 1:                       # 第一轮：写了半截就断（网络类失败，.part 保留）
                with open(dest + ".part", "wb") as fh:
                    fh.write(b"x" * 4096)
                raise ConnectionResetError("connection reset by peer")
            if len(calls) == 2:                       # 第二轮：线路自己挂了（有 HTTP 应答）
                raise urllib.error.HTTPError(cand["url"], 504, "Gateway Timeout", None, None)
            with open(dest, "wb") as fh:              # 续传这一轮成功
                fh.write(b"x" * 4096)

        du.download_candidate = fake
        used, _failures = du.download_with_failover([self.cand("a")], self.dest,
                                                    self.msgs.append, self.cancel)
        self.assertEqual(used["name"], "a")
        self.assertEqual(len(calls), 3)                # 两轮失败 + 一次断点续传
        self.assertTrue(any("断点自动续传" in str(m) for m in self.msgs))
        self.assertTrue(os.path.exists(self.dest))

    def test_no_resume_round_without_saved_bytes(self):
        calls: list[str] = []

        def fake(cand, dest, emit, cancel):
            calls.append(cand["name"])
            raise urllib.error.HTTPError(cand["url"], 403, "Forbidden", None, None)

        du.download_candidate = fake
        with self.assertRaises(RuntimeError):
            du.download_with_failover([self.cand("a")], self.dest, self.msgs.append, self.cancel)
        self.assertEqual(len(calls), 1)                # 没有任何已下载字节：不再空转一轮
        self.assertFalse(any("断点自动续传" in str(m) for m in self.msgs))


class MirrorReverify(FailoverPatches):
    """下完发现内容不对（大小 / SHA256）时，丢弃文件并换下一条线路重下一次。"""

    GOOD = b"good-content"
    BAD_SHORT = b"error-page"
    BAD_SAME_SIZE = b"erro-content"

    def setUp(self):
        super().setUp()
        self._orig_rank = du.rank_channels
        self._orig_cfg = du._load_ui_config
        self._orig_save = du._save_ui_config
        du._load_ui_config = lambda: {}
        du._save_ui_config = lambda **updates: None
        self.addCleanup(lambda: setattr(du, "rank_channels", self._orig_rank))
        self.addCleanup(lambda: setattr(du, "_load_ui_config", self._orig_cfg))
        self.addCleanup(lambda: setattr(du, "_save_ui_config", self._orig_save))
        self._orig_dir = ga.DATA_DIR
        ga.DATA_DIR = self.tmp
        self.addCleanup(lambda: setattr(ga, "DATA_DIR", self._orig_dir))

    def _rank(self, names: list[str]) -> None:
        du.rank_channels = lambda url, port, emit, extra_prefixes=None, routes=None: [
            self.cand(name) for name in names]

    def _item(self, size: int, sha: str | None) -> dict:
        return {"name": "pkg.bin", "url": "https://github.com/o/r/releases/download/v1/pkg.bin",
                "size": size, "sha256": sha}

    def _fake_channel(self, order: list[str], payloads: dict[str, bytes]):
        def fake(cand, dest, emit, cancel):
            order.append(cand["name"])
            with open(dest, "wb") as fh:
                fh.write(payloads[cand["name"]])
        du.download_candidate = fake

    def test_size_mismatch_switches_to_next_mirror(self):
        order: list[str] = []
        self._rank(["坏镜像", "好镜像"])
        self._fake_channel(order, {"坏镜像": self.BAD_SHORT, "好镜像": self.GOOD})
        digest = hashlib.sha256(self.GOOD).hexdigest()
        saved, digests = du.download_items([self._item(len(self.GOOD), digest)], self.tmp,
                                           self.msgs.append, self.cancel, 8787)
        self.assertEqual(order, ["坏镜像", "好镜像"])       # 校验不符后自动换了下一条线路
        self.assertEqual(digests[0], digest)
        with open(saved[0], "rb") as fh:
            self.assertEqual(fh.read(), self.GOOD)
        self.assertTrue(any("换一条线路" in str(m) for m in self.msgs))

    def test_sha_mismatch_with_right_size_switches_mirror(self):
        order: list[str] = []
        self._rank(["坏镜像", "好镜像"])
        self._fake_channel(order, {"坏镜像": self.BAD_SAME_SIZE, "好镜像": self.GOOD})
        digest = hashlib.sha256(self.GOOD).hexdigest()
        saved, digests = du.download_items([self._item(len(self.GOOD), digest)], self.tmp,
                                           self.msgs.append, self.cancel, 8787)
        self.assertEqual(order, ["坏镜像", "好镜像"])
        self.assertEqual(digests[0], digest)
        self.assertTrue(os.path.exists(saved[0]))

    def test_single_bad_mirror_reports_error_without_looping(self):
        order: list[str] = []
        self._rank(["坏镜像"])
        self._fake_channel(order, {"坏镜像": self.BAD_SHORT})
        digest = hashlib.sha256(self.GOOD).hexdigest()
        with self.assertRaises(RuntimeError) as ctx:
            du.download_items([self._item(len(self.GOOD), digest)], self.tmp,
                              self.msgs.append, self.cancel, 8787)
        self.assertIn("已删除该文件", str(ctx.exception))
        self.assertEqual(order.count("坏镜像"), 1)          # 没有别的线路可换：只下一次，不空转


class ModuleSplit(unittest.TestCase):
    """拆分不改对外契约：老名字照样从 downloader_ui 拿得到，新模块不依赖界面。"""

    def test_reexports_point_to_new_modules(self):
        self.assertIs(du.download_candidate, transfer.download_candidate)
        self.assertIs(du._download_stream, transfer._download_stream)
        self.assertIs(du.DownloadCancelled, transfer.DownloadCancelled)
        self.assertIs(du._probe, mirrors._probe)
        self.assertIs(du.note_route, mirrors.note_route)
        self.assertIs(du._sha256_of, verify._sha256_of)
        self.assertIs(du.verify_against_sums, verify.verify_against_sums)

    def test_split_modules_do_not_import_gui(self):
        """拆出去的模块必须能在没有 tkinter 的环境里用（AST 看 import，不看文档里的字眼）。"""
        for mod in (mirrors, transfer, verify):
            with open(mod.__file__, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
            names = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names.add(node.module.split(".")[0])
            for banned in ("tkinter", "gui", "downloader_ui"):
                self.assertNotIn(banned, names, f"{os.path.basename(mod.__file__)} 不该依赖 {banned}")

    def test_mirror_row_messages_have_four_fields_everywhere(self):
        """mirror_row 形状守卫：原来是只扫 downloader_ui，拆分后连新模块一起扫。"""
        bad = []
        for mod in (du, mirrors, transfer, verify):
            with open(mod.__file__, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id == "emit"):
                    continue
                if not (node.args and isinstance(node.args[0], ast.Tuple) and node.args[0].elts):
                    continue
                first = node.args[0].elts[0]
                if (isinstance(first, ast.Constant) and first.value == "mirror_row"
                        and len(node.args[0].elts) != 4):
                    bad.append((os.path.basename(mod.__file__), node.lineno))
        self.assertEqual(bad, [], f"mirror_row 必须是 4 元组，违规位置：{bad}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
