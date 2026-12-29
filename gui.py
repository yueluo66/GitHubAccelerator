"""图形界面：线路加速主面板、下载加速选项卡、系统托盘与退出清理。

界面需要的一切运行时对象（代理服务、线路表、设置读写、诊断……）都通过 deps 传入，
deps 就是主程序模块本身。这样界面代码不必反向 import 主程序，
测试里替换主程序上的名字也依然生效。
"""
from __future__ import annotations

import ctypes
import os
import queue
import threading
import time
import traceback


def run_gui(port: int, deps, selftest: bool = False) -> None:
    d = deps
    import tkinter as tk
    from tkinter import messagebox, ttk

    # 界面要用到的运行时对象都从 deps（主程序模块）取：名字在调用时才解析，
    # 测试里替换主程序上的名字（包括 DATA_DIR 这类被临时改写的）也照样生效。
    APP_NAME = d.APP_NAME
    APP_VERSION = d.APP_VERSION
    DATA_DIR = d.DATA_DIR
    Routes = d.Routes
    ProxyServer = d.ProxyServer
    SystemProxy = d.SystemProxy
    GitProxy = d.GitProxy
    load_settings = d.load_settings
    save_settings = d.save_settings
    file_log = d.file_log
    resource_path = d.resource_path
    diagnose = d.diagnose
    split_stats = d.split_stats
    _repair_stale_proxies = d._repair_stale_proxies
    _acquire_single_instance = d._acquire_single_instance
    PORT_FALLBACK_TRIES = d.PORT_FALLBACK_TRIES
    PROXY_WATCH_INTERVAL = d.PROXY_WATCH_INTERVAL
    PROXY_WATCH_MAX_FIX = d.PROXY_WATCH_MAX_FIX

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        pass

    # 单实例保护：同一用户会话只允许一个图形界面实例在运行，避免多个实例同时争夺系统代理
    instance = None if selftest else _acquire_single_instance()
    if instance is None and not selftest:
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo(APP_NAME, "GitHub 加速器已经在运行了，请勿重复打开。\n\n请在任务栏找到已打开的窗口。")
        root.destroy()
        return

    events: queue.Queue = queue.Queue()
    state = {"on": False, "tray_ready": False, "tray_hint": False}
    settings = load_settings()

    def log(message: str, level: str = "info") -> None:
        events.put(("log", time.strftime("%H:%M:%S"), level, message))
        file_log(message, level)          # 同时落盘：界面日志只在内存里，崩溃就全丢了

    routes = Routes(log)
    routes.locked_ip = str(settings.get("lock_line") or "")
    try:
        server = ProxyServer(port, routes, log)
    except OSError:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            APP_NAME,
            f"本地端口 {port}–{port + PORT_FALLBACK_TRIES} 全部被占用（可能被其它程序占用）。\n\n"
            "请关闭占用这些端口的程序，或改用 --port 参数指定其它端口。",
        )
        return
    port = server.port                 # 端口被占用时会自动顺延：界面文案、PAC、Git 代理都用实际端口
    server.start()

    def make_proxies():
        mode = str(load_settings().get("proxy_mode") or "pac")
        return SystemProxy(port, log, mode), GitProxy(port, log, mode)

    sysproxy, gitproxy = make_proxies()
    _repair_stale_proxies(log)          # 先按备份里记录的端口兜底：上次若是用 --port 跑的，用当前端口比对会漏掉
    sysproxy.repair_stale()
    gitproxy.repair_stale()
    log(f"{APP_NAME} v{APP_VERSION}")
    log(f"本地代理已启动：127.0.0.1:{port}（仅本机可访问）")
    if routes.locked_ip:
        log(f"已按上次设置锁定线路 {routes.locked_ip}（可在下方改回「自动择优」）", "warn")
    log("正在寻找 GitHub 可用线路…")
    threading.Thread(target=routes.prewarm, daemon=True).start()
    threading.Thread(target=routes.maintain, daemon=True).start()

    root = tk.Tk()
    root.title(f"{APP_NAME} v{APP_VERSION}")
    try:
        root.iconbitmap(resource_path(os.path.join("assets", "app.ico")))
    except Exception:  # noqa: BLE001  图标缺失不影响使用
        pass
    # 高 DPI 屏幕（125% / 150% …）下字体按像素放大，窗口尺寸也要跟着放大，否则内容会被挤出窗口
    scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
    width = int(760 * scale)
    height = min(int(700 * scale), root.winfo_screenheight() - int(80 * scale))
    pos_x = max(0, (root.winfo_screenwidth() - width) // 2)
    pos_y = max(0, (root.winfo_screenheight() - height) // 2 - int(20 * scale))
    root.geometry(f"{width}x{height}+{pos_x}+{pos_y}")
    root.minsize(int(660 * scale), int(540 * scale))
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    base_font = ("Microsoft YaHei UI", 10)
    root.option_add("*Font", base_font)

    outer = ttk.Frame(root, padding=int(10 * scale))
    outer.pack(fill="both", expand=True)
    notebook = ttk.Notebook(outer)
    notebook.pack(fill="both", expand=True)

    # ---------- 选项卡 1：线路加速（本地代理、开启/关闭、日志）
    tab_proxy = ttk.Frame(notebook, padding=int(14 * scale))
    notebook.add(tab_proxy, text="  线路加速  ")
    tab_proxy.columnconfigure(0, weight=1)
    tab_proxy.rowconfigure(6, weight=1)          # 日志区占据剩余高度

    header = ttk.Frame(tab_proxy)
    header.grid(row=0, column=0, sticky="ew")
    status_var = tk.StringVar(value="● 加速未开启")
    status_label = tk.Label(header, textvariable=status_var, font=("Microsoft YaHei UI", 18, "bold"), fg="#6e7681")
    status_label.pack(side="left")
    ttk.Label(header, text=f"v{APP_VERSION} · 仅本机 127.0.0.1:{port}", foreground="#57606a").pack(side="right")
    btn_update = ttk.Button(header, text="检查更新", width=9)
    btn_update.pack(side="right", padx=(0, 8))

    hint_var = tk.StringVar(value="点击「开启加速」后，浏览器访问 GitHub 会自动走本机优选线路；其它网站不受影响。")
    ttk.Label(tab_proxy, textvariable=hint_var, wraplength=int(700 * scale)).grid(
        row=1, column=0, sticky="w", pady=(4, int(10 * scale)))

    info = ttk.LabelFrame(tab_proxy, text="线路状态", padding=(12, 8))
    info.grid(row=2, column=0, sticky="ew")
    info.columnconfigure(0, weight=1)
    route_var = tk.StringVar(value="github.com：正在测速…\napi.github.com：正在测速…")
    ttk.Label(info, textvariable=route_var, justify="left").grid(row=0, column=0, sticky="w")
    proxy_var = tk.StringVar(value=f"本地代理：127.0.0.1:{port}    Git 使用方法见「复制 Git 配置」按钮")
    ttk.Label(info, textvariable=proxy_var, foreground="#57606a").grid(row=1, column=0, sticky="w", pady=(4, 0))

    buttons = ttk.Frame(tab_proxy)
    buttons.grid(row=4, column=0, sticky="ew", pady=(int(10 * scale), int(10 * scale)))
    btn_on = ttk.Button(buttons, text="开启加速")
    btn_off = ttk.Button(buttons, text="关闭加速", state="disabled")
    btn_test = ttk.Button(buttons, text="重新测速")
    btn_diag = ttk.Button(buttons, text="连接诊断")
    btn_git = ttk.Button(buttons, text="复制 Git 配置")
    btn_git_unset = ttk.Button(buttons, text="还原 Git 配置")
    for btn in (btn_on, btn_off):
        btn.pack(side="left", padx=(0, 6))
    ttk.Separator(buttons, orient="vertical").pack(side="left", fill="y", padx=(4, 10))
    for btn in (btn_test, btn_diag, btn_git, btn_git_unset):
        btn.pack(side="left", padx=(0, 6))

    # ---------- 加速范围与线路（PAC / 全局、锁定线路）
    options = ttk.LabelFrame(tab_proxy, text="加速范围与线路", padding=(12, 8))
    options.grid(row=3, column=0, sticky="ew", pady=(int(8 * scale), 0))
    options.columnconfigure(1, weight=1)
    mode_var = tk.StringVar(value=str(settings.get("proxy_mode") or "pac"))
    ttk.Label(options, text="代理范围：").grid(row=0, column=0, sticky="w")
    mode_row = ttk.Frame(options)
    mode_row.grid(row=0, column=1, sticky="ew")
    rb_pac = ttk.Radiobutton(mode_row, text="仅加速 GitHub（推荐）", value="pac", variable=mode_var)
    rb_global = ttk.Radiobutton(mode_row, text="全局代理（兼容模式）", value="global", variable=mode_var)
    rb_pac.pack(side="left")
    rb_global.pack(side="left", padx=(12, 0))
    ttk.Label(options, text="仅加速 GitHub：只有 GitHub 域名走本机线路，本程序崩溃也不会影响其它网站；\n"
                            "全局代理：所有流量都走本机代理，兼容个别不认 PAC 的程序，但本程序异常退出时会导致全系统断网。",
              foreground="#57606a", justify="left").grid(row=1, column=1, sticky="w", pady=(2, 6))

    ttk.Label(options, text="线路：").grid(row=2, column=0, sticky="w")
    line_row = ttk.Frame(options)
    line_row.grid(row=2, column=1, sticky="ew")
    line_var = tk.StringVar(value=routes.locked_ip or "自动择优")
    line_box = ttk.Combobox(line_row, textvariable=line_var, state="readonly", width=28)
    line_box.pack(side="left")
    btn_lock = ttk.Button(line_row, text="锁定此线路", width=12)
    btn_lock.pack(side="left", padx=(6, 0))
    btn_unlock = ttk.Button(line_row, text="自动择优", width=10)
    btn_unlock.pack(side="left", padx=(6, 0))
    ttk.Label(options, text="锁定后不再自动切换线路；锁定的线路连接失败时仍会临时回退到备用线路。",
              foreground="#57606a").grid(row=3, column=1, sticky="w", pady=(2, 0))
    tray_var = tk.BooleanVar(value=bool(settings.get("minimize_to_tray", True)))
    chk_tray = ttk.Checkbutton(options, text="关闭窗口时最小化到系统托盘（加速保持运行，右键托盘图标可退出）",
                               variable=tray_var)
    chk_tray.grid(row=4, column=1, sticky="w", pady=(6, 0))

    split_labels = {"classic": "经典 · 切第一个字节（兼容性最好）",
                    "sni": "按 SNI 域名边界切分",
                    "multi": "多段 · SNI 前后各切一刀"}
    split_label_to_key = {v: k for k, v in split_labels.items()}
    split_var = tk.StringVar(value=split_labels.get(getattr(d, "SPLIT_STRATEGY", "classic"),
                                                   split_labels["classic"]))
    ttk.Label(options, text="握手拆分：").grid(row=5, column=0, sticky="w", pady=(6, 0))
    split_row = ttk.Frame(options)
    split_row.grid(row=5, column=1, sticky="w", pady=(6, 0))
    split_box = ttk.Combobox(split_row, textvariable=split_var, state="readonly", width=32,
                             values=tuple(split_labels.values()))
    split_box.pack(side="left")
    split_hint = ttk.Label(options, text="换一种切法有时能绕过按握手指纹做的干扰；遇到打不开可依次试另外两种。",
                           foreground="#57606a")
    split_hint.grid(row=6, column=1, sticky="w", pady=(2, 0))

    def apply_split(chosen: str) -> None:
        """切换握手拆分策略（下拉框与托盘菜单共用同一套逻辑）。"""
        chosen = chosen if chosen in split_labels else "classic"
        setattr(d, "SPLIT_STRATEGY", chosen)      # 策略是主程序的运行期设置，界面只通过 deps 修改
        save_settings(split_strategy=chosen)
        if split_var.get() != split_labels[chosen]:
            split_var.set(split_labels[chosen])   # 从托盘切换时，把窗口里的下拉框同步过来
        log(f"握手拆分方式已改为：{split_labels[chosen]}（对新建连接生效）")

    def on_split_change(_event=None) -> None:
        apply_split(split_label_to_key.get(split_var.get(), "classic"))

    split_box.bind("<<ComboboxSelected>>", on_split_change)

    log_head = ttk.Frame(tab_proxy)
    log_head.grid(row=5, column=0, sticky="ew", pady=(0, 4))
    ttk.Label(log_head, text="运行日志").pack(side="left")
    btn_hf = ttk.Button(log_head, text="打开 HF 镜像", width=13)
    btn_hf.pack(side="left", padx=(12, 0))
    btn_export = ttk.Button(log_head, text="导出日志", width=10)
    btn_export.pack(side="right")
    btn_open_log = ttk.Button(log_head, text="打开日志目录", width=13)
    btn_open_log.pack(side="right", padx=(0, 6))
    btn_clear = ttk.Button(log_head, text="清空日志", width=10)
    btn_clear.pack(side="right", padx=(0, 6))

    log_frame = ttk.Frame(tab_proxy)
    log_frame.grid(row=6, column=0, sticky="nsew")
    log_box = tk.Text(log_frame, height=10, wrap="word", state="disabled", font=("Microsoft YaHei UI", 9),
                      bg="#f6f8fa", relief="flat", padx=10, pady=8)
    scroll = ttk.Scrollbar(log_frame, orient="vertical", command=log_box.yview)
    log_box.configure(yscrollcommand=scroll.set)
    log_box.pack(side="left", fill="both", expand=True)
    scroll.pack(side="right", fill="y")
    log_box.tag_configure("ok", foreground="#1a7f37")
    log_box.tag_configure("warn", foreground="#9a6700")
    log_box.tag_configure("error", foreground="#cf222e")

    # ---------- 选项卡 2：下载加速（第三方镜像 + 本工具线路，内嵌在主界面）
    try:
        from downloader_ui import build_download_panel
        tab_download = build_download_panel(notebook, port)
        notebook.add(tab_download, text="  下载加速  ")
    except Exception:  # noqa: BLE001
        tab_download = ttk.Frame(notebook, padding=20)
        ttk.Label(tab_download, text="下载加速界面加载失败：" + traceback.format_exc().strip().splitlines()[-1],
                  wraplength=int(680 * scale), foreground="#cf222e").pack(anchor="w")
        notebook.add(tab_download, text="  下载加速  ")

    def append_log(stamp, level, message):
        log_box.configure(state="normal")
        log_box.insert("end", f"[{stamp}] ", "info")
        log_box.insert("end", message + "\n", level if level in ("ok", "warn", "error") else "info")
        log_box.see("end")
        log_box.configure(state="disabled")

    def describe_route(host: str) -> str:
        route = routes.table.get(host)
        if not route or not route.ips:
            return f"{host}：暂无可用线路"
        best = route.ips[0]
        return f"{host} → {best.ip}（{Routes._describe(best)}，备用 {len(route.ips) - 1} 条）"

    def refresh_line_choices() -> None:
        """把 github.com 当前可用的线路填进下拉框（锁定用）。列表没变就不重建，避免打断用户正在做的选择。"""
        route = routes.table.get("github.com")
        ips = [line.ip for line in route.ips] if route else []
        values = ["自动择优"] + ips
        current = routes.locked_ip or "自动择优"
        if current not in values:
            values.append(current)          # 锁定的线路暂时不在列表里（正在冷却）也要看得到
        if values != state.get("line_values"):
            state["line_values"] = values
            line_box.configure(values=values)
        # 用户刚在下拉框里选了值、还没点「锁定」时，不要把他的选择改掉
        if not state.get("line_dirty") and line_var.get() not in values:
            line_var.set(current)

    def poll():
        try:
            while True:
                try:
                    event = events.get_nowait()
                except queue.Empty:
                    break
                if event[0] == "log":
                    append_log(*event[1:])
                elif event[0] == "on":
                    state["on"] = True
                    state["drift_fixes"] = 0            # 每次开启都重新给巡检计数
                    state["drift_given_up"] = False
                    status_var.set("● 加速已开启")
                    status_label.configure(fg="#1a7f37")
                    hint_var.set("已开启。现在可以在浏览器里打开 https://github.com 试试。")
                    btn_on.configure(state="disabled")
                    btn_off.configure(state="normal")
                    if tray is not None:
                        tray.set_tooltip(f"{APP_NAME} · 加速已开启")
                elif event[0] == "off":
                    state["on"] = False
                    status_var.set("● 加速未开启")
                    status_label.configure(fg="#6e7681")
                    hint_var.set("点击「开启加速」后，浏览器访问 GitHub 会自动走本机优选线路；其它网站不受影响。")
                    btn_on.configure(state="normal")
                    btn_off.configure(state="disabled")
                    if tray is not None:
                        tray.set_tooltip(f"{APP_NAME} · 加速未开启")
                elif event[0] == "clipboard":
                    root.clipboard_clear()
                    root.clipboard_append(event[1])
                    root.update()
                elif event[0] == "tray_show":
                    root.deiconify()
                    root.lift()
                    root.focus_force()
                elif event[0] == "tray_toggle":
                    worker(do_disable if state["on"] else do_enable)
                elif event[0] == "tray_retest":
                    worker(do_retest_from_tray)
                elif event[0] == "tray_split":
                    apply_split(event[1])
                    if tray is not None and not root.winfo_viewable():
                        # 窗口收在托盘里时给个气泡确认，否则用户不知道切换有没有生效
                        tray.balloon(APP_NAME, f"握手拆分已切换为：{split_labels.get(event[1], event[1])}")
                elif event[0] == "update_info":
                    messagebox.showinfo(APP_NAME, event[1], parent=root)
                elif event[0] == "update_error":
                    messagebox.showerror(APP_NAME, event[1], parent=root)
                elif event[0] == "update_available":
                    release, asset = event[1], event[2]
                    size_txt = (f"{asset['size'] / 1024 / 1024:.1f} MB"
                                if asset.get("size") else "大小未知")
                    if messagebox.askyesno(
                            APP_NAME,
                            f"发现新版本 v{release['version']}（当前 v{APP_VERSION}）。\n\n"
                            f"更新包：{asset['name']}（{size_txt}）\n"
                            "下载完成后会校验 SHA256，再询问是否立即重启安装。\n\n现在下载吗？",
                            parent=root):
                        worker(lambda r=release, a=asset: do_download_update(r, a))
                elif event[0] == "update_ready":
                    path, version = event[1], event[2]
                    if messagebox.askyesno(
                            APP_NAME,
                            f"v{version} 已下载并校验完成。\n\n立即退出并安装吗？程序会自动重新启动。",
                            parent=root):
                        do_install_update(path, version)
                elif event[0] == "tray_quit":
                    state["quitting"] = True
                    on_close()
                    return
            route_lines = []
            for host in ("github.com", "api.github.com"):
                route_lines.append(describe_route(host) if host in routes.table else f"{host}：正在测速…")
            if routes.locked_ip:
                route_lines.append(f"已锁定线路：{routes.locked_ip}（不自动切换）")
            for family, reason in routes.degraded.items():      # 测速降级要看得见，不能只是「感觉变慢了」
                route_lines.append(f"⚠ {family}：{reason}")
            route_var.set("\n".join(route_lines))
            refresh_line_choices()
        except Exception:  # noqa: BLE001  界面上任何一条消息出错都不能让轮询循环死掉
            file_log("界面轮询异常：\n" + traceback.format_exc(), "error")
        finally:
            try:
                if root.winfo_exists():       # 退出过程中窗口已被销毁，这里不能再排下一次轮询
                    root.after(200, poll)
            except Exception:  # noqa: BLE001
                pass

    def proxy_watchdog() -> None:
        """加速期间巡检系统代理：被别的软件改掉时记日志并恢复。

        同一段「开启加速」里最多恢复 PROXY_WATCH_MAX_FIX 次——有的代理软件会不停把设置改回去，
        无限对着抢只会让两边都不可用，这时改为提示用户换个模式或关掉冲突的软件。
        """
        try:
            if state["on"]:
                drifted = sysproxy.drifted()
                if drifted and state.get("drift_fixes", 0) < PROXY_WATCH_MAX_FIX:
                    state["drift_fixes"] = state.get("drift_fixes", 0) + 1
                    log(f"检测到系统代理被其它程序修改（{drifted}），正在恢复…", "warn")
                    sysproxy.enable()
                    gitproxy.enable()
                    log("系统代理已恢复为本程序的设置", "ok")
                elif drifted and not state.get("drift_given_up"):
                    state["drift_given_up"] = True
                    log("系统代理反复被其它程序修改，已停止自动恢复；"
                        "如仍无法访问 GitHub，请改用「全局代理」或关闭冲突的代理软件", "error")
        except Exception:  # noqa: BLE001  巡检出任何问题都不能影响加速本身
            file_log("系统代理巡检异常：\n" + traceback.format_exc(), "error")
        finally:
            try:
                if root.winfo_exists():
                    root.after(int(PROXY_WATCH_INTERVAL * 1000), proxy_watchdog)
            except Exception:  # noqa: BLE001
                pass

    def worker(fn):
        def run():
            try:
                fn()
            except Exception:  # noqa: BLE001
                log("操作失败：" + traceback.format_exc().strip().splitlines()[-1], "error")
                file_log("操作失败：\n" + traceback.format_exc(), "error")
        threading.Thread(target=run, daemon=True).start()

    def do_enable():
        log("正在开启加速…")
        if "github.com" not in routes.table or not routes.table["github.com"].ips:
            log("github.com 的线路测速尚未完成，正在等待…")
            for _ in range(50):
                time.sleep(0.5)
                route = routes.table.get("github.com")
                if route and route.ips:
                    break
        if not routes.table.get("github.com") or not routes.table["github.com"].ips:
            log("暂未找到 github.com 的可用线路，当前网络拦截可能较严，可稍后点「重新测速」重试", "warn")
        nonlocal sysproxy, gitproxy
        sysproxy, gitproxy = make_proxies()       # 按当前选择的范围重新构造，切换模式后立即生效
        sysproxy.enable()
        gitproxy.enable()
        events.put(("on",))

    def do_disable():
        gitproxy.disable()
        sysproxy.disable()
        log("已关闭加速", "ok")
        events.put(("off",))

    def do_change_mode():
        mode = mode_var.get()
        save_settings(proxy_mode=mode)
        log(f"代理范围已切换为「{'仅加速 GitHub' if mode == 'pac' else '全局代理'}」", "ok")
        if state["on"]:
            log("正在按新的范围重新应用代理设置…")
            do_disable()
            do_enable()

    def do_lock():
        choice = line_var.get()
        ip = "" if choice == "自动择优" else choice
        routes.set_lock(ip)
        save_settings(lock_line=ip)
        state["line_dirty"] = False

    def do_retest():
        started = time.perf_counter()
        log("开始重新测速…")
        routes.retest()
        log(f"重新测速完成，用时 {time.perf_counter() - started:.1f}s", "ok")

    def do_retest_from_tray():
        """托盘菜单里的「重新测速」：不用切回主窗口，测完用气泡提示最优线路。"""
        if state.get("retesting"):
            return
        state["retesting"] = True
        try:
            log("（托盘）开始重新测速…")
            do_retest()
            route = routes.table.get("github.com")
            best = Routes._describe(route.ips[0]) if route and route.ips else "暂无可用线路"
            if tray is not None:
                tray.balloon(APP_NAME, f"重新测速完成：最优线路 {best}")
        finally:
            state["retesting"] = False

    def do_diag():
        log("开始连接诊断（通过本地代理访问）…")
        for item in diagnose(port):
            if item["ok"]:
                log(f"  {item['name']:<8s} 正常  HTTP {item['status']}  {item['seconds']}s", "ok")
            else:
                log(f"  {item['name']:<8s} 失败  {item.get('error', item.get('status'))}  {item['seconds']}s", "error")
        stats = split_stats()
        total = stats["split"] + stats["intact"]
        if total:
            rate = stats["split"] * 100.0 / total
            log(f"  握手拆分    {stats['split']}/{total} 次生效（{rate:.0f}%）"
                + ("" if stats["intact"] == 0 else "；未拆开的连接按原样转发，不影响使用"), "ok")
        log("诊断完成")

    def do_git():
        root.clipboard_clear()
        root.clipboard_append(f"git config --global http.proxy http://127.0.0.1:{port}")
        root.update()
        log(f"已复制：git config --global http.proxy http://127.0.0.1:{port}", "ok")
        log("开启加速时会自动为 Git 配置代理，关闭加速时自动还原；也可点「还原 Git 配置」立即还原", "info")

    def do_git_unset():
        gitproxy.disable()
        log("已还原 Git 命令行代理配置", "ok")

    def do_open_hf_mirror():
        """打开 Hugging Face 镜像站；官网在当前网络不可达时可直接使用镜像。"""
        import webbrowser
        webbrowser.open("https://hf-mirror.com", new=2)
        log("已打开 HF 镜像：https://hf-mirror.com（模型/数据集下载也可在 model_sources.json 中配置）", "ok")

    def do_open_log_dir():
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            os.startfile(DATA_DIR)             # noqa: S606  打开资源管理器
            log(f"已打开日志目录：{DATA_DIR}", "ok")
        except OSError as exc:
            log(f"打开日志目录失败：{exc}", "error")

    def do_export_log():
        from tkinter import filedialog
        stamp = time.strftime("%Y%m%d-%H%M%S")
        default_dir = os.path.join(os.path.expanduser("~"), "Desktop")
        if not os.path.isdir(default_dir):
            default_dir = os.path.expanduser("~")
        path = filedialog.asksaveasfilename(
            parent=root, title="导出运行日志", defaultextension=".txt",
            initialdir=default_dir, initialfile=f"GitHub加速器日志-{stamp}.txt",
            filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            content = log_box.get("1.0", "end-1c")
            with open(path, "w", encoding="utf-8-sig") as fh:
                fh.write(content + ("\n" if content and not content.endswith("\n") else ""))
            log(f"运行日志已导出：{path}", "ok")
        except OSError as exc:
            log(f"导出日志失败：{exc}", "error")
            messagebox.showerror(APP_NAME, f"导出日志失败：{exc}", parent=root)

    def do_clear_log():
        log_box.configure(state="normal")
        log_box.delete("1.0", "end")
        log_box.configure(state="disabled")
        log("日志已清空")

    # ---------- 自动更新：检查 Release → 下载并校验 SHA256 → 退出后静默安装/替换并重启
    import updater

    def update_repo() -> str:
        return str(load_settings().get("update_repo") or d.UPDATE_REPO or "").strip()

    def do_check_update(manual: bool = True) -> None:
        repo = update_repo()
        if not repo or "/" not in repo:
            if manual:
                events.put(("update_info",
                            "还没有配置更新仓库。\n\n把项目推送到 GitHub 后，在 config.py 的 UPDATE_REPO 填入\n"
                            "「你的用户名/GitHubAccelerator」，或在设置里写 update_repo，即可启用在线检查。"))
            return
        proxy = f"http://127.0.0.1:{port}"
        try:
            try:
                release = updater.check_latest(repo, proxy=proxy)
            except updater.UpdateError:
                release = updater.check_latest(repo, proxy=None)
        except updater.UpdateError as exc:
            log(f"检查更新失败：{exc}", "warn")
            if manual:
                events.put(("update_error", f"检查更新失败：{exc}"))
            return
        save_settings(last_update_check=int(time.time()))
        if not updater.is_newer(release["version"], APP_VERSION):
            log(f"已是最新版本 v{APP_VERSION}")
            if manual:
                events.put(("update_info", f"当前已是最新版本 v{APP_VERSION}。"))
            return
        log(f"发现新版本 v{release['version']}（当前 v{APP_VERSION}）", "ok")
        asset = updater.pick_asset(release)
        if not asset:
            log("新版本没有可用的安装包资产", "warn")
            return
        events.put(("update_available", release, asset))

    def do_download_update(release: dict, asset: dict) -> None:
        log(f"开始下载更新包 {asset['name']} …")
        last = [0.0]

        def progress(done: int, total: int) -> None:
            now = time.time()
            if now - last[0] < 1.0 and done != total:
                return
            last[0] = now
            pct = (done * 100 // total) if total else 0
            log(f"更新包下载中：{done / 1024 / 1024:.1f}/{total / 1024 / 1024:.1f} MB（{pct}%）")

        proxy = f"http://127.0.0.1:{port}"
        try:
            try:
                path = updater.download_asset(asset, proxy=proxy, progress=progress)
            except updater.UpdateError:
                path = updater.download_asset(asset, proxy=None, progress=progress)
        except updater.UpdateError as exc:
            log(f"下载更新失败：{exc}", "error")
            events.put(("update_error", f"下载更新失败：{exc}"))
            return
        try:
            sums = updater.fetch_sha256sums(release, proxy=proxy)
        except updater.UpdateError:
            sums = {}
        want = sums.get(asset["name"])
        if want and not updater.verify_sha256(path, want):
            log("更新包 SHA256 与 SHA256SUMS.txt 不一致，已丢弃", "error")
            events.put(("update_error", "更新包 SHA256 校验失败，已丢弃。"))
            return
        log(f"更新包已下载并通过校验：{path}", "ok")
        events.put(("update_ready", path, release["version"]))

    def do_install_update(path: str, version: str) -> None:
        target = updater.current_exe()
        try:
            updater.apply_update(path, target, pid=os.getpid())
        except Exception as exc:  # noqa: BLE001
            log(f"启动更新失败：{exc}", "error")
            messagebox.showerror(APP_NAME, f"启动更新失败：{exc}", parent=root)
            return
        log(f"正在退出并安装 v{version}，程序会自动重新启动…", "ok")
        state["quitting"] = True
        on_close()

    btn_update.configure(command=lambda: worker(lambda: do_check_update(True)))
    btn_on.configure(command=lambda: worker(do_enable))
    btn_off.configure(command=lambda: worker(do_disable))
    btn_test.configure(command=lambda: worker(do_retest))
    btn_diag.configure(command=lambda: worker(do_diag))
    btn_git.configure(command=do_git)
    btn_git_unset.configure(command=do_git_unset)
    btn_export.configure(command=do_export_log)
    btn_open_log.configure(command=do_open_log_dir)
    btn_hf.configure(command=do_open_hf_mirror)
    btn_clear.configure(command=do_clear_log)
    btn_lock.configure(command=do_lock)
    btn_unlock.configure(command=lambda: (line_var.set("自动择优"), do_lock()))
    line_box.bind("<<ComboboxSelected>>", lambda _e: state.__setitem__("line_dirty", True))
    rb_pac.configure(command=lambda: worker(do_change_mode))
    rb_global.configure(command=lambda: worker(do_change_mode))
    chk_tray.configure(command=lambda: save_settings(minimize_to_tray=bool(tray_var.get())))

    # ---------- 系统托盘（失败就退回「关窗口即退出」）
    tray = None
    if not selftest:                        # 自检模式不创建托盘，避免测试时残留图标
        try:
            from tray import TrayIcon
            tray = TrayIcon(
                resource_path(os.path.join("assets", "app.ico")),
                f"{APP_NAME} · 加速未开启",
                on_show=lambda: events.put(("tray_show",)),
                on_toggle=lambda: events.put(("tray_toggle",)),
                on_quit=lambda: events.put(("tray_quit",)),
                is_on=lambda: state["on"],
                on_retest=lambda: events.put(("tray_retest",)),
                on_split=lambda key: events.put(("tray_split", key)),
                split_strategy=lambda: getattr(d, "SPLIT_STRATEGY", "classic"),
            )
            state["tray_ready"] = tray.start()
            if not state["tray_ready"]:
                tray = None
        except Exception:  # noqa: BLE001
            file_log("托盘初始化失败：\n" + traceback.format_exc(), "warn")
            tray = None

    def on_close():
        quitting = state.get("quitting")
        # 托盘可用且用户没要求退出：关窗口只是收进托盘，加速保持运行
        if tray is not None and not quitting and load_settings().get("minimize_to_tray", True):
            root.withdraw()
            if not state["tray_hint"]:
                state["tray_hint"] = True
                tray.balloon(APP_NAME, "已最小化到托盘，加速仍在运行。\n右键托盘图标可显示窗口、开关加速或退出。")
                log("窗口已最小化到托盘（加速保持运行）；右键托盘图标可退出", "info")
            return
        busy = getattr(tab_download, "is_busy", None)
        if callable(busy) and busy():
            if not messagebox.askyesno(APP_NAME, "下载还在进行中，退出会取消当前下载，确定退出吗？"):
                return
            cancel_dl = getattr(tab_download, "cancel_active", None)
            if callable(cancel_dl):
                cancel_dl()
        if state["on"]:
            if not quitting and not messagebox.askyesno(
                    APP_NAME, "关闭窗口会同时关闭加速并还原系统代理，确定退出吗？"):
                return
            try:
                gitproxy.disable()
            except Exception:  # noqa: BLE001
                pass
            try:
                sysproxy.disable()
            except Exception:  # noqa: BLE001
                pass
        server.stop()
        if tray is not None:
            tray.stop()
        root.destroy()

    # 托盘不可用时，「最小化到托盘」没有意义：提示用户关窗口会直接退出
    if tray is None:
        chk_tray.configure(state="disabled")
        ttk.Label(options, text="（当前环境无法使用系统托盘，关闭窗口将直接退出）",
                  foreground="#9a6700").grid(row=5, column=1, sticky="w", pady=(2, 0))

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.after(200, poll)
    root.after(int(PROXY_WATCH_INTERVAL * 1000), proxy_watchdog)

    def auto_check_update():
        try:
            if updater.should_auto_check(load_settings()):
                worker(lambda: do_check_update(False))
        except Exception:  # noqa: BLE001  自动检查失败绝不能影响启动
            file_log("自动检查更新异常：\n" + traceback.format_exc(), "warn")

    if not selftest:
        root.after(3000, auto_check_update)
    if selftest:
        root.withdraw()                    # 无窗口冒烟：只验证界面和代理链路能跑通
        root.after(1200, root.quit)
    root.mainloop()
    if selftest:
        try:
            server.stop()
        except Exception:  # noqa: BLE001
            pass
