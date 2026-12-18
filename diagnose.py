"""真实下载链路诊断：先测本机到国内镜像的带宽，再实测某个 GitHub 链接的各条下载通道。

用法：
    python github_accelerator.py --diagnose https://github.com/owner/repo/releases/download/v1/file.zip
    python github_accelerator.py --diagnose <链接> --out diagnose.json

纯标准库；不启动代理、不改系统设置。目的是区分「本机宽带不够」和「镜像/线路慢」。
"""
from __future__ import annotations

import concurrent.futures
import json
import time
import urllib.request

import github_accelerator as ga
import mirrors

LOCAL_BANDWIDTH_URL = "https://mirrors.cloud.tencent.com/ubuntu/ls-lR.gz"


def local_bandwidth(max_bytes: int = 5 * 1024 * 1024, timeout: float = 15.0) -> dict:
    """从国内镜像读几 MB，估算本机到国内 CDN 的实际带宽（不走系统代理）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        LOCAL_BANDWIDTH_URL,
        headers={"Range": f"bytes=0-{max_bytes - 1}", "User-Agent": ga._DOWNLOAD_UA},
    )
    started = time.perf_counter()
    got = 0
    try:
        with opener.open(request, timeout=timeout) as resp:
            while got < max_bytes:
                chunk = resp.read(65536)
                if not chunk:
                    break
                got += len(chunk)
                if time.perf_counter() - started > 10.0:
                    break
        seconds = max(time.perf_counter() - started, 1e-3)
        return {"ok": True, "bytes": got, "seconds": round(seconds, 2),
                "MBps": round(got / seconds / 1024 / 1024, 2)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "bytes": got}


def mirror_rows(url: str) -> list[dict]:
    """实测该链接的每个下载候选（原始地址 + 镜像 + 高校镜像），返回结果列表。"""
    candidates = ga.download_candidates(url)
    if not candidates:
        return []

    def probe(item: tuple[str, str]) -> dict:
        name, link = item
        result = mirrors._probe(link, None, timeout=6.0, read_seconds=2.0)
        return {"name": name, "url": link, "ok": bool(result["ok"]),
                "speed_kbps": round(float(result["speed"] or 0.0), 1),
                "status": result.get("status"), "error": result.get("error") or ""}

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(candidates))) as pool:
        return list(pool.map(probe, candidates))


def collect(url: str) -> dict:
    return {"url": url, "local": local_bandwidth(), "mirrors": mirror_rows(url)}


def render(data: dict) -> str:
    local = data["local"]
    if local.get("ok"):
        local_text = f"{local['MBps']} MB/s（{local['bytes'] / 1024 / 1024:.1f} MB / {local['seconds']}s）"
    else:
        local_text = f"失败：{local.get('error', '未知错误')}"
    lines = [f"下载链路诊断：{data['url']}", f"本机到国内镜像：{local_text}", "", "下载通道："]
    for row in data.get("mirrors") or []:
        if row["ok"]:
            lines.append(f"  [ OK ] {row['name']:<22} {row['speed_kbps']:.1f} KB/s")
        else:
            lines.append(f"  [失败] {row['name']:<22} {row['error']}")
    if not data.get("mirrors"):
        lines.append("  没有可用下载候选（链接不是支持的 GitHub 下载地址）")
    return "\n".join(lines)


def run(url: str, out: str | None = None) -> int:
    data = collect(url)
    text = render(data)
    print(text, flush=True)
    if out:
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        print(f"\n结果已写入 {out}", flush=True)
    return 0 if data.get("mirrors") else 2