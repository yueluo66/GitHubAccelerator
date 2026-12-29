"""模型源配置与 URL 规范化。

支持三类来源：
- Hugging Face 官方 / hf-mirror.com / 自建镜像：复用同一套 /api 与 /resolve 路径；
- ModelScope：直接文件 URL，或按模板把 repo/path 组装成下载地址；
- 本地目录：只作为 API 路由/模型注册，不产生下载任务。

配置文件默认位于 %APPDATA%\\GitHubAccelerator\\model_sources.json。
"""
from __future__ import annotations

import json
import os
import urllib.parse

DEFAULT_SOURCES = [
    {"id": "local", "type": "local", "root": "models", "enabled": True, "priority": 5},
    {"id": "hf-official", "type": "huggingface", "base_url": "https://huggingface.co",
     "enabled": True, "priority": 10, "token_env": "HF_TOKEN"},
    {"id": "hf-mirror", "type": "huggingface", "base_url": "https://hf-mirror.com",
     "enabled": True, "priority": 5},
    {"id": "modelscope", "type": "modelscope", "base_url": "https://modelscope.cn",
     "enabled": True, "priority": 30,
     "resolve_template": "https://modelscope.cn/models/{repo}/resolve/master/{path}"},
]

HF_HOSTS = {"huggingface.co", "hf-mirror.com"}


def config_path() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "GitHubAccelerator", "model_sources.json")


def load_config(path: str | None = None) -> dict:
    """读取模型源配置；文件不存在或损坏时退回内置默认值，并尊重 HF_ENDPOINT。"""
    target = path or config_path()
    data = None
    try:
        with open(target, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict) and isinstance(loaded.get("sources"), list):
            data = loaded
    except (OSError, ValueError):
        data = None
    sources = [dict(item) for item in (data.get("sources") if data else DEFAULT_SOURCES)]
    endpoint = os.environ.get("HF_ENDPOINT", "").strip()
    if endpoint and not any(str(s.get("base_url") or "").rstrip("/") == endpoint.rstrip("/")
                            for s in sources if isinstance(s, dict)):
        sources.insert(0, {"id": "hf-env", "type": "huggingface", "base_url": endpoint,
                           "enabled": True, "priority": 1})
    return {"sources": sources}


def save_config(config: dict, path: str | None = None) -> None:
    target = path or config_path()
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8") as fh:
        json.dump(config, fh, ensure_ascii=False, indent=2)


def rewrite_hf_url(url: str, endpoint: str) -> str:
    """只替换 Hugging Face 官方域名，保留 revision、文件名和查询参数。"""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.netloc.lower() not in HF_HOSTS:
        return url
    base = urllib.parse.urlsplit(endpoint if "://" in endpoint else "https://" + endpoint)
    return urllib.parse.urlunsplit((base.scheme, base.netloc, parts.path, parts.query, parts.fragment))


def _source_url(source: dict, url: str) -> str:
    base = str(source.get("base_url") or "").rstrip("/")
    if source.get("type") == "huggingface" and base:
        return rewrite_hf_url(url, base)
    return url


def candidate_urls(url: str, config: dict | None = None) -> list[dict]:
    """把一个 Hugging Face 下载地址展开为多个候选来源，按 priority 排序。

    只对配置中的 Hugging Face 域名做镜像替换；其它 URL 原样返回，避免把任意
    第三方地址或 Token 发到未配置的镜像。
    """
    cfg = config or load_config()
    sources = [s for s in cfg.get("sources", []) if isinstance(s, dict) and s.get("enabled", True)]
    host = (urllib.parse.urlsplit(url).netloc or "").lower()
    if host not in HF_HOSTS:
        return [{"name": "direct", "url": url, "proxy": None, "ip": "", "source": {}}]
    candidates = []
    seen = set()
    for source in sorted(sources, key=lambda s: int(s.get("priority") or 999)):
        if source.get("type") != "huggingface":
            continue
        candidate = _source_url(source, url)
        if candidate in seen:
            continue
        seen.add(candidate)
        candidates.append({
            "name": str(source.get("id") or "huggingface"),
            "url": candidate,
            "proxy": source.get("proxy") or None,
            "ip": str(source.get("ip") or ""),
            "source": source,
        })
    return candidates or [{"name": "direct", "url": url, "proxy": None, "ip": "", "source": {}}]


def hf_repo_url(source: dict, repo_id: str, revision: str, path: str, repo_type: str = "model") -> str:
    """生成 Hugging Face /resolve 下载地址；镜像与官方路径相同。"""
    base = str(source.get("base_url") or "https://huggingface.co").rstrip("/")
    prefix = "datasets/" if repo_type == "dataset" else ""
    return f"{base}/{prefix}{repo_id}/resolve/{urllib.parse.quote(revision)}/{path.lstrip('/')}"


def hf_api_url(source: dict, repo_id: str, repo_type: str = "model", revision: str | None = None) -> str:
    base = str(source.get("base_url") or "https://huggingface.co").rstrip("/")
    kind = "datasets" if repo_type == "dataset" else "models"
    if revision:
        return f"{base}/api/{kind}/{repo_id}/revision/{urllib.parse.quote(revision)}"
    return f"{base}/api/{kind}/{repo_id}"


def modelscope_file_url(source: dict, repo: str, path: str, revision: str = "master") -> str:
    template = str(source.get("resolve_template") or
                   "https://modelscope.cn/models/{repo}/resolve/master/{path}")
    return template.format(repo=repo, path=path.lstrip("/"), revision=revision)