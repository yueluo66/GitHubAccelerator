"""GitHub 加速器 —— 一站式安装程序。

- 图形向导：欢迎 → 选择安装位置/选项 → 安装 → 完成（可立即运行）
- 无需管理员权限：默认装到 %LOCALAPPDATA%\\Programs\\GitHubAccelerator
- 自动创建桌面与开始菜单快捷方式，并注册到「设置 → 应用 → 已安装的应用」（带版本号与卸载入口）
- 静默安装（供脚本/测试）：GitHubAccelerator-Setup-<版本>.exe --silent [--dir <目录>] [--no-desktop] [--run]

安装包本体（用 PyInstaller 打包）：payload 目录里带着 GitHubAccelerator.exe、README.md、CHANGELOG.md 和图标。
"""
from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import traceback
import winreg

APP_NAME = "GitHub 加速器"
APP_ID = "GitHubAccelerator"
APP_VERSION = "3.7.0"          # 与 config.py 的 APP_VERSION 保持一致（make_release.py 会核对）
PUBLISHER = "GitHubAccelerator"
UNINSTALL_KEY = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_ID}"
DEFAULT_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Programs", APP_ID)
START_MENU_DIR = os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs", APP_NAME)
DESKTOP_LNK = os.path.join(os.path.expanduser("~"), "Desktop", f"{APP_NAME}.lnk")
PAYLOAD_FILES = ("GitHubAccelerator.exe", "README.md", "CHANGELOG.md", "routes.example.txt",
                 "model_sources.example.json", "model_gateway.example.json")
_NO_WINDOW = 0x08000000


def payload_dir() -> str:
    """安装包内嵌的待安装文件所在目录（PyInstaller onefile 运行时解压在 _MEIPASS）。"""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "payload")


def payload_icon() -> str:
    return os.path.join(payload_dir(), "assets", "app.ico")


def _make_lnk(lnk: str, target: str, args: str = "", icon: str = "", desc: str = "") -> None:
    """用 PowerShell 的 WScript.Shell 创建 .lnk 快捷方式（参数经环境变量传入，避免引号转义问题）。"""
    os.makedirs(os.path.dirname(lnk), exist_ok=True)
    script = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK_PATH);"
        "$s.TargetPath = $env:LNK_TARGET;"
        "$s.Arguments = $env:LNK_ARGS;"
        "$s.IconLocation = $env:LNK_ICON;"
        "$s.Description = $env:LNK_DESC;"
        "$s.WorkingDirectory = $env:LNK_WORKDIR;"
        "$s.Save()"
    )
    env = dict(os.environ, LNK_PATH=lnk, LNK_TARGET=target, LNK_ARGS=args, LNK_ICON=icon,
               LNK_DESC=desc, LNK_WORKDIR=os.path.dirname(target))
    proc = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          env=env, creationflags=_NO_WINDOW, capture_output=True, timeout=30)
    if proc.returncode != 0 or not os.path.exists(lnk):
        raise RuntimeError(f"创建快捷方式失败：{lnk}")


def _register_uninstall(install_dir: str, exe: str) -> None:
    size_kb = 0
    for root, _dirs, files in os.walk(install_dir):
        for name in files:
            try:
                size_kb += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    text_values = {
        "DisplayName": APP_NAME,
        "DisplayVersion": APP_VERSION,
        "Publisher": PUBLISHER,
        "DisplayIcon": f"{exe},0",
        "InstallLocation": install_dir,
        "UninstallString": f'"{exe}" --uninstall',
        "QuietUninstallString": f'"{exe}" --uninstall --silent',
        "InstallDate": time.strftime("%Y%m%d"),
    }
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY, 0, winreg.KEY_WRITE) as key:
        for name, value in text_values.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "EstimatedSize", 0, winreg.REG_DWORD, max(1, size_kb // 1024))


def installed_version() -> str | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as key:
            return str(winreg.QueryValueEx(key, "DisplayVersion")[0])
    except OSError:
        return None


def install(install_dir: str, desktop: bool = True, start_menu: bool = True) -> str:
    """把内嵌的程序复制到 install_dir，建快捷方式、写卸载注册表项。返回安装好的 EXE 路径。"""
    source = payload_dir()
    for name in PAYLOAD_FILES:
        if not os.path.isfile(os.path.join(source, name)):
            raise RuntimeError(f"安装包不完整，缺少 {name}")
    install_dir = os.path.abspath(install_dir)
    os.makedirs(install_dir, exist_ok=True)
    exe = os.path.join(install_dir, f"{APP_ID}.exe")
    # 旧版本正在运行时先结束它，否则文件被占用无法覆盖
    if os.path.exists(exe):
        ps = "Get-Process -Name 'GitHubAccelerator' -ErrorAction SilentlyContinue | Stop-Process -Force"
        try:
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           creationflags=_NO_WINDOW, capture_output=True, timeout=15)
            time.sleep(0.4)
        except Exception:  # noqa: BLE001
            pass
    for name in PAYLOAD_FILES:
        shutil.copy2(os.path.join(source, name), os.path.join(install_dir, name))
    icon = f"{exe},0"
    if desktop:
        _make_lnk(DESKTOP_LNK, exe, icon=icon, desc=f"{APP_NAME} v{APP_VERSION}")
    if start_menu:
        os.makedirs(START_MENU_DIR, exist_ok=True)
        _make_lnk(os.path.join(START_MENU_DIR, f"{APP_NAME}.lnk"), exe, icon=icon, desc=f"{APP_NAME} v{APP_VERSION}")
        _make_lnk(os.path.join(START_MENU_DIR, f"卸载 {APP_NAME}.lnk"), exe, args="--uninstall",
                  icon=icon, desc=f"卸载 {APP_NAME}")
    _register_uninstall(install_dir, exe)
    return exe



def run_gui(initial_dir: str | None = None) -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        pass

    root = tk.Tk()
    root.title(f"{APP_NAME} 安装程序 v{APP_VERSION}")
    root.resizable(False, False)
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    root.option_add("*Font", ("Microsoft YaHei UI", 10))
    try:
        root.iconbitmap(payload_icon())
    except Exception:  # noqa: BLE001
        pass

    # 高 DPI 屏幕（125% / 150% …）下字体按像素放大，窗口尺寸和折行宽度也要跟着放大
    scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
    wrap = int(540 * scale)
    placed = {"pos": None}

    container = ttk.Frame(root, padding=int(24 * scale))
    container.pack(fill="both", expand=True)

    dir_var = tk.StringVar(value=initial_dir or DEFAULT_DIR)
    desktop_var = tk.BooleanVar(value=True)
    run_var = tk.BooleanVar(value=True)
    state = {"result_exe": None}

    def clear() -> None:
        for child in container.winfo_children():
            child.destroy()

    def fit_window() -> None:
        """按当前页实际需要的高度调整窗口，保证内容和底部按钮都在窗口内可见。"""
        root.update_idletasks()
        width = max(int(620 * scale), root.winfo_reqwidth())
        current = root.winfo_height() if root.winfo_height() > 1 else 0
        height = max(root.winfo_reqheight(), current, int(320 * scale))
        height = min(height, root.winfo_screenheight() - int(80 * scale))
        if placed["pos"] is None:
            x = max(0, (root.winfo_screenwidth() - width) // 2)
            y = max(0, (root.winfo_screenheight() - height) // 2 - int(24 * scale))
            placed["pos"] = f"+{x}+{y}"
        root.geometry(f"{width}x{height}{placed['pos']}")

    def new_page():
        """每一页的结构：上面是可伸展的内容区，下面是固定在底部的按钮栏（不会被内容挤出窗口）。"""
        clear()
        frame = ttk.Frame(container)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        body = ttk.Frame(frame)
        body.grid(row=0, column=0, sticky="new")
        bar = ttk.Frame(frame)
        bar.grid(row=1, column=0, sticky="ew", pady=(int(16 * scale), 0))
        return body, bar

    # ---------- 第 1 页：欢迎
    def page_welcome() -> None:
        body, bar = new_page()
        tk.Label(body, text=f"安装 {APP_NAME}", font=("Microsoft YaHei UI", 20, "bold")).pack(anchor="w", pady=(0, 4))
        ttk.Label(body, text=f"版本 v{APP_VERSION}    单文件 · 免安装 · 无需管理员权限").pack(anchor="w", pady=(0, 16))
        ttk.Label(body, wraplength=wrap, justify="left", text=(
            "本程序在后台进行 GitHub 线路加速，并在下载时帮助选择更快的镜像。\n\n"
            "· 安装到当前用户目录，不弹出管理员权限确认，不影响系统里其它软件\n"
            "· 创建桌面和开始菜单快捷方式，可在「设置 → 应用 → 已安装的应用」中按版本卸载\n"
            "· 加速时可随时关闭，系统代理会自动还原\n\n"
            "点击「下一步」选择安装位置。"
        )).pack(anchor="w")
        ttk.Button(bar, text="取消", command=root.destroy).pack(side="right")
        ttk.Button(bar, text="下一步 >", command=page_options).pack(side="right", padx=(0, 8))
        fit_window()

    # ---------- 第 2 页：选项
    def page_options() -> None:
        body, bar = new_page()
        tk.Label(body, text="选择安装位置", font=("Microsoft YaHei UI", 15, "bold")).pack(
            anchor="w", pady=(0, int(14 * scale)))
        ttk.Label(body, text="将被安装到以下文件夹（当前用户，无需管理员权限）：").pack(anchor="w")
        row = ttk.Frame(body)
        row.pack(fill="x", pady=(int(8 * scale), int(16 * scale)))
        entry = ttk.Entry(row, textvariable=dir_var, width=44)
        entry.pack(side="left", fill="x", expand=True)

        def browse() -> None:
            chosen = filedialog.askdirectory(parent=root, initialdir=dir_var.get() or DEFAULT_DIR,
                                             title="选择安装目录", mustexist=False)
            if chosen:
                dir_var.set(os.path.normpath(chosen))

        ttk.Button(row, text="浏览…", width=8, command=browse).pack(side="left", padx=(8, 0))
        ttk.Checkbutton(body, text="创建桌面快捷方式", variable=desktop_var).pack(anchor="w", pady=(4, 2))
        ttk.Checkbutton(body, text="安装完成后立即运行", variable=run_var).pack(anchor="w", pady=(2, 2))
        if installed_version():
            ttk.Label(body, text=f"检测到已安装 v{installed_version()}，继续将覆盖升级为 v{APP_VERSION}。",
                      foreground="#9a6700").pack(anchor="w", pady=(12, 0))
        ttk.Button(bar, text="取消", command=root.destroy).pack(side="right")
        ttk.Button(bar, text="立即安装", command=start_install).pack(side="right", padx=(0, 8))
        ttk.Button(bar, text="< 上一步", command=page_welcome).pack(side="left")
        fit_window()

    # ---------- 第 3 页：安装进度与完成
    def start_install() -> None:
        target = dir_var.get().strip().strip('"')
        if not target:
            messagebox.showwarning(APP_NAME, "请先选择安装位置。", parent=root)
            return
        body, bottom = new_page()
        tk.Label(body, text="正在安装…", font=("Microsoft YaHei UI", 15, "bold")).pack(
            anchor="w", pady=(0, int(14 * scale)))
        status_var = tk.StringVar(value=f"正在把 {APP_NAME} 安装到：\n{target}")
        ttk.Label(body, textvariable=status_var, wraplength=wrap, justify="left").pack(anchor="w")
        progress = ttk.Progressbar(body, mode="indeterminate")
        progress.pack(fill="x", pady=(int(16 * scale), int(8 * scale)))
        progress.start(12)
        info = ttk.Label(body, text="", wraplength=wrap, justify="left")
        info.pack(anchor="w", pady=(int(8 * scale), 0))
        fit_window()
        desktop_flag = bool(desktop_var.get())   # 工作线程里不能读写 tkinter 变量，先在主线程取出来
        results: "queue.Queue[tuple[str, str]]" = queue.Queue()

        def work() -> None:
            try:
                exe = install(target, desktop=desktop_flag, start_menu=True)
                results.put(("ok", exe))
            except Exception as exc:  # noqa: BLE001
                results.put(("err", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=work, daemon=True).start()

        def poll_results() -> None:
            # 只通过队列收结果，所有界面操作都回到主线程做
            try:
                kind, payload = results.get_nowait()
            except queue.Empty:
                root.after(100, poll_results)
                return
            if kind == "ok":
                done(payload, target)
            else:
                failed(payload)

        root.after(100, poll_results)

        def done(exe: str, where: str) -> None:
            progress.stop()
            progress.destroy()
            state["result_exe"] = exe
            status_var.set("安装完成！")
            info.configure(text=(f"已安装 {APP_NAME} v{APP_VERSION} 到：\n{where}\n\n"
                                 + ("桌面和开始菜单快捷方式已创建。\n" if desktop_flag else "开始菜单快捷方式已创建。\n")
                                 + "以后可在「设置 → 应用 → 已安装的应用」里卸载。"))
            ttk.Button(bottom, text="完成", command=finish).pack(side="right")
            fit_window()

        def failed(message: str) -> None:
            progress.stop()
            progress.destroy()
            info.configure(text=f"安装失败：{message}\n\n请确认该目录可写，或关闭正在运行的 GitHub 加速器后重试。")
            ttk.Button(bottom, text="关闭", command=root.destroy).pack(side="right")
            ttk.Button(bottom, text="< 返回修改", command=page_options).pack(side="right", padx=(0, 8))
            fit_window()

    def finish() -> None:
        exe = state["result_exe"]
        root.destroy()
        if run_var.get() and exe and os.path.exists(exe):
            try:
                subprocess.Popen([exe], close_fds=True)
            except Exception:  # noqa: BLE001
                pass

    page_welcome()
    root.mainloop()
    return 0


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description=f"{APP_NAME} 安装程序")
    parser.add_argument("--silent", action="store_true", help="静默安装，不显示界面")
    parser.add_argument("--dir", default=None, help="安装目录（默认 %LOCALAPPDATA%\\Programs\\GitHubAccelerator）")
    parser.add_argument("--no-desktop", action="store_true", help="不创建桌面快捷方式")
    parser.add_argument("--run", action="store_true", help="安装完成后运行程序（静默模式下默认不运行）")
    args = parser.parse_args()
    if args.silent:
        try:
            exe = install(args.dir or DEFAULT_DIR, desktop=not args.no_desktop, start_menu=True)
            if args.run:
                subprocess.Popen([exe], close_fds=True)
            return 0
        except Exception:  # noqa: BLE001
            try:
                os.makedirs(os.path.join(os.environ.get("TEMP", "."), "GitHubAcceleratorSetup"), exist_ok=True)
                with open(os.path.join(os.environ.get("TEMP", "."), "GitHubAcceleratorSetup", "error.log"),
                          "a", encoding="utf-8") as fh:
                    fh.write(time.strftime("%Y-%m-%d %H:%M:%S\n") + traceback.format_exc() + "\n")
            except OSError:
                pass
            return 1
    return run_gui(args.dir)


if __name__ == "__main__":
    sys.exit(main())
