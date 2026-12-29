"""模型站访问诊断：分别测试直连与本地代理，定位 DNS/线路/代理问题。"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request

TARGETS = (
    ("HF 官方", "https://huggingface.co/"),
    ("HF 镜像", "https://hf-mirror.com/"),
    ("ModelScope", "https://modelscope.cn/"),
)


def _request(url: str, proxy: str | None, timeout: float = 8.0) -> dict:
    headers = {"User-Agent": "GitHubAccelerator-ModelCheck/1.0", "Range": "bytes=0-0"}
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(request, timeout=timeout) as response:
            return {"ok": True, "status": int(response.status), "error": ""}
    except urllib.error.HTTPError as exc:
        return {"ok": True, "status": int(exc.code), "error": ""}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": None, "error": f"{type(exc).__name__}: {exc}"}


def check(port: int | None = None) -> list[dict]:
    """返回每个目标的 DNS、直连、经本地代理三组结果。"""
    rows = []
    proxy = f"http://127.0.0.1:{int(port)}" if port else None
    for name, url in TARGETS:
        host = urllib.parse.urlsplit(url).netloc
        try:
            addresses = sorted({item[4][0] for item in socket.getaddrinfo(host, 443)})
        except OSError as exc:
            addresses = []
            dns_error = f"{type(exc).__name__}: {exc}"
        else:
            dns_error = ""
        rows.append({
            "name": name,
            "url": url,
            "dns": addresses[:4],
            "dns_error": dns_error,
            "direct": _request(url, None),
            "proxy": _request(url, proxy) if proxy else None,
        })
    return rows


def render(rows: list[dict]) -> str:
    lines = ["模型站访问诊断："]
    for row in rows:
        direct = row["direct"]
        via = row["proxy"]
        direct_text = (f"HTTP {direct['status']}" if direct["ok"]
                       else direct["error"] or "失败")
        proxy_text = ("未测试" if via is None else
                      (f"HTTP {via['status']}" if via["ok"] else via["error"] or "失败"))
        lines.append(
            f"  {row['name']:<10} DNS={','.join(row['dns']) or row['dns_error'] or '无'}\n"
            f"              直连：{direct_text}\n"
            f"              本地代理：{proxy_text}"
        )
    lines.append("")
    lines.append("判断：直连成功而本地代理失败 → 代理规则/线路问题；两者都失败 → DNS/网络问题；"
                 "HF 官方失败而 HF 镜像成功 → 使用镜像或设置 HF_ENDPOINT。")
    return "\n".join(lines)


def run(port: int | None = None, out: str | None = None) -> int:
    rows = check(port)
    print(render(rows), flush=True)
    if out:
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(rows, fh, ensure_ascii=False, indent=2)
        print(f"结果已写入 {out}", flush=True)
    return 0