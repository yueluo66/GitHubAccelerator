# -*- coding: utf-8 -*-
"""v3.7.0 回归测试：模型源、模型下载回退、OpenAI 兼容网关。

全部本地打桩/本地 HTTP，不访问真实模型站。

    python -m unittest tests.test_v37 -v
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import model_download
import model_gateway
import model_sources

HF_URL = "https://huggingface.co/Qwen/Qwen2.5-7B-Instruct/resolve/main/config.json?download=true"


class ModelSourcesTests(unittest.TestCase):
    def test_rewrite_hf_url_keeps_path_and_query(self):
        changed = model_sources.rewrite_hf_url(HF_URL, "https://hf-mirror.com")
        self.assertEqual(
            changed,
            "https://hf-mirror.com/Qwen/Qwen2.5-7B-Instruct/resolve/main/config.json?download=true",
        )

    def test_candidates_follow_priority(self):
        config = {"sources": [
            {"id": "official", "type": "huggingface", "base_url": "https://huggingface.co",
             "enabled": True, "priority": 10},
            {"id": "mirror", "type": "huggingface", "base_url": "https://hf-mirror.com",
             "enabled": True, "priority": 5},
        ]}
        candidates = model_sources.candidate_urls(HF_URL, config)
        self.assertEqual([c["name"] for c in candidates], ["mirror", "official"])
        self.assertTrue(candidates[0]["url"].startswith("https://hf-mirror.com/"))

    def test_non_hf_url_is_not_rewritten(self):
        candidates = model_sources.candidate_urls("https://example.com/a.bin", {"sources": []})
        self.assertEqual(candidates[0]["url"], "https://example.com/a.bin")

    def test_modelscope_template(self):
        source = {"resolve_template": "https://modelscope.cn/models/{repo}/resolve/master/{path}"}
        self.assertEqual(
            model_sources.modelscope_file_url(source, "Qwen/Qwen2.5-7B-Instruct", "config.json"),
            "https://modelscope.cn/models/Qwen/Qwen2.5-7B-Instruct/resolve/master/config.json",
        )


class ModelDownloadTests(unittest.TestCase):
    def test_download_file_falls_back_to_next_source(self):
        calls = []

        def fake_download(cand, dest, emit, cancel):
            calls.append(cand["url"])
            if len(calls) == 1:
                raise RuntimeError("mirror failed")

        config = {"sources": [
            {"id": "mirror", "type": "huggingface", "base_url": "https://hf-mirror.com",
             "enabled": True, "priority": 1},
            {"id": "official", "type": "huggingface", "base_url": "https://huggingface.co",
             "enabled": True, "priority": 2},
        ]}
        with mock.patch.object(model_download.transfer, "download_candidate",
                               side_effect=fake_download):
            chosen = model_download.download_file(
                HF_URL, os.path.join(tempfile.gettempdir(), "ga_v37_model.bin"), config)
        self.assertEqual(len(calls), 2)
        self.assertEqual(chosen["name"], "official")


class _UpstreamHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        payload = json.dumps({"id": "ok", "model": body.get("model"),
                              "choices": [{"message": {"content": "hi"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):  # noqa: A003
        pass


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.config = {
            "host": "127.0.0.1", "port": 0, "default_provider": "local",
            "providers": [{
                "id": "local", "type": "openai",
                "base_url": f"http://127.0.0.1:{self.upstream.server_port}/v1",
                "enabled": True, "models": {"test": "real-model"},
            }],
        }
        self.gateway = model_gateway.create_server(self.config, port=0)
        threading.Thread(target=self.gateway.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.gateway.server_port}"

    def tearDown(self):
        self.gateway.shutdown()
        self.gateway.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()

    def test_chat_route_rewrites_model_and_lists_models(self):
        request = urllib.request.Request(
            self.url + "/v1/chat/completions",
            data=json.dumps({"model": "local/test",
                             "messages": [{"role": "user", "content": "x"}]}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read())
        self.assertEqual(payload["model"], "real-model")
        with urllib.request.urlopen(self.url + "/v1/models", timeout=5) as response:
            models = json.loads(response.read())["data"]
        self.assertEqual(models[0]["id"], "local/test")

    def test_unknown_provider_is_rejected(self):
        request = urllib.request.Request(
            self.url + "/v1/chat/completions",
            data=json.dumps({"model": "nope/test", "messages": []}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(caught.exception.code, 400)


if __name__ == "__main__":
    unittest.main()