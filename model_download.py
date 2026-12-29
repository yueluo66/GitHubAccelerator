"""模型/数据集文件下载：把 Hugging Face / ModelScope 地址映射到可用镜像，并复用现有分段续传。"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request

import model_sources
import transfer

USER_AGENT = "GitHubAccelerator-ModelDownloader/1.0"


def _emit(emit, message: str) -> None:
    if emit:
        emit(("print", message))


def _safe_dest(root: str, rel: str) -> str:
    rel = (rel or "").replace("\\", "/").lstrip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
    if not parts:
        raise ValueError("文件名为空")
    return os.path.join(root, *parts)


def _read_json(url: str, proxy: str | None, token: str = "") -> dict:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(url, headers=headers)
    with opener.open(request, timeout=25.0) as response:
        return json.loads(response.read(4 * 1024 * 1024).decode("utf-8", "replace"))


def _list_hf_files(source: dict, repo_id: str, repo_type: str, revision: str) -> list[str]:
    """读取 HF 模型/数据集文件清单；revision 路径失败时退回默认 API。"""
    token = os.environ.get(str(source.get("token_env") or ""), "") if source.get("token_env") else ""
    urls = [model_sources.hf_api_url(source, repo_id, repo_type, revision),
            model_sources.hf_api_url(source, repo_id, repo_type)]
    last_error: Exception | None = None
    for url in urls:
        try:
            data = _read_json(url, source.get("proxy"), token)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            continue
        siblings = data.get("siblings") if isinstance(data, dict) else None
        if not isinstance(siblings, list):
            continue
        files = []
        for item in siblings:
            name = item.get("rfilename") if isinstance(item, dict) else item
            if name:
                files.append(str(name))
        if files:
            return files
    raise RuntimeError(f"读取 {repo_id} 文件清单失败：{last_error or 'API 没有返回 siblings'}")


def download_file(url: str, dest: str, config: dict | None = None, emit=None,
                  cancel: threading.Event | None = None) -> dict:
    """下载单个模型文件；按配置的镜像顺序尝试，全部失败才报错。"""
    cancel = cancel or threading.Event()
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    candidates = model_sources.candidate_urls(url, config)
    if not candidates:
        raise RuntimeError(f"没有可用的模型下载来源：{url}")
    last_error: Exception | None = None
    for index, candidate in enumerate(candidates):
        if cancel.is_set():
            raise transfer.DownloadCancelled()
        _emit(emit, f"模型下载尝试 {candidate['name']}：{os.path.basename(dest)}")
        peers = [{"url": peer["url"], "proxy": peer["proxy"], "ip": peer["ip"]}
                 for peer in candidates[index + 1:index + 3]]
        try:
            transfer.download_candidate(
                {"url": candidate["url"], "proxy": candidate["proxy"], "ip": candidate["ip"],
                 "peers": peers},
                dest, emit, cancel,
            )
            return candidate
        except transfer.DownloadCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            _emit(emit, f"{candidate['name']} 下载失败，尝试下一个来源：{exc}")
    raise RuntimeError(f"模型文件下载失败：{url}：{last_error}")


def download_repo(repo_id: str, out_dir: str, repo_type: str = "model", revision: str = "main",
                  config: dict | None = None, emit=None, cancel: threading.Event | None = None) -> list[str]:
    """下载 Hugging Face 模型/数据集仓库的全部文件到 out_dir/repo_id。"""
    cancel = cancel or threading.Event()
    cfg = config or model_sources.load_config()
    sources = [s for s in cfg.get("sources", [])
               if isinstance(s, dict) and s.get("enabled", True)
               and s.get("type") == "huggingface"]
    sources.sort(key=lambda s: int(s.get("priority") or 999))
    if not sources:
        raise RuntimeError("没有启用 Hugging Face 来源")
    root = _safe_dest(out_dir, repo_id)
    files: list[str] = []
    last_error: Exception | None = None
    for source in sources:
        try:
            files = _list_hf_files(source, repo_id, repo_type, revision)
            break
        except Exception as exc:  # noqa: BLE001
            last_error = exc
    if not files:
        raise RuntimeError(f"无法读取仓库文件清单：{last_error}")
    _emit(emit, f"{repo_id} 共 {len(files)} 个文件，开始下载…")
    saved: list[str] = []
    for name in files:
        if cancel.is_set():
            raise transfer.DownloadCancelled()
        dest = _safe_dest(root, name)
        if os.path.isfile(dest) and os.path.getsize(dest) > 0:
            _emit(emit, f"已存在，跳过：{name}")
            saved.append(dest)
            continue
        source = sources[0]
        url = model_sources.hf_repo_url(source, repo_id, revision, name, repo_type)
        download_file(url, dest, cfg, emit, cancel)
        saved.append(dest)
    return saved


def run_model_download(url: str, out: str, sources_path: str | None = None) -> int:
    cfg = model_sources.load_config(sources_path)
    if url.startswith("modelscope://"):
        rest = url[len("modelscope://"):]
        repo, _sep, path = rest.partition("/")
        source = next((s for s in cfg.get("sources", []) if s.get("type") == "modelscope"), {})
        url = model_sources.modelscope_file_url(source, repo, path)
    dest = out if os.path.splitext(out)[1] else os.path.join(out, os.path.basename(url.split("?")[0]))
    download_file(url, dest, cfg, lambda m: print(m[1], flush=True))
    print(f"已下载：{dest}")
    return 0


def run_model_repo(repo_id: str, out: str, repo_type: str, revision: str,
                   sources_path: str | None = None) -> int:
    cfg = model_sources.load_config(sources_path)
    files = download_repo(repo_id, out, repo_type, revision, cfg,
                          lambda m: print(m[1], flush=True))
    print(f"已下载 {len(files)} 个文件到：{out}")
    return 0