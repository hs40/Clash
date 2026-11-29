"""零外部依赖的 Windows 原生系统托盘封装（ctypes Shell_NotifyIconW + 内存 ICO 生成）。"""

import ctypes
import os
import struct
import tempfile
import threading
from ctypes import wintypes

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_USER = 0x0400
WM_TRAYICON = WM_USER + 20
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040
MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020

STATUS_COLORS = {
    "ok": (34, 197, 94),     # 绿色：双端正常
    "warn": (245, 158, 11),  # 琥珀色：有漂移或单端提醒
    "error": (239, 68, 68),  # 红色：异常
}


def build_status_ico(rgb=(34, 197, 94), size=16):
    """纯 Python 生成 16x16 32-bit BGRA Windows .ico 字节流（零 Pillow 依赖）。"""
    r, g, b = rgb
    # ICO Header (6 bytes) + ICONDIRENTRY (16 bytes)
    pixel_bytes = size * size * 4
    mask_row_bytes = ((size + 31) // 32) * 4
    mask_bytes = mask_row_bytes * size
    dib_size = 40 + pixel_bytes + mask_bytes

    ico_header = struct.pack("<HHH", 0, 1, 1)
    ico_entry = struct.pack("<BBBBHHII", size, size, 0, 0, 1, 32, dib_size, 22)
    bmp_header = struct.pack(
        "<IIIHHIIIIII",
        40, size, size * 2, 1, 32, 0, pixel_bytes + mask_bytes, 0, 0, 0, 0,
    )

    center = (size - 1) / 2.0
    radius = size * 0.44
    inner_radius = size * 0.34
    rows = bytearray()
    # BMP/ICO DIB 为自底向上像素存储
    for y in range(size - 1, -1, -1):
        for x in range(size):
            dx = x - center
            dy = y - center
            dist = (dx * dx + dy * dy) ** 0.5
            if dist <= inner_radius:
                rows.extend((b, g, r, 255))
            elif dist <= radius:
                rows.extend((255, 255, 255, 255))
            else:
                rows.extend((0, 0, 0, 0))
    and_mask = b"\x00" * mask_bytes
    return ico_header + ico_entry + bmp_header + bytes(rows) + and_mask


if os.name == "nt":
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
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
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
        ]


def normalize_menu_item(item):
    """标准化托盘菜单项：None 或 (None, _) 均视为分隔线，返回 (label, callback)。"""
    if item is None:
        return None, None
    label, cb = item
    if label is None:
        return None, None
    return str(label), cb


def _configure_win32_api():
    """显式声明 64 位 Windows API 的 argtypes/restype，防止句柄截断为 32 位 c_int。"""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    shell32 = ctypes.windll.shell32

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM

    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT

    user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.LoadImageW.restype = wintypes.HANDLE

    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL

    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU

    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL

    user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
    ]
    user32.TrackPopupMenu.restype = wintypes.BOOL

    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyMenu.restype = wintypes.BOOL

    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL

    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL

    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL
    return user32, kernel32, shell32


class Win32TrayIcon:
    """后台线程运行隐藏 Win32 消息窗口，提供系统托盘图标与右键菜单。"""

    def __init__(self, tooltip, menu_items, on_double_click=None):
        """menu_items: [(label, callback), ...]；label 为 None 表示分隔线。"""
        self._tooltip = tooltip[:120]
        self._menu_items = list(menu_items)
        self._on_double_click = on_double_click
        self._hwnd = None
        self._hicon = None
        self._ico_path = None
        self._thread = None
        self._ready = threading.Event()
        self._state = "ok"
        self._wndproc = None

    def _load_icon_handle(self, state):
        user32, _kernel32, _shell32 = _configure_win32_api()
        rgb = STATUS_COLORS.get(state, STATUS_COLORS["ok"])
        data = build_status_ico(rgb)
        fd, path = tempfile.mkstemp(prefix="clash-tray-", suffix=".ico")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            hicon = user32.LoadImageW(
                None, path, IMAGE_ICON, 16, 16, LR_LOADFROMFILE
            )
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        return hicon

    def start(self):
        if os.name != "nt":
            return
        self._thread = threading.Thread(target=self._run_loop, name="win32-tray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def update(self, state="ok", tooltip=None):
        if os.name != "nt" or not self._hwnd:
            return
        user32, _kernel32, shell32 = _configure_win32_api()
        self._state = state
        if tooltip is not None:
            self._tooltip = tooltip[:120]
        new_icon = self._load_icon_handle(state)
        old_icon = self._hicon
        if new_icon:
            self._hicon = new_icon
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_ICON | NIF_TIP
        nid.hIcon = self._hicon or 0
        nid.szTip = self._tooltip
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
        if old_icon and old_icon != self._hicon:
            user32.DestroyIcon(old_icon)

    def stop(self):
        if os.name != "nt":
            return
        hwnd = self._hwnd
        if not hwnd:
            return
        self._hwnd = None
        try:
            user32, _kernel32, shell32 = _configure_win32_api()
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            thread = self._thread
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=1.5)
            # 兜底删除通知栏图标，防止残留幽灵图标。
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        except Exception:
            pass

    def _show_menu(self, hwnd):
        user32, _kernel32, _shell32 = _configure_win32_api()
        menu = user32.CreatePopupMenu()
        for idx, item in enumerate(self._menu_items, start=1001):
            label, _cb = normalize_menu_item(item)
            if label is None:
                user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            else:
                user32.AppendMenuW(menu, MF_STRING, idx, label)
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(hwnd)
        user32.TrackPopupMenu(menu, TPM_LEFTALIGN | TPM_BOTTOMALIGN, pt.x, pt.y, 0, hwnd, None)
        user32.PostMessageW(hwnd, WM_NULL, 0, 0)
        user32.DestroyMenu(menu)

    def _run_loop(self):
        user32, kernel32, shell32 = _configure_win32_api()

        def wnd_proc(hwnd, msg, wparam, lparam):
            if msg == WM_TRAYICON:
                if lparam == WM_LBUTTONDBLCLK and self._on_double_click:
                    self._on_double_click()
                elif lparam == WM_RBUTTONUP:
                    self._show_menu(hwnd)
                return 0
            if msg == WM_COMMAND:
                cmd_id = wparam & 0xFFFF
                index = cmd_id - 1001
                if 0 <= index < len(self._menu_items):
                    _label, cb = normalize_menu_item(self._menu_items[index])
                    if cb:
                        cb()
                return 0
            if msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                nid = NOTIFYICONDATAW()
                nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
                nid.hWnd = hwnd
                nid.uID = 1
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                if self._hicon:
                    user32.DestroyIcon(self._hicon)
                    self._hicon = None
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc = WNDPROC(wnd_proc)
        hinstance = kernel32.GetModuleHandleW(None)
        class_name = "ClashPlatformTrayWindow_%d" % os.getpid()

        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinstance
        wc.lpszClassName = class_name
        user32.RegisterClassW(ctypes.byref(wc))

        hwnd = user32.CreateWindowExW(
            0, class_name, "ClashPlatformTray", 0, 0, 0, 0, 0, 0, 0, hinstance, 0
        )
        self._hwnd = hwnd
        self._hicon = self._load_icon_handle(self._state)

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._hicon or 0
        nid.szTip = self._tooltip
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        self._ready.set()

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
