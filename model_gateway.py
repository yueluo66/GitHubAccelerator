"""OpenAI 兼容的多来源模型网关（纯标准库）。

把 /v1/chat/completions、/v1/completions、/v1/embeddings 按模型名前缀路由到
本地 OpenAI 兼容服务、OpenAI、HF/ModelScope 的兼容端点。HF/ModelScope 只有在
它们提供 OpenAI 兼容接口时才可配置，不会把模型下载地址误当成推理 API。
"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_CONFIG = {
    "host": "127.0.0.1",
    "port": 8080,
    "api_key_env": "GATEWAY_API_KEY",
    "default_provider": "local",
    "providers": [
        {"id": "local", "type": "openai", "base_url": "http://127.0.0.1:11434/v1",
         "enabled": True, "models": {"qwen2.5:7b": "qwen2.5:7b"}},
        {"id": "openai", "type": "openai", "base_url": "https://api.openai.com/v1",
         "enabled": False, "api_key_env": "OPENAI_API_KEY", "models": {}},
        {"id": "hf", "type": "openai", "base_url": "https://router.huggingface.co/v1",
         "enabled": False, "api_key_env": "HF_TOKEN", "models": {}},
        {"id": "modelscope", "type": "openai", "base_url": "http://127.0.0.1:8000/v1",
         "enabled": False, "models": {}},
    ],
}


def config_path() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "GitHubAccelerator", "model_gateway.json")


def load_config(path: str | None = None) -> dict:
    target = path or config_path()
    data = dict(DEFAULT_CONFIG)
    try:
        with open(target, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            data.update(loaded)
    except (OSError, ValueError):
        pass
    if not isinstance(data.get("providers"), list):
        data["providers"] = []
    return data


def _providers(config: dict) -> dict[str, dict]:
    return {str(p.get("id")): p for p in config.get("providers", [])
            if isinstance(p, dict) and p.get("enabled", True)}


def resolve_model(config: dict, model: str) -> tuple[dict, str]:
    """`provider/model` 路由；无前缀时使用 default_provider。"""
    providers = _providers(config)
    if "/" in model:
        prefix, name = model.split("/", 1)
        if prefix not in providers:
            raise ValueError(f"未启用或未知模型来源：{prefix}")
        provider = providers[prefix]
    else:
        provider = providers.get(str(config.get("default_provider") or ""))
        name = model
        if not provider:
            raise ValueError("没有可用的默认模型来源")
    mapping = provider.get("models") if isinstance(provider.get("models"), dict) else {}
    return provider, str(mapping.get(name, name))


def _api_key(config: dict) -> str:
    env = str(config.get("api_key_env") or "")
    return os.environ.get(env, "") if env else ""


class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "GitHubAccelerator-Gateway/1.0"

    @property
    def config(self) -> dict:
        return getattr(self.server, "config", DEFAULT_CONFIG)

    def log_message(self, fmt, *args):  # noqa: A003
        print(f"[gateway] {self.address_string()} {fmt % args}", flush=True)

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        key = _api_key(self.config)
        if not key:
            return True
        auth = self.headers.get("Authorization", "")
        return auth == f"Bearer {key}"

    def do_GET(self) -> None:  # noqa: N802
        if not self._authorized():
            self._send_json(401, {"error": {"message": "invalid api key"}})
            return
        if self.path.split("?", 1)[0] in ("/health", "/v1/health"):
            self._send_json(200, {"status": "ok"})
            return
        if self.path.split("?", 1)[0] != "/v1/models":
            self._send_json(404, {"error": {"message": "not found"}})
            return
        data = []
        for provider_id, provider in _providers(self.config).items():
            mapping = provider.get("models") if isinstance(provider.get("models"), dict) else {}
            for alias in mapping:
                data.append({"id": f"{provider_id}/{alias}", "object": "model",
                             "owned_by": provider_id})
        self._send_json(200, {"object": "list", "data": data})

    def do_POST(self) -> None:  # noqa: N802
        if not self._authorized():
            self._send_json(401, {"error": {"message": "invalid api key"}})
            return
        path = self.path.split("?", 1)[0]
        if not path.startswith("/v1/"):
            self._send_json(404, {"error": {"message": "not found"}})
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"error": {"message": "invalid JSON"}})
            return
        model = str(body.get("model") or "")
        try:
            provider, upstream_model = resolve_model(self.config, model)
        except ValueError as exc:
            self._send_json(400, {"error": {"message": str(exc)}})
            return
        body["model"] = upstream_model
        base = str(provider.get("base_url") or "").rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3]
        upstream_url = base + path
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        token_env = str(provider.get("api_key_env") or "")
        if token_env and os.environ.get(token_env):
            headers["Authorization"] = f"Bearer {os.environ[token_env]}"
        request = urllib.request.Request(
            upstream_url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers, method="POST",
        )
        try:
            response = urllib.request.urlopen(request, timeout=600.0)
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            self.send_response(exc.code)
            content_type = exc.headers.get("Content-Type", "application/json")
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        except Exception as exc:  # noqa: BLE001
            self._send_json(502, {"error": {"message": f"upstream error: {exc}"}})
            return
        with response:
            content_type = response.headers.get("Content-Type", "application/json")
            stream = (str(body.get("stream") or "").lower() == "true"
                      or "text/event-stream" in content_type)
            if stream:
                self.send_response(response.status)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                while True:
                    chunk = response.read(8192)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
                return
            payload = response.read()
            self.send_response(response.status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)


def create_server(config: dict | None = None, port: int | None = None) -> ThreadingHTTPServer:
    cfg = config or load_config()
    host = str(cfg.get("host") or "127.0.0.1")
    server = ThreadingHTTPServer((host, int(port or cfg.get("port") or 8080)), GatewayHandler)
    server.config = cfg
    return server


def run(config: dict | None = None, port: int | None = None) -> int:
    server = create_server(config, port)
    print(f"模型网关：http://{server.server_address[0]}:{server.server_address[1]}/v1", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0