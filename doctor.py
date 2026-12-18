"""`--doctor` 自检：只读地检查这台机器上「加速器能不能正常工作」，不启动代理、不改任何设置。

检查项都是平时排障最常问的几个问题：
  端口有没有被占用 / 系统代理现在指向谁 / PAC 能不能取到 / github.com 的证书握手通不通 /
  各个加密 DNS 源在这个网络里的耗时 / 各域名族此刻解析到哪些地址、内置候选还有多少 /
  设置与日志文件在哪、有多大。

纯标准库实现。结果既打印成给人看的文本，也可以写成 JSON（`--doctor --out result.json`）交给人排查。
"""
from __future__ import annotations

import json
import os
import socket
import ssl
import sys
import time
import unicodedata

import doh
from config import (APP_NAME, APP_VERSION, DEFAULT_PORT, ENABLE_IPV6, PORT_FALLBACK_TRIES, USER_AGENT,
                    SEED_IPS, family_of)

DOCTOR_HOSTS = ("github.com", "github.githubassets.com", "raw.githubusercontent.com", "github.io")


def _item(name: str, level: str, detail: str, **data) -> dict:
    return {"name": name, "level": level, "detail": detail, "data": data}


def _listening(port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _http_get(port: int, path: str, timeout: float = 3.0) -> tuple[int, str]:
    """用最朴素的 HTTP/1.1 取一次本机页面（不走 urllib，免得受系统代理设置影响）。"""
    with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout) as sock:
        sock.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
                     .encode("ascii"))
        sock.settimeout(timeout)
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < 65536:
            chunk = sock.recv(8192)
            if not chunk:
                break
            buf += chunk
        head, _, body = buf.partition(b"\r\n\r\n")
        try:
            status = int(head.split(b" ", 2)[1])
        except (IndexError, ValueError):
            status = 0
        while len(body) < 65536:
            try:
                chunk = sock.recv(8192)
            except OSError:
                break
            if not chunk:
                break
            body += chunk
    return status, body.decode("utf-8", "replace")


def check_ports(port: int) -> dict:
    """看默认端口这一段里哪些已经被占用，以及本程序的代理是不是正在跑。"""
    busy = [p for p in range(int(port), int(port) + PORT_FALLBACK_TRIES + 1) if _listening(p)]
    if busy:
        detail = f"{busy[0]} 已被占用" + (f"（顺延段内共 {len(busy)} 个端口被占用）" if len(busy) > 1 else "")
        level = "warn" if busy[0] == int(port) else "ok"
    else:
        detail, level = f"{port}–{int(port) + PORT_FALLBACK_TRIES} 都空闲", "ok"
    return _item("本地端口", level, detail, busy=busy, default=port, tries=PORT_FALLBACK_TRIES)


def check_system_proxy(deps, port: int) -> tuple[dict, dict]:
    """读当前系统代理设置，并判断它是不是本程序写的。返回 (检查项, 原始值)。"""
    try:
        current = deps.SystemProxy._read()
    except OSError as exc:
        return _item("系统代理", "warn", f"读不到注册表：{exc}"), {}
    pac = str(current.get("AutoConfigURL") or "")
    server = str(current.get("ProxyServer") or "")
    enabled = bool(current.get("ProxyEnable"))
    ours = deps._is_our_pac(pac) or server == f"127.0.0.1:{port}"
    if ours:
        detail = f"已指向本机（{'PAC ' + pac if pac else '手动代理 ' + server}）"
    elif enabled and server:
        detail = f"未接管，当前用手动代理 {server}"
    elif pac:
        detail = f"未接管，当前用自动配置脚本 {pac}"
    else:
        detail = "未接管，当前直连"
    return _item("系统代理", "ok", detail, ours=ours,
                 **{k: current.get(k) for k in ("ProxyEnable", "ProxyServer", "AutoConfigURL")}), current


def check_pac(port: int, running: bool) -> dict:
    """能不能从本机取到 PAC 脚本，脚本里的端口是不是当前端口。"""
    if not running:
        return _item("PAC 脚本", "ok", "代理未运行，跳过")
    try:
        status, body = _http_get(port, "/proxy.pac")
    except OSError as exc:
        return _item("PAC 脚本", "fail", f"取不到 http://127.0.0.1:{port}/proxy.pac：{exc}")
    if status != 200:
        return _item("PAC 脚本", "fail", f"HTTP {status}")
    port_ok = f"PROXY 127.0.0.1:{port}" in body
    return _item("PAC 脚本", "ok" if port_ok else "fail",
                 f"HTTP 200，{len(body)} 字节，" + ("端口与当前一致" if port_ok else f"脚本里的端口不是 {port}"),
                 port_ok=port_ok)


def check_tls(host: str = "github.com", timeout: float = 6.0) -> dict:
    """直连做一次真实 TLS 握手（走系统 DNS、不经代理），顺便看证书有效期。"""
    started = time.perf_counter()
    context = ssl.create_default_context()
    try:
        with socket.create_connection((host, 443), timeout=timeout) as sock:
            with context.wrap_socket(sock, server_hostname=host) as tls:
                cert = tls.getpeercert()
    except (OSError, ssl.SSLError) as exc:
        # 直连握手不通通常正是「需要本工具」的原因（域名被干扰 / 线路被封），不是本工具的故障，
        # 所以只提示、不算失败；真要看加速后的效果，用「连接诊断」或 --selftest。
        return _item("证书握手", "warn",
                     f"{host} 直连握手失败（{type(exc).__name__}: {exc}）——通常正是需要加速的情况",
                     host=host, seconds=round(time.perf_counter() - started, 2), ok=False)
    seconds = round(time.perf_counter() - started, 2)
    not_after = str(cert.get("notAfter") or "")
    days = ""
    if not_after:
        try:
            left = (ssl.cert_time_to_seconds(not_after) - time.time()) / 86400
            days = f"，剩余 {left:.0f} 天"
        except ValueError:
            days = ""
    return _item("证书握手", "ok", f"{host} 握手成功，用时 {seconds}s，证书到期 {not_after}{days}",
                 host=host, seconds=seconds, not_after=not_after)


def check_doh() -> dict:
    """逐个源头实测加密 DNS（不读缓存），看清哪个源在这个网络里能用。"""
    rows = doh.probe_sources("github.com", USER_AGENT)
    good = [row for row in rows if not row["error"] and row["ips"]]
    if not good:
        return _item("加密 DNS", "fail", "所有源都没能返回地址（DNS over HTTPS 被阻断？）", sources=rows)
    best = good[0]
    slowest = max(good, key=lambda row: row["seconds"])
    detail = (f"{len(good)}/{len(rows)} 个源可用，最快 {best['server']} {best['seconds']}s，"
              f"最慢 {slowest['server']} {slowest['seconds']}s")
    return _item("加密 DNS", "ok", detail, sources=rows)


def check_lines() -> list[dict]:
    """各域名族此刻解析到的地址与内置候选数量（没有启动代理时，这就是线路表能做到的最好情况）。"""
    items = []
    for host in DOCTOR_HOSTS:
        ips = doh.query(host, "A", USER_AGENT)
        if ENABLE_IPV6:
            ips += doh.query(host, "AAAA", USER_AGENT)
        ips = list(dict.fromkeys(ips))
        seeds = SEED_IPS.get(family_of(host), [])
        shown = "、".join(ips[:3]) + ("…" if len(ips) > 3 else "") if ips else "（无）"
        items.append(_item(f"线路 · {host}", "ok" if ips or seeds else "warn",
                           f"解析到 {len(ips)} 个地址（{shown}），内置候选 {len(seeds)} 条",
                           host=host, resolved=ips, seeds=len(seeds)))
    return items


def check_paths(deps) -> dict:
    """设置与日志文件的位置和大小：排障时先看这几个文件。"""
    data_dir = deps.DATA_DIR
    settings = deps.SETTINGS_FILE
    log = deps.LOG_FILE
    parts = [f"目录 {data_dir}"]
    data: dict = {"data_dir": data_dir, "settings": settings, "log": log}
    try:
        with open(settings, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        data["settings_values"] = loaded if isinstance(loaded, dict) else {}
        parts.append("设置已保存")
    except (OSError, ValueError):
        parts.append("设置文件不存在（按默认值运行）")
    try:
        size = os.path.getsize(log)
        parts.append(f"日志 {size / 1024:.0f} KB")
        with open(log, "r", encoding="utf-8", errors="replace") as fh:
            tail = fh.readlines()[-1].strip() if os.path.getsize(log) else ""
        if tail:
            data["log_tail"] = tail
            parts.append(f"最后一行：{tail[:80]}")
    except OSError:
        parts.append("还没有日志文件")
    return _item("设置与日志", "ok", "；".join(parts), **data)


def collect(port: int, deps) -> list[dict]:
    """跑完所有检查，返回检查项列表（顺序即输出顺序）。"""
    runtime = _item("运行环境", "ok",
                    f"{APP_NAME} v{APP_VERSION} · Python {sys.version.split()[0]} · "
                    + ("打包运行" if getattr(sys, "frozen", False) else "源码运行"))
    items = [runtime, check_ports(port)]
    proxy_item, current = check_system_proxy(deps, port)
    running = _listening(port)
    if proxy_item["data"].get("ours") and not running:
        # 最要紧的一种坏状态：系统代理指着本程序，但代理没在跑（浏览器会连不上 GitHub）
        proxy_item = _item("系统代理", "fail",
                           f"指向本机但代理没在运行（{proxy_item['detail']}）——请启动加速器或关闭系统代理",
                           **proxy_item["data"])
    items.append(proxy_item)
    items.append(_item("代理服务", "ok" if running else "warn",
                       f"127.0.0.1:{port} 正在监听" if running else f"127.0.0.1:{port} 未监听（未开启加速）"))
    items.append(check_pac(port, running))
    items.append(check_tls())
    items.append(check_doh())
    items.extend(check_lines())
    items.append(check_paths(deps))
    return items


def _display_width(text: str) -> int:
    """中文按两格算宽度：对齐时用，否则中英混排的列会歪。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def render_text(items: list[dict]) -> str:
    """把检查项渲染成给人看的文本（一眼能看出哪一项不正常）。"""
    label = {"ok": "[ OK ]", "warn": "[注意]", "fail": "[故障]"}
    lines = [f"{APP_NAME} 自检 v{APP_VERSION}   {time.strftime('%Y-%m-%d %H:%M:%S')}", ""]
    width = max(_display_width(item["name"]) for item in items)
    for item in items:
        pad = " " * max(width - _display_width(item["name"]), 0)
        lines.append(f"{label.get(item['level'], item['level'])} {item['name']}{pad}  {item['detail']}")
    failed = [item["name"] for item in items if item["level"] == "fail"]
    lines.append("")
    lines.append("结论：" + ("发现 " + "、".join(failed) + " 需要处理" if failed else "没有发现明显问题"))
    return "\n".join(lines)


def run(port: int, deps, out: str | None = None) -> int:
    """执行自检：打印文本；给了 out 就同时写一份 JSON。全部检查通过返回 0，否则返回 1。"""
    items = collect(port or DEFAULT_PORT, deps)
    text = render_text(items)
    printed = False
    if sys.stdout:
        print(text, flush=True)
        printed = True
    if out:
        payload = {"version": APP_VERSION, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "port": port, "items": items}
        try:
            with open(out, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            if printed:
                print(f"\n结果已写入 {out}", flush=True)
        except OSError as exc:
            print(f"写结果文件失败：{exc}", flush=True)
    if not printed:
        _dialog(text, out)                 # 打包成无控制台 EXE 时没有标准输出
    return 1 if any(item["level"] == "fail" for item in items) else 0


def _dialog(text: str, out: str | None) -> None:
    """没有控制台时用弹窗显示自检结果，并复制到剪贴板。"""
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        root.clipboard_clear()
        root.clipboard_append(text)
        messagebox.showinfo(APP_NAME + " 自检",
                            text + (f"\n\n结果已写入 {out}" if out else "\n\n（已复制到剪贴板）"))
        root.destroy()
    except Exception:  # noqa: BLE001  弹窗失败也不该让自检结果丢失
        pass
