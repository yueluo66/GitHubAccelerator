# -*- coding: utf-8 -*-
"""v3.7.1 回归测试：HF 访问优化。

- 模型域名优先使用加密 DNS，避免系统 DNS 污染；
- HF_ENDPOINT 环境变量可覆盖/补充模型源；
- --model-check 能渲染 DNS、直连、本地代理三组结果。

    python -m unittest tests.test_v38 -v
"""
from __future__ import annotations

import os
import socket
import tempfile
import unittest
from unittest import mock

import config
import github_accelerator as ga
import model_check
import model_sources


class ModelHostTests(unittest.TestCase):
    def test_model_host_detection(self):
        self.assertTrue(config.is_model_host("huggingface.co"))
        self.assertTrue(config.is_model_host("cdn-lfs.huggingface.co"))
        self.assertTrue(config.is_model_host("hf-mirror.com"))
        self.assertFalse(config.is_model_host("github.com"))

    def test_resolve_prefers_doh_for_model_host(self):
        ga._dns_cache.clear()
        system = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("9.9.9.9", 443))]
        with mock.patch.object(ga, "doh_query", return_value=["1.2.3.4"]), \
                mock.patch.object(ga, "doh_query6", return_value=[]), \
                mock.patch.object(ga.socket, "getaddrinfo", return_value=system):
            infos = ga._resolve("huggingface.co", 443)
        self.assertEqual(infos[0][4][0], "1.2.3.4")
        self.assertEqual(infos[1][4][0], "9.9.9.9")


class ModelSourceEnvTests(unittest.TestCase):
    def test_hf_endpoint_is_added_when_config_missing(self):
        tmp = tempfile.mkdtemp(prefix="ga_v38_")
        missing = os.path.join(tmp, "model_sources.json")
        with mock.patch.object(model_sources, "config_path", return_value=missing), \
                mock.patch.dict(os.environ, {"HF_ENDPOINT": "https://hf.example.com"}):
            cfg = model_sources.load_config()
        self.assertEqual(cfg["sources"][0]["id"], "hf-env")
        self.assertEqual(cfg["sources"][0]["base_url"], "https://hf.example.com")

    def test_hf_endpoint_does_not_duplicate_existing_source(self):
        cfg = {"sources": [{"id": "mirror", "type": "huggingface",
                            "base_url": "https://hf-mirror.com", "enabled": True}]}
        path = os.path.join(tempfile.mkdtemp(prefix="ga_v38_"), "model_sources.json")
        import json
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        with mock.patch.dict(os.environ, {"HF_ENDPOINT": "https://hf-mirror.com"}):
            loaded = model_sources.load_config(path)
        self.assertEqual(len(loaded["sources"]), 1)


class ModelCheckTests(unittest.TestCase):
    def test_render_marks_direct_and_proxy(self):
        rows = [{
            "name": "HF 官方", "url": "https://huggingface.co/",
            "dns": ["1.2.3.4"], "dns_error": "",
            "direct": {"ok": False, "status": None, "error": "timeout"},
            "proxy": {"ok": True, "status": 200, "error": ""},
        }]
        text = model_check.render(rows)
        self.assertIn("直连：timeout", text)
        self.assertIn("本地代理：HTTP 200", text)
        self.assertIn("HF 镜像", text)


if __name__ == "__main__":
    unittest.main()