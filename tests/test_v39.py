# -*- coding: utf-8 -*-
"""v3.7.2 回归测试：HF 镜像集成。

- hf-mirror.com / ModelScope 在 PAC 模式下始终直连，不受旧手动代理影响；
- 默认模型源启用 hf-mirror，并优先于 HF 官方；
- 主界面新增「打开 HF 镜像」入口（由 GUI 冒烟覆盖初始化）。

    python -m unittest tests.test_v39 -v
"""
from __future__ import annotations

import unittest

import github_accelerator as ga
import model_sources


class HfMirrorPacTests(unittest.TestCase):
    def test_hf_mirror_is_direct_before_github_and_fallback(self):
        script = ga.pac_script(8787, "PROXY 127.0.0.1:7890")
        self.assertIn('host === "hf-mirror.com"', script)
        mirror_at = script.index('host === "hf-mirror.com"')
        github_at = script.index('host === "github.com"')
        self.assertLess(mirror_at, github_at)
        self.assertIn('return "DIRECT";', script[mirror_at:github_at])

    def test_modelscope_is_direct(self):
        script = ga.pac_script(8787, "PROXY 127.0.0.1:7890")
        self.assertIn('host === "modelscope.cn"', script)
        self.assertIn('dnsDomainIs(host, ".modelscope.cn")', script)


class HfMirrorDefaultTests(unittest.TestCase):
    def test_default_sources_enable_mirror_before_official(self):
        cfg = model_sources.load_config("/no/such/model_sources.json")
        sources = {s["id"]: s for s in cfg["sources"] if s.get("type") == "huggingface"}
        self.assertTrue(sources["hf-mirror"]["enabled"])
        self.assertLess(int(sources["hf-mirror"]["priority"]),
                        int(sources["hf-official"]["priority"]))


if __name__ == "__main__":
    unittest.main()