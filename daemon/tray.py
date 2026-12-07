"""The daemon's icon in the notification area (plain Win32: the daemon has no Qt).

Click: open the editor. Right click: a menu with Open editor, Restart daemon and Quit.
The tooltip shows the daemon's state (status() is asked every few seconds).

Everything Win32 happens on the tray's own thread, which owns a hidden window and
its message loop. Menu choices run on a new thread each, because Restart and Quit
end up stopping this thread.

When the daemon is elevated, Explorer (not elevated) can't post to our window by
default; the window lets the icon's messages through (ChangeWindowMessageFilterEx).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import threading
from pathlib import Path

log = logging.getLogger("gkeys.tray")

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON), ("hCursor", wt.HANDLE),
                ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON)]


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT),
                ("uFlags", wt.UINT), ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON),
                ("szTip", wt.WCHAR * 128), ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD),
                ("szInfo", wt.WCHAR * 256), ("uVersion", wt.UINT),
                ("szInfoTitle", wt.WCHAR * 64), ("dwInfoFlags", wt.DWORD),
                ("guidItem", GUID), ("hBalloonIcon", wt.HICON)]


def _sig(fn, restype, *argtypes):
    fn.restype, fn.argtypes = restype, list(argtypes)


_sig(user32.RegisterClassExW, wt.ATOM, ctypes.POINTER(WNDCLASSEXW))
_sig(user32.UnregisterClassW, wt.BOOL, wt.LPCWSTR, wt.HINSTANCE)
_sig(user32.CreateWindowExW, wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int,
     ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID)
_sig(user32.DestroyWindow, wt.BOOL, wt.HWND)
_sig(user32.DefWindowProcW, LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_sig(user32.PostMessageW, wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_sig(user32.PostQuitMessage, None, ctypes.c_int)
_sig(user32.GetMessageW, wt.BOOL, ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
_sig(user32.TranslateMessage, wt.BOOL, ctypes.POINTER(wt.MSG))
_sig(user32.DispatchMessageW, LRESULT, ctypes.POINTER(wt.MSG))
_sig(user32.RegisterWindowMessageW, wt.UINT, wt.LPCWSTR)
_sig(user32.ChangeWindowMessageFilterEx, wt.BOOL, wt.HWND, wt.UINT, wt.DWORD, ctypes.c_void_p)
_sig(user32.CreatePopupMenu, wt.HMENU)
_sig(user32.AppendMenuW, wt.BOOL, wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR)
_sig(user32.SetMenuDefaultItem, wt.BOOL, wt.HMENU, wt.UINT, wt.UINT)
_sig(user32.TrackPopupMenu, wt.BOOL, wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int,
     ctypes.c_int, wt.HWND, ctypes.c_void_p)
_sig(user32.DestroyMenu, wt.BOOL, wt.HMENU)
_sig(user32.SetForegroundWindow, wt.BOOL, wt.HWND)
_sig(user32.GetCursorPos, wt.BOOL, ctypes.POINTER(wt.POINT))
_sig(user32.SetTimer, ctypes.c_size_t, wt.HWND, ctypes.c_size_t, wt.UINT, ctypes.c_void_p)
_sig(user32.LoadImageW, wt.HANDLE, wt.HINSTANCE, wt.LPCWSTR, wt.UINT, ctypes.c_int,
     ctypes.c_int, wt.UINT)
_sig(user32.LoadIconW, wt.HICON, wt.HINSTANCE, ctypes.c_void_p)
_sig(user32.DestroyIcon, wt.BOOL, wt.HICON)
_sig(user32.GetSystemMetrics, ctypes.c_int, ctypes.c_int)
_sig(shell32.Shell_NotifyIconW, wt.BOOL, wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW))
_sig(kernel32.GetModuleHandleW, wt.HMODULE, wt.LPCWSTR)
_sig(kernel32.GetCurrentThreadId, wt.DWORD)

WM_DESTROY, WM_CLOSE, WM_TIMER, WM_NULL = 0x0002, 0x0010, 0x0113, 0x0000
WM_CONTEXTMENU, WM_APP = 0x007B, 0x8000
WM_TRAY = WM_APP + 1
NIN_SELECT, NIN_KEYSELECT = 0x0400, 0x0401
NIM_ADD, NIM_MODIFY, NIM_DELETE, NIM_SETVERSION = 0, 1, 2, 4
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_SHOWTIP = 0x1, 0x2, 0x4, 0x80
NOTIFYICON_VERSION_4 = 4
MSGFLT_ALLOW = 1
MF_STRING, MF_SEPARATOR, MF_GRAYED = 0x0, 0x800, 0x1
TPM_RIGHTBUTTON, TPM_RETURNCMD, TPM_NONOTIFY = 0x2, 0x100, 0x80
IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10
SM_CXSMICON, SM_CYSMICON = 49, 50
IDI_APPLICATION = 32512
TIMER_ID, TIMER_MS = 1, 4000

OPEN, RESTART, QUIT = 1, 2, 3
CLASS_NAME = "GKeyLightsTray"


def _loword(v: int) -> int:
    return v & 0xFFFF


class Tray:
    def __init__(self, icon: Path | None, on_open, on_restart, on_quit, status=None,
                 title: str = "G-Key Lights"):
        self.icon_path, self.title = icon, title
        self.on_open, self.on_restart, self.on_quit = on_open, on_restart, on_quit
        self.status = status  # () -> str, for the tooltip
        self.hwnd = None
        self._hicon = None
        self._own_icon = False
        self._tip = ""
        self._proc = WNDPROC(self._wndproc)  # kept alive as long as the window
        self._taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self.shown = False

    def start(self) -> bool:
        """Show the icon. False if it could not be added (no taskbar, e.g. a service)."""
        self._thread = threading.Thread(target=self._run, name="tray", daemon=True)
        self._thread.start()
        self._ready.wait(5)
        return self.shown

    def stop(self) -> None:
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)

    # ---- the tray thread --------------------------------------------------------

    def _run(self) -> None:
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSEXW(cbSize=ctypes.sizeof(WNDCLASSEXW), lpfnWndProc=self._proc,
                         hInstance=hinst, lpszClassName=CLASS_NAME)
        user32.RegisterClassExW(ctypes.byref(wc))  # fails harmlessly if already registered
        # a real (hidden) top-level window: message-only windows miss TaskbarCreated
        self.hwnd = user32.CreateWindowExW(0, CLASS_NAME, self.title, 0, 0, 0, 0, 0,
                                           None, None, hinst, None)
        if not self.hwnd:
            log.error("Tray window failed (error %d)", ctypes.get_last_error())
            self._ready.set()
            return
        for msg in (WM_TRAY, self._taskbar_created):
            user32.ChangeWindowMessageFilterEx(self.hwnd, msg, MSGFLT_ALLOW, None)
        self._load_icon()
        self.shown = self._add()
        user32.SetTimer(self.hwnd, TIMER_ID, TIMER_MS, None)
        self._ready.set()
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        if self._hicon and self._own_icon:
            user32.DestroyIcon(self._hicon)
        user32.UnregisterClassW(CLASS_NAME, hinst)

    def _load_icon(self) -> None:
        cx, cy = user32.GetSystemMetrics(SM_CXSMICON), user32.GetSystemMetrics(SM_CYSMICON)
        if self.icon_path and Path(self.icon_path).exists():
            self._hicon = user32.LoadImageW(None, str(self.icon_path), IMAGE_ICON, cx, cy,
                                            LR_LOADFROMFILE)
            self._own_icon = bool(self._hicon)
        if not self._hicon:
            log.warning("Tray icon %s not loaded; using the default", self.icon_path)
            self._hicon = user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))

    def _data(self, flags: int) -> NOTIFYICONDATAW:
        d = NOTIFYICONDATAW(cbSize=ctypes.sizeof(NOTIFYICONDATAW), hWnd=self.hwnd, uID=1,
                            uFlags=flags, uCallbackMessage=WM_TRAY, hIcon=self._hicon)
        d.szTip = self._tip_text()[:127]
        return d

    def _tip_text(self) -> str:
        text = self.title
        if self.status:
            try:
                if extra := self.status():
                    text = f"{self.title}\n{extra}"
            except Exception:  # noqa: BLE001 - a tooltip must not take the tray down
                log.exception("tray status failed")
        self._tip = text
        return text

    def _add(self) -> bool:
        d = self._data(NIF_MESSAGE | NIF_ICON | NIF_TIP | NIF_SHOWTIP)
        if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(d)):
            log.warning("Tray icon could not be added")
            return False
        d.uVersion = NOTIFYICON_VERSION_4
        shell32.Shell_NotifyIconW(NIM_SETVERSION, ctypes.byref(d))
        return True

    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_TRAY:
                event = _loword(lparam)
                if event in (NIN_SELECT, NIN_KEYSELECT):
                    self._run_command(OPEN)
                elif event == WM_CONTEXTMENU:
                    self._menu()
                return 0
            if msg == self._taskbar_created and msg:  # Explorer restarted: show it again
                self.shown = self._add()
                return 0
            if msg == WM_TIMER and wparam == TIMER_ID:
                old = self._tip
                d = self._data(NIF_TIP | NIF_SHOWTIP)
                if self._tip != old:
                    shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(d))
                return 0
            if msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                d = self._data(0)
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(d))
                self.shown = False
                self.hwnd = None
                user32.PostQuitMessage(0)
                return 0
        except Exception:  # noqa: BLE001 - never let an exception unwind into Windows
            log.exception("tray message %#x failed", msg)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _menu(self) -> None:
        menu = user32.CreatePopupMenu()
        try:
            user32.AppendMenuW(menu, MF_STRING, OPEN, "Open editor")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, RESTART, "Restart daemon")
            user32.AppendMenuW(menu, MF_STRING, QUIT, "Quit G-Key Lights")
            user32.SetMenuDefaultItem(menu, OPEN, 0)
            pt = wt.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            # without this the menu doesn't close when clicking elsewhere
            user32.SetForegroundWindow(self.hwnd)
            cmd = user32.TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
                                        pt.x, pt.y, 0, self.hwnd, None)
            user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        finally:
            user32.DestroyMenu(menu)
        if cmd:
            self._run_command(cmd)

    def _run_command(self, cmd: int) -> None:
        fn = {OPEN: self.on_open, RESTART: self.on_restart, QUIT: self.on_quit}.get(cmd)
        if fn is None:
            return

        def run():
            try:
                fn()
            except Exception:  # noqa: BLE001
                log.exception("tray command %d failed", cmd)

        threading.Thread(target=run, name="tray-command", daemon=True).start()
