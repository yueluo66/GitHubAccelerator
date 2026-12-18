# -*- coding: utf-8 -*-
"""下载编排的两个补充优化（v2.6.0）：

1. 自动续传仍然失败时，丢弃断点、按全新下载再来一轮（断点本身可能已经坏了）；
2. 分卷组合并后 SHA256SUMS 对不上时，整组作废、避开各自的线路重新下载，而不是直接报错。

全部打桩、不联网：

    python -m unittest tests.test_v26 -v
"""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error

import downloader_ui as du
import transfer


class FailoverPatches(unittest.TestCase):
    """换线路相关的公共打桩：不真等、不写真实统计文件。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_v26_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dest = os.path.join(self.tmp, "f.bin")
        self.msgs: list = []
        self.cancel = threading.Event()
        self.notes: list = []
        self._orig = {name: getattr(du, name) for name in
                      ("download_candidate", "note_route", "RETRY_ROUND_DELAY")}
        du.RETRY_ROUND_DELAY = 0.0
        du.note_route = lambda prefix, ok: self.notes.append((prefix, ok))
        self._orig_sleep = du.time.sleep
        du.time.sleep = lambda _s: None
        self.addCleanup(self._restore)

    def _restore(self):
        for name, value in self._orig.items():
            setattr(du, name, value)
        du.time.sleep = self._orig_sleep

    @staticmethod
    def cand(name: str) -> dict:
        return {"name": name, "url": f"https://{name}/f.bin", "proxy": None,
                "prefix": f"https://{name}/", "kind": "第三方镜像"}


class ResumeFallback(FailoverPatches):
    """续传轮也失败 → 清掉断点 → 从头下载一次（而不是原地放弃）。"""

    def test_resume_failure_falls_back_to_clean_download(self):
        calls: list[str] = []
        part_flags: list[bool] = []

        def fake(cand, dest, emit, cancel):
            calls.append(cand["name"])
            part_flags.append(os.path.exists(dest + ".part"))
            if len(calls) <= 3:                     # 两轮 + 续传轮都在网络层失败
                with open(dest + ".part", "wb") as fh:
                    fh.write(b"x" * 4096)
                raise ConnectionResetError("connection reset by peer")
            with open(dest, "wb") as fh:            # 第四轮：丢掉断点后的全新下载
                fh.write(b"x" * 4096)

        du.download_candidate = fake
        used, _failures = du.download_with_failover([self.cand("a")], self.dest,
                                                    self.msgs.append, self.cancel)
        self.assertEqual(used["name"], "a")
        self.assertEqual(len(calls), 4)
        self.assertTrue(part_flags[2], "续传轮应当接着上次的 .part 往下下")
        self.assertFalse(part_flags[3], "全新一轮开跑前必须先清掉断点")
        self.assertTrue(any("改为从头下载" in str(m) for m in self.msgs))

    def test_clean_round_removes_segments_and_metadata(self):
        calls: list[int] = []

        def fake(cand, dest, emit, cancel):
            calls.append(1)
            if len(calls) <= 3:                            # 模拟分段续传每次都断在同一处
                for i in range(transfer.PARALLEL_MAX):
                    with open(f"{dest}.{i}.part", "wb") as fh:
                        fh.write(b"y" * 1024)
                with open(dest + ".part.meta", "w", encoding="utf-8") as fh:
                    fh.write('{"mode": "parts"}')
                raise ConnectionResetError("reset")
            with open(dest, "wb") as fh:
                fh.write(b"done")

        du.download_candidate = fake
        du.download_with_failover([self.cand("a")], self.dest, self.msgs.append, self.cancel)
        leftovers = [p for p in os.listdir(self.tmp) if p != "f.bin"]
        self.assertEqual(leftovers, [], f"全新下载前应当清干净，仍有：{leftovers}")

    def test_http_failure_keeps_partial_data_and_skips_clean_round(self):
        """线路明确回 403：断点不是问题，扔掉已下的大半截只会白费，应当保留断点并直接报错。"""
        calls: list[int] = []

        def fake(cand, dest, emit, cancel):
            calls.append(1)
            with open(dest + ".part", "wb") as fh:
                fh.write(b"x" * 4096)
            raise urllib.error.HTTPError(cand["url"], 403, "Forbidden", None, None)

        du.download_candidate = fake
        with self.assertRaises(RuntimeError):
            du.download_with_failover([self.cand("a")], self.dest, self.msgs.append, self.cancel)
        self.assertEqual(len(calls), 2)            # 两轮各一次，不再多跑一轮「从头下载」
        self.assertTrue(os.path.exists(self.dest + ".part"), "线路侧失败不该丢掉已下载的数据")
        self.assertFalse(any("改为从头下载" in str(m) for m in self.msgs))
        self.assertTrue(any("仍然保留" in str(m) for m in self.msgs))

    def test_416_is_treated_as_broken_resume_state(self):
        """416 = 服务端认为请求范围不成立：这时断点确实坏了，要清掉重下。"""
        part_flags: list[bool] = []

        def fake(cand, dest, emit, cancel):
            part_flags.append(os.path.exists(dest + ".part"))
            if len(part_flags) <= 2:
                with open(dest + ".part", "wb") as fh:
                    fh.write(b"x" * 4096)
                raise urllib.error.HTTPError(cand["url"], 416, "Range Not Satisfiable", None, None)
            with open(dest, "wb") as fh:
                fh.write(b"ok")

        du.download_candidate = fake
        du.download_with_failover([self.cand("a")], self.dest, self.msgs.append, self.cancel)
        self.assertEqual(len(part_flags), 3)
        self.assertFalse(part_flags[2], "全新一轮开跑前必须先清掉断点")
        self.assertTrue(any("改为从头下载" in str(m) for m in self.msgs))

    def test_discard_resume_is_public_and_idempotent(self):
        for i in range(transfer.PARALLEL_MAX):
            with open(f"{self.dest}.{i}.part", "wb") as fh:
                fh.write(b"z")
        with open(self.dest + ".part", "wb") as fh:
            fh.write(b"z")
        with open(self.dest + ".part.meta", "w", encoding="utf-8") as fh:
            fh.write("{}")
        with open(self.dest, "wb") as fh:           # 已完成的成品不该被牵连
            fh.write(b"keep")
        transfer.discard_resume(self.dest)
        transfer.discard_resume(self.dest)          # 再调一次也不能报错
        self.assertEqual(os.listdir(self.tmp), ["f.bin"])


class VolumeGroupReverify(FailoverPatches):
    """分卷组合并后按 SHA256SUMS 校验：不符就整组换线路重下。"""

    GOOD = b"AAABBB"
    VOLUMES = {"pkg.7z.part001": b"AAA", "pkg.7z.part002": b"BBB"}

    def setUp(self):
        super().setUp()
        self.order: list[tuple[str, str]] = []
        self._orig_rank = du.rank_channels
        self._orig_cfg = du._load_ui_config
        self._orig_save = du._save_ui_config
        self._orig_sums = du.fetch_sha256sums
        du._load_ui_config = lambda: {}
        du._save_ui_config = lambda **updates: None
        du.rank_channels = lambda url, port, emit, extra_prefixes=None, routes=None: [
            self.cand("坏镜像"), self.cand("好镜像")]
        du.fetch_sha256sums = lambda repo, ref, port: {"pkg.7z": hashlib.sha256(self.GOOD).hexdigest()}
        self.addCleanup(self._restore_v26)

    def _restore_v26(self):
        du.rank_channels = self._orig_rank
        du._load_ui_config = self._orig_cfg
        du._save_ui_config = self._orig_save
        du.fetch_sha256sums = self._orig_sums

    def _serve(self, good_mirror: str = "好镜像") -> None:
        def fake(cand, dest, emit, cancel):
            name = os.path.basename(dest)
            self.order.append((cand["name"], name))
            payload = (self.VOLUMES[name] if cand["name"] == good_mirror
                       else b"bad-" + name.encode())
            with open(dest, "wb") as fh:
                fh.write(payload)

        du.download_candidate = fake

    def _items(self) -> list[dict]:
        return [{"name": name, "url": f"https://github.com/o/r/releases/download/v1/{name}",
                 "size": 0, "sha256": None, "group": "pkg.7z", "part": part,
                 "repo": "o/r", "ref": "v1"}
                for part, name in enumerate(self.VOLUMES, 1)]

    def test_checksum_mismatch_redownloads_group_from_other_mirror(self):
        self._serve()
        saved, digests = du.download_items(self._items(), self.tmp, self.msgs.append,
                                           self.cancel, 8787)
        self.assertEqual(saved, [os.path.join(self.tmp, "pkg.7z")])
        self.assertEqual(digests, [hashlib.sha256(self.GOOD).hexdigest()])
        self.assertEqual([m for m, _n in self.order],
                         ["坏镜像", "坏镜像", "好镜像", "好镜像"], "校验不符后应当整组换线路重下")
        with open(saved[0], "rb") as fh:
            self.assertEqual(fh.read(), self.GOOD)
        self.assertTrue(any("重新下载整组" in str(m) for m in self.msgs))
        self.assertTrue(any(ok is False for _p, ok in self.notes), "给错内容的线路要记一次失败")

    def test_two_bad_rounds_report_error_without_looping(self):
        self._serve(good_mirror="不存在的镜像")       # 两条线路都返回错误内容
        with self.assertRaises(RuntimeError) as ctx:
            du.download_items(self._items(), self.tmp, self.msgs.append, self.cancel, 8787)
        self.assertIn("SHA256SUMS", str(ctx.exception))
        self.assertEqual(len(self.order), 4, "只允许重下一次整组，不能无限重试")
        self.assertEqual([p for p in os.listdir(self.tmp) if p == "pkg.7z"], [],
                         "校验失败的成品必须删掉，不能留给用户")

    def test_matching_sums_merge_without_extra_download(self):
        self._serve(good_mirror="坏镜像")             # 一路都对：不该触发重下
        saved, _digests = du.download_items(self._items(), self.tmp, self.msgs.append,
                                            self.cancel, 8787)
        self.assertEqual(len(self.order), 2)
        with open(saved[0], "rb") as fh:
            self.assertEqual(fh.read(), self.GOOD)

    def test_no_alternative_channel_reports_original_checksum_error(self):
        """只有一条线路时没法换：报错要带上真正的校验结论，而不是一句「没有可用通道」。"""
        du.rank_channels = lambda *a, **k: [self.cand("坏镜像")]
        self._serve()
        with self.assertRaises(RuntimeError) as ctx:
            du.download_items(self._items(), self.tmp, self.msgs.append, self.cancel, 8787)
        message = str(ctx.exception)
        self.assertIn("SHA256SUMS", message)
        self.assertIn("没有可用的下载通道", message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
