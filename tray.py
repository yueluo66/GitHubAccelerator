"""系统托盘图标（纯 ctypes + Win32 API，不依赖 pystray 等第三方库）。

代理类工具关掉窗口就退出很反直觉：用户以为「关掉了」，其实加速还在跑；或者反过来，
窗口关掉后代理被还原，GitHub 又变慢。这里提供最小可用的托盘能力：

  * 左键单击 / 双击：显示主窗口
  * 右键菜单：显示主窗口、开启/关闭加速、重新测速、「握手拆分」子菜单（三种策略可切换）、退出
  * 图标提示文字随加速状态变化

任何一步失败都返回 False，由调用方退回「关闭窗口即退出」的旧行为，绝不影响主功能。
"""
from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes

user32 = ctypes.windll.user32
shell32 = ctypes.windll.shell32
kernel32 = ctypes.windll.kernel32

# 必须显式声明签名：64 位下不声明 argtypes，窗口消息的 wParam/lParam（指针大小的整数）会被截断，
# 调用 DefWindowProcW 时直接抛 OverflowError，图标消息就全失效了。
LPARAM = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t

user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.c_void_p]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
user32.CreateWindowExW.restype = wintypes.HWND
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.c_void_p]
user32.DispatchMessageW.argtypes = [ctypes.c_void_p]
user32.DispatchMessageW.restype = LRESULT
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
user32.AppendMenuW.restype = wintypes.BOOL
user32.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, wintypes.HWND, ctypes.c_void_p]
user32.TrackPopupMenu.restype = ctypes.c_int
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.GetCursorPos.argtypes = [ctypes.c_void_p]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                              ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.LoadImageW.restype = wintypes.HANDLE
shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.c_void_p]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_NULL = 0x0000
WM_APP = 0x8000
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205

NIM_ADD = 0
NIM_MODIFY = 1
NIM_DELETE = 2
NIF_MESSAGE = 0x01
NIF_ICON = 0x02
NIF_TIP = 0x04
NIF_INFO = 0x10
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
LR_DEFAULTSIZE = 0x0040
MF_STRING = 0x0000
MF_CHECKED = 0x0008
MF_SEPARATOR = 0x0800
MF_POPUP = 0x0010
TPM_RETURNCMD = 0x0100
TPM_RIGHTBUTTON = 0x0002

ID_SHOW = 1001
ID_TOGGLE = 1002
ID_QUIT = 1003
ID_RETEST = 1004

# 「握手拆分」子菜单：策略键 -> (菜单 ID, 菜单文字)。文字尽量短：托盘菜单不换行，长了会被截断。
SPLIT_MENU = (
    ("classic", 1010, "经典 · 切第一个字节"),
    ("sni", 1011, "按 SNI 域名边界切分"),
    ("multi", 1012, "多段 · SNI 前后各切一刀"),
)
ID_SPLIT = {key: menu_id for key, menu_id, _label in SPLIT_MENU}
_SPLIT_BY_ID = {menu_id: key for key, menu_id, _label in SPLIT_MENU}


def split_menu_items(current: str) -> list[tuple[int, str, bool]]:
    """「握手拆分」子菜单的内容：[(菜单 ID, 文字, 是否打勾)]。纯函数，便于单独测试。"""
    return [(menu_id, label, key == current) for key, menu_id, label in SPLIT_MENU]


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                              wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSEX(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class NOTIFYICONDATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class TrayIcon:
    """托盘图标。start() 成功返回 True；失败返回 False（调用方应退回普通关闭行为）。"""

    def __init__(self, icon_path: str, tooltip: str, on_show, on_toggle, on_quit, is_on,
                 on_retest=None, on_split=None, split_strategy=None):
        self.icon_path = icon_path
        self.tooltip = tooltip
        self.on_show = on_show
        self.on_toggle = on_toggle
        self.on_quit = on_quit
        self.on_retest = on_retest
        self.on_split = on_split              # 选中某种握手拆分策略时回调，参数是策略键（classic/sni/multi）
        self.split_strategy = split_strategy  # 返回当前策略键，用于在子菜单里打勾；不传则都不打勾
        self.is_on = is_on
        self.hwnd = None
        self.hicon = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._ok = False
        self._class_name = f"GitHubAcceleratorTray_{id(self):x}"
        self._wndproc = WNDPROC(self._handle_message)   # 必须持有引用，否则会被垃圾回收


    def start(self) -> bool:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(5.0)
        return self._ok

    def stop(self) -> None:
        if self.hwnd:
            try:
                user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            except Exception:  # noqa: BLE001
                pass

    def _run(self) -> None:
        try:
            hinst = kernel32.GetModuleHandleW(None)
            wc = WNDCLASSEX()
            wc.cbSize = ctypes.sizeof(WNDCLASSEX)
            wc.lpfnWndProc = self._wndproc
            wc.hInstance = hinst
            wc.lpszClassName = self._class_name
            if not user32.RegisterClassExW(ctypes.byref(wc)):
                self._ready.set()
                return
            self.hwnd = user32.CreateWindowExW(
                0, self._class_name, "GitHubAcceleratorTray", 0,
                0, 0, 0, 0, None, None, hinst, None)
            if not self.hwnd:
                self._ready.set()
                return
            self.hicon = user32.LoadImageW(
                None, self.icon_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
            if not self._notify(NIM_ADD, self.tooltip):
                self._ready.set()
                return
            self._ok = True
            self._ready.set()
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:  # noqa: BLE001  托盘失败绝不能影响主程序
            self._ready.set()
        finally:
            try:
                if self.hwnd:
                    self._notify(NIM_DELETE, "")
                    user32.DestroyWindow(self.hwnd)
            except Exception:  # noqa: BLE001
                pass


    def _notify(self, action: int, tip: str, info: str = "", title: str = "") -> bool:
        data = NOTIFYICONDATA()
        data.cbSize = ctypes.sizeof(NOTIFYICONDATA)
        data.hWnd = self.hwnd
        data.uID = 1
        data.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP | (NIF_INFO if info else 0)
        data.uCallbackMessage = WM_APP + 1
        data.hIcon = self.hicon
        data.szTip = tip[:127]
        if info:
            data.szInfo = info[:255]
            data.szInfoTitle = title[:63]
        return bool(shell32.Shell_NotifyIconW(action, ctypes.byref(data)))

    def set_tooltip(self, tip: str) -> None:
        self.tooltip = tip
        if self.hwnd and self._ok:
            try:
                self._notify(NIM_MODIFY, tip)
            except Exception:  # noqa: BLE001
                pass

    def balloon(self, title: str, text: str) -> None:
        if self.hwnd and self._ok:
            try:
                self._notify(NIM_MODIFY, self.tooltip, text, title)
            except Exception:  # noqa: BLE001
                pass

    def _show_menu(self) -> None:
        menu = user32.CreatePopupMenu()
        user32.AppendMenuW(menu, MF_STRING, ID_SHOW, "显示主窗口")
        user32.AppendMenuW(menu, MF_STRING, ID_TOGGLE, "关闭加速" if self.is_on() else "开启加速")
        user32.AppendMenuW(menu, MF_STRING, ID_RETEST, "重新测速")
        # 「握手拆分」子菜单：当前策略打勾，切换后对新建连接立即生效（无需开关一次加速）
        sub = user32.CreatePopupMenu()
        current = self.split_strategy() if self.split_strategy is not None else ""
        for menu_id, label, checked in split_menu_items(current):
            user32.AppendMenuW(sub, MF_STRING | (MF_CHECKED if checked else 0), menu_id, label)
        user32.AppendMenuW(menu, MF_POPUP, sub, "握手拆分")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, ID_QUIT, "退出")
        pos = POINT()
        user32.GetCursorPos(ctypes.byref(pos))
        user32.SetForegroundWindow(self.hwnd)
        cmd = user32.TrackPopupMenu(menu, TPM_RETURNCMD | TPM_RIGHTBUTTON,
                                    pos.x, pos.y, 0, self.hwnd, None)
        user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        user32.DestroyMenu(menu)          # 子菜单挂在里面，销毁父菜单时会一并释放
        if cmd == ID_SHOW:
            self.on_show()
        elif cmd == ID_TOGGLE:
            self.on_toggle()
        elif cmd == ID_RETEST and self.on_retest is not None:
            self.on_retest()
        elif cmd in _SPLIT_BY_ID and self.on_split is not None:
            self.on_split(_SPLIT_BY_ID[cmd])
        elif cmd == ID_QUIT:
            self.on_quit()

    def _handle_message(self, hwnd, message, wparam, lparam):
        try:
            if message == WM_APP + 1:
                if lparam in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self.on_show()
                elif lparam == WM_RBUTTONUP:
                    self._show_menu()
                return 0
            if message == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if message == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, message, wparam, lparam)
        except Exception:  # noqa: BLE001  回调里抛异常会被系统吞掉，这里主动兜底
            return 0
