"""自动更新：检查 GitHub Releases、校验 SHA256、下载并静默安装。

流程：
  1. check_latest() 读 api.github.com 的 releases/latest，拿到版本号、更新说明和资产列表；
  2. pick_asset() 选出安装包（优先 Setup，其次便携版 EXE）；
  3. download_asset() 流式下载到 %TEMP%\\GitHubAcceleratorUpdate，校验大小与 SHA256；
  4. apply_update() 写一个 PowerShell 引导脚本：等当前进程退出 → 静默安装（或替换便携 EXE）→ 重新启动。

只依赖标准库；本模块不做任何 GUI 调用，界面与 CLI 各自决定怎么呈现。
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from config import APP_ID, APP_VERSION, UPDATE_API, UPDATE_REPO, USER_AGENT

UPDATE_DIR_NAME = "GitHubAcceleratorUpdate"
CHUNK_BYTES = 64 * 1024
SETUP_PATTERN = re.compile(r"^GitHubAccelerator-Setup-.*\.exe$", re.I)


class UpdateError(RuntimeError):
    """检查 / 下载 / 校验 / 安装更新过程中的可预期失败。"""


class UpdateCancelled(UpdateError):
    """用户取消了下载。"""


# ---------- 版本比较

def parse_version(text: str) -> tuple[int, ...]:
    """把 'v3.5.1' / '3.5.1-rc1' 变成可比较的数字元组 (3, 5, 1)。

    只取开头的「数字.数字…」段；预发布后缀（-rc1、+build）里的数字不参与比较。
    """
    m = re.match(r"\D*(\d+(?:\.\d+)*)", str(text or "").strip())
    if not m:
        return (0,)
    return tuple(int(p) for p in m.group(1).split("."))


def normalize_tag(tag: str) -> str:
    return str(tag or "").strip().lstrip("vV")


def is_newer(latest: str, current: str = APP_VERSION) -> bool:
    """latest 是否严格高于 current（逐段比较，短的一方补 0）。"""
    a, b = parse_version(latest), parse_version(current)
    width = max(len(a), len(b))
    a = a + (0,) * (width - len(a))
    b = b + (0,) * (width - len(b))
    return a > b


# ---------- 网络

def _opener(proxy: str | None):
    """显式指定代理；proxy 为 None 时走默认 opener（读取 HTTP(S)_PROXY 环境变量，没有就直连）。"""
    if proxy:
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        return urllib.request.build_opener(handler)
    return urllib.request.build_opener()


ATOM_NS = {"a": "http://www.w3.org/2005/Atom"}


def _check_latest_atom(repo: str, proxy: str | None, timeout: float,
                       atom_url: str | None = None) -> dict:
    """API 限流（403/429）时的退路：读 https://github.com/<repo>/releases.atom。

    Atom 只给最新一条 Release 的标题/链接/时间；资产按约定命名拼出下载地址
    （GitHubAccelerator-Setup-<版本>.exe / GitHubAccelerator.exe / SHA256SUMS.txt），
    size 未知记为 0，SHA256 由 SHA256SUMS.txt 兜底校验。
    """
    url = atom_url or f"https://github.com/{repo}/releases.atom"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/atom+xml"})
    try:
        with _opener(proxy).open(req, timeout=timeout) as resp:
            data = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        raise UpdateError(f"查询更新失败：{exc}") from exc
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise UpdateError(f"解析 releases.atom 失败：{exc}") from exc
    entry = root.find("a:entry", ATOM_NS)
    if entry is None:
        raise UpdateError("没有找到任何 Release")
    tag = (entry.findtext("a:title", default="", namespaces=ATOM_NS) or "").strip()
    if not tag:
        raise UpdateError("Release 标题为空")
    link = entry.find("a:link", ATOM_NS)
    html_url = link.get("href", "") if link is not None else ""
    content = entry.findtext("a:content", default="", namespaces=ATOM_NS) or ""
    version = normalize_tag(tag)
    base = f"https://github.com/{repo}/releases/download/{tag}/"
    assets = [{"name": name, "url": base + name, "size": 0, "digest": ""}
              for name in (f"GitHubAccelerator-Setup-{version}.exe",
                           "GitHubAccelerator.exe", "SHA256SUMS.txt")]
    return {
        "version": version,
        "tag": tag,
        "name": tag,
        "notes": re.sub(r"<[^>]+>", "", content)[:4000],
        "html_url": html_url,
        "published_at": entry.findtext("a:updated", default="", namespaces=ATOM_NS),
        "assets": assets,
    }


def check_latest(repo: str | None = None, proxy: str | None = None,
                 timeout: float =12.0, api_url: str | None = None) -> dict:
    """查询最新 Release。失败抛 UpdateError，不吞异常。

    api_url 可覆盖默认的 GitHub API 地址（测试用本地 HTTP 服务）。
    """
    repo = (repo or UPDATE_REPO or "").strip().strip("/")
    if not repo or "/" not in repo:
        raise UpdateError("未配置更新仓库（config.py 的 UPDATE_REPO）")
    url = api_url or UPDATE_API.format(repo=repo)
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    })
    try:
        with _opener(proxy).open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429) and api_url is None:
            # 共享出口 IP 很容易把未认证的 60 次/小时配额打满；退回 releases.atom（不限流）
            return _check_latest_atom(repo, proxy, timeout)
        raise UpdateError(f"查询更新失败：HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise UpdateError(f"查询更新失败：{exc}") from exc

    assets = []
    for item in data.get("assets") or []:
        assets.append({
            "name": str(item.get("name") or ""),
            "url": str(item.get("browser_download_url") or ""),
            "size": int(item.get("size") or 0),
            "digest": str(item.get("digest") or ""),
        })
    tag = str(data.get("tag_name") or "")
    return {
        "version": normalize_tag(tag),
        "tag": tag,
        "name": str(data.get("name") or ""),
        "notes": str(data.get("body") or ""),
        "html_url": str(data.get("html_url") or ""),
        "published_at": str(data.get("published_at") or ""),
        "assets": assets,
    }


def pick_asset(release: dict, prefer: str = "setup") -> dict | None:
    """从资产列表里挑安装包：prefer='setup' 先找 Setup-*.exe，找不到退回便携 EXE。"""
    assets = release.get("assets") or []
    setup = next((a for a in assets if SETUP_PATTERN.match(a.get("name", ""))), None)
    portable = next((a for a in assets
                     if a.get("name", "").lower() == f"{APP_ID}.exe".lower()), None)
    if prefer == "portable":
        return portable or setup
    return setup or portable


# ---------- 校验

def parse_sha256sums(text: str) -> dict[str, str]:
    """解析 'sha256sum' 格式：'<64位hex>  <文件名>'，兼容 '*' 前缀。"""
    result: dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts[0].strip().lower(), parts[1].strip().lstrip("*")
        if re.fullmatch(r"[0-9a-f]{64}", digest):
            result[name] = digest
    return result


def sha256_file(path: str, cancel=None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            if cancel is not None and cancel.is_set():
                raise UpdateCancelled("已取消")
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def verify_sha256(path: str, expected: str, cancel=None) -> bool:
    expected = (expected or "").strip().lower()
    if expected.startswith("sha256:"):
        expected = expected.split(":", 1)[1]
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        return False
    return sha256_file(path, cancel=cancel) == expected


def _release_digest(asset: dict) -> str:
    digest = (asset.get("digest") or "").strip().lower()
    return digest.split(":", 1)[1] if digest.startswith("sha256:") else ""


# ---------- 下载

def update_dir() -> str:
    return os.path.join(tempfile.gettempdir(), UPDATE_DIR_NAME)


def download_asset(asset: dict, dest_dir: str | None = None, proxy: str | None = None,
                   progress=None, cancel=None, timeout: float = 30.0) -> str:
    """下载单个资产到 dest_dir，校验大小与 SHA256（资产自带 digest 时）。返回本地路径。"""
    name = os.path.basename(asset.get("name") or "")
    if not name or not asset.get("url"):
        raise UpdateError("更新资产缺少文件名或下载地址")
    dest_dir = dest_dir or update_dir()
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, name)
    part = dest + ".part"
    req = urllib.request.Request(asset["url"], headers={"User-Agent": USER_AGENT})
    total = int(asset.get("size") or 0)
    done = 0
    try:
        with _opener(proxy).open(req, timeout=timeout) as resp, open(part, "wb") as fh:
            total = int(resp.headers.get("Content-Length") or total or 0)
            while True:
                if cancel is not None and cancel.is_set():
                    raise UpdateCancelled("已取消")
                chunk = resp.read(CHUNK_BYTES)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if progress is not None:
                    progress(done, total)
    except UpdateError:
        _silent_remove(part)
        raise
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        _silent_remove(part)
        raise UpdateError(f"下载更新失败：{exc}") from exc

    if total and done != total:
        _silent_remove(part)
        raise UpdateError(f"下载不完整：{done}/{total} 字节")
    expected = _release_digest(asset)
    if expected and not verify_sha256(part, expected, cancel=cancel):
        _silent_remove(part)
        raise UpdateError("更新包 SHA256 校验失败，已丢弃")
    os.replace(part, dest)
    return dest


def _silent_remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def fetch_sha256sums(release: dict, proxy: str | None = None) -> dict[str, str]:
    """Release 里带 SHA256SUMS.txt 时下载并解析；没有就返回空表。"""
    asset = next((a for a in release.get("assets") or []
                  if a.get("name", "").upper() == "SHA256SUMS.TXT"), None)
    if not asset:
        return {}
    req = urllib.request.Request(asset["url"], headers={"User-Agent": USER_AGENT})
    try:
        with _opener(proxy).open(req, timeout=15.0) as resp:
            return parse_sha256sums(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, OSError) as exc:
        raise UpdateError(f"下载 SHA256SUMS 失败：{exc}") from exc


# ---------- 安装

def is_installed(exe_path: str) -> bool:
    """当前 EXE 是否位于安装目录（而不是从 dist / 任意目录跑的便携版）。"""
    local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    install_dir = os.path.abspath(os.path.join(local, "Programs", APP_ID)).lower()
    return os.path.abspath(exe_path).lower().startswith(install_dir + os.sep)


def ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def build_apply_script(kind: str, pid: int, target_exe: str,
                       installer: str = "", install_dir: str = "") -> str:
    """生成等待当前进程退出 → 安装/替换 → 重新启动的 PowerShell 脚本。"""
    lines = [
        "$ErrorActionPreference = 'SilentlyContinue'",
        f"$pid_to_wait = {int(pid)}",
        "$deadline = (Get-Date).AddSeconds(90)",
        "while ((Get-Date) -lt $deadline) {",
        "  if (-not (Get-Process -Id $pid_to_wait -ErrorAction SilentlyContinue)) { break }",
        "  Start-Sleep -Milliseconds 300",
        "}",
        "Start-Sleep -Milliseconds 500",
    ]
    if kind == "installer":
        args = ["--silent"]
        if install_dir:
            args += ["--dir", install_dir]
        args += ["--run"]
        arg_list = ", ".join(ps_quote(a) for a in args)
        lines.append(f"Start-Process -FilePath {ps_quote(installer)} "
                     f"-ArgumentList @({arg_list}) -WindowStyle Hidden")
    else:
        lines.append(f"Copy-Item -LiteralPath {ps_quote(installer)} "
                     f"-Destination {ps_quote(target_exe)} -Force")
        lines.append(f"Start-Process -FilePath {ps_quote(target_exe)}")
    return "\r\n".join(lines) + "\r\n"


def apply_update(new_file: str, target_exe: str, pid: int | None = None,
                 install_dir: str | None = None) -> str:
    """启动后台引导脚本，等本进程退出后完成安装/替换并重启。返回脚本路径。

    new_file 是下载好的 Setup-*.exe（安装版）或 GitHubAccelerator.exe（便携版）。
    """
    pid = os.getpid() if pid is None else pid
    target_exe = os.path.abspath(target_exe)
    if not os.path.isfile(new_file):
        raise UpdateError(f"更新文件不存在：{new_file}")
    if SETUP_PATTERN.match(os.path.basename(new_file)):
        kind = "installer"
        if install_dir is None:
            install_dir = os.path.dirname(target_exe) if is_installed(target_exe) else ""
    else:
        kind = "portable"
    script = build_apply_script(kind, pid, target_exe,
                                installer=os.path.abspath(new_file),
                                install_dir=install_dir or "")
    script_path = os.path.join(update_dir(), f"apply-{int(time.time())}.ps1")
    os.makedirs(os.path.dirname(script_path), exist_ok=True)
    with open(script_path, "w", encoding="utf-8-sig") as fh:
        fh.write(script)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", script_path],
        creationflags=flags, close_fds=True)
    return script_path


def current_exe() -> str:
    """当前运行的 EXE 路径（打包后是 sys.executable，源码运行时是主脚本）。"""
    return os.path.abspath(sys.executable if getattr(sys, "frozen", False)
                           else os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                             "github_accelerator.py"))


# ---------- 设置辅助

def should_auto_check(settings: dict, now: float | None = None,
                      interval: float | None = None) -> bool:
    """启动时是否该自动检查：开关开着、距上次检查超过间隔。"""
    from config import UPDATE_CHECK_INTERVAL
    if not settings.get("auto_check_update", True):
        return False
    if not (settings.get("update_repo") or UPDATE_REPO):
        return False
    now = time.time() if now is None else now
    interval = UPDATE_CHECK_INTERVAL if interval is None else interval
    try:
        last = float(settings.get("last_update_check") or 0)
    except (TypeError, ValueError):
        last = 0.0
    return now - last >= interval
