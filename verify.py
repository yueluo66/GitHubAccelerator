"""下载结果的校验与组装：SHA256 计算、分卷合并、按仓库 SHA256SUMS 核对。

v2.5.0 从 downloader_ui.py 拆出来。这里的函数都只依赖标准库和 transfer._open，
所以可以脱离界面单独调用、单独测试。
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import urllib.parse

from transfer import _drop_file, _open



def _sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _merge_volumes(paths: list[str], dest: str, emit) -> None:
    """把分卷按顺序拼成成品：先写 .merging，整块写完再改名，中途失败不留半成品。"""
    merged = dest + ".merging"
    try:
        with open(merged, "wb") as out:
            for path in paths:
                with open(path, "rb") as fh:
                    shutil.copyfileobj(fh, out, 4 * 1024 * 1024)
        os.replace(merged, dest)
    except BaseException:
        _drop_file(merged)
        raise
    emit(("print", f"分卷已合并为 {os.path.basename(dest)}（各分卷保留，确认无误后可手动删除）"))


def _parse_sha256sums(text: str) -> dict[str, str]:
    """解析 SHA256SUMS：每行「<64 位十六进制> [*]<文件名>」。"""
    sums: dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split()
        if len(fields) < 2:
            continue
        digest = fields[0].lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            continue
        sums[os.path.basename(fields[-1].lstrip("*"))] = digest
    return sums


_sums_cache: dict[str, dict[str, str]] = {}


def _fetch_sums(repo: str, ref: str, port: int, names: tuple[str, ...],
                cache_suffix: str) -> dict[str, str]:
    if not repo:
        return {}
    ref = ref or "HEAD"
    key = f"{repo}@{ref}{cache_suffix}"
    if key in _sums_cache:
        return _sums_cache[key]
    proxy = f"http://127.0.0.1:{port}"
    sums: dict[str, str] = {}
    for name in names:
        try:
            url = f"https://raw.githubusercontent.com/{repo}/{urllib.parse.quote(ref)}/{name}"
            with _open(url, proxy, timeout=8.0) as resp:
                if resp.status < 400:
                    sums = _parse_sha256sums(resp.read(262144).decode("utf-8", "replace"))
                    if sums:
                        break
        except Exception:  # noqa: BLE001
            continue
    _sums_cache[key] = sums
    return sums


def fetch_sha256sums(repo: str, ref: str, port: int) -> dict[str, str]:
    """从仓库根目录取 SHA256SUMS.txt / SHA256SUMS（很多项目把校验和放这里，分卷合并后正好核对）。"""
    return _fetch_sums(repo, ref, port, ("SHA256SUMS.txt", "SHA256SUMS"), "")


def fetch_parts_sha256sums(repo: str, ref: str, port: int) -> dict[str, str]:
    """取分卷各自的摘要 SHA256SUMS.parts.txt（ComfyUI 镜像等发布约定），用于坏卷定位。"""
    return _fetch_sums(repo, ref, port, ("SHA256SUMS.parts.txt", "SHA256SUMS.parts"), "|parts")


def part_mismatches(files: list[tuple[str, str]], sums: dict[str, str]) -> list[str]:
    """逐卷核对；files 是 (本地路径, 发布文件名)，返回摘要不符的文件名（没收录的卷跳过）。"""
    bad: list[str] = []
    for path, name in files:
        expected = sums.get(os.path.basename(name))
        if not expected:
            continue
        if _sha256_of(path).lower() != expected.lower():
            bad.append(os.path.basename(name))
    return bad


def verify_against_sums(path: str, sums: dict[str, str], emit) -> str:
    """按 SHA256SUMS 核对成品；不符就删文件报错，没收录则返回空串（不算失败）。"""
    expected = sums.get(os.path.basename(path))
    if not expected:
        return ""
    actual = _sha256_of(path)
    if actual.lower() != expected:
        _drop_file(path)
        raise RuntimeError(f"SHA256SUMS 校验失败（期望 {expected[:12]}…，实际 {actual[:12]}…），已删除该文件")
    emit(("print", f"{os.path.basename(path)} 已通过仓库 SHA256SUMS 校验"))
    return actual
