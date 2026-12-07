"""Finding and opening the editor, without Qt (the daemon uses this; so does the editor).

Each editor marks its window with a property named after its config file, so the
tray, the Start menu entry and `gui.py --replace` can find the editor of a config.

The daemon may run elevated (run_as_admin). An editor it started directly would be
elevated too: Explorer could not drop files on it, and an ordinary `gui.py --replace`
could not close it. So an elevated caller starts the editor with Explorer's token.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import logging
import os
import subprocess
import time
from pathlib import Path

import app_paths

log = logging.getLogger("gkeys.launcher")

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

_user32.GetPropW.restype = wt.HANDLE
_user32.GetPropW.argtypes = [wt.HWND, wt.LPCWSTR]
_user32.SetPropW.restype = wt.BOOL
_user32.SetPropW.argtypes = [wt.HWND, wt.LPCWSTR, wt.HANDLE]
_user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
_user32.IsWindow.argtypes = [wt.HWND]
_user32.IsIconic.argtypes = [wt.HWND]
_user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
_user32.SetForegroundWindow.argtypes = [wt.HWND]
_user32.GetShellWindow.restype = wt.HWND
_user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
_user32.AllowSetForegroundWindow.argtypes = [wt.DWORD]
_WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
_user32.EnumWindows.argtypes = [_WNDENUMPROC, wt.LPARAM]
_kernel32.OpenProcess.restype = wt.HANDLE
_kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
_kernel32.CloseHandle.argtypes = [wt.HANDLE]
_advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
_advapi32.DuplicateTokenEx.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, ctypes.c_int,
                                       ctypes.c_int, ctypes.POINTER(wt.HANDLE)]

WM_CLOSE = 0x0010
SW_RESTORE = 9
ASFW_ANY = 0xFFFFFFFF
PROCESS_QUERY_INFORMATION = 0x0400
TOKEN_DUPLICATE, TOKEN_QUERY, TOKEN_ASSIGN_PRIMARY = 0x0002, 0x0008, 0x0001
TOKEN_ADJUST_DEFAULT, TOKEN_ADJUST_SESSIONID = 0x0080, 0x0100
SECURITY_IMPERSONATION, TOKEN_PRIMARY = 2, 1
CREATE_UNICODE_ENVIRONMENT = 0x00000400
OPEN_DEBOUNCE_S = 3.0  # a double click must not start two editors


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR),
                ("lpTitle", wt.LPWSTR), ("dwX", wt.DWORD), ("dwY", wt.DWORD),
                ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD), ("dwXCountChars", wt.DWORD),
                ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD),
                ("dwFlags", wt.DWORD), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
                ("lpReserved2", ctypes.c_void_p), ("hStdInput", wt.HANDLE),
                ("hStdOutput", wt.HANDLE), ("hStdError", wt.HANDLE)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wt.HANDLE), ("hThread", wt.HANDLE),
                ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD)]


_advapi32.CreateProcessWithTokenW.argtypes = [
    wt.HANDLE, wt.DWORD, wt.LPCWSTR, wt.LPWSTR, wt.DWORD, ctypes.c_void_p, wt.LPCWSTR,
    ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION)]


# ---- finding editors ---------------------------------------------------------------


def instance_mark(config: str) -> str:
    """Window property that marks an editor of this config file."""
    key = os.path.normcase(os.path.abspath(config)).encode("utf-8")
    return "GKeyLightsEditor:" + hashlib.sha1(key).hexdigest()[:16]


def editor_windows(config: str) -> list[int]:
    mark, found = instance_mark(config), []

    def check(hwnd, _lparam):
        if _user32.GetPropW(hwnd, mark):
            found.append(hwnd)
        return True

    _user32.EnumWindows(_WNDENUMPROC(check), 0)
    return found


def close_editors(config: str, timeout: float = 15.0) -> bool:
    """Ask every open editor of this config to close, as if its close button was clicked
    (it saves a pending edit first). True once they are gone; False if one is still open,
    e.g. because it asks whether to drop a change it can't save."""
    windows = editor_windows(config)
    for hwnd in windows:
        _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    end = time.monotonic() + timeout
    while any(_user32.IsWindow(h) for h in windows):
        if time.monotonic() > end:
            return False
        time.sleep(0.1)
    return True


def focus(hwnd: int) -> None:
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, SW_RESTORE)
    _user32.SetForegroundWindow(hwnd)


# ---- starting the editor -----------------------------------------------------------


def run_as_shell_user(cmd: list[str], cwd: str | None = None) -> bool:
    """Start cmd with the token of Explorer's desktop window: not elevated, even when we
    are. Needs an elevated caller (SeImpersonatePrivilege). False if it couldn't."""
    shell = _user32.GetShellWindow()
    if not shell:
        return False
    pid = wt.DWORD()
    _user32.GetWindowThreadProcessId(shell, ctypes.byref(pid))
    proc = _kernel32.OpenProcess(PROCESS_QUERY_INFORMATION, False, pid.value)
    if not proc:
        return False
    token, primary = wt.HANDLE(), wt.HANDLE()
    try:
        if not _advapi32.OpenProcessToken(proc, TOKEN_DUPLICATE, ctypes.byref(token)):
            return False
        access = (TOKEN_QUERY | TOKEN_ASSIGN_PRIMARY | TOKEN_DUPLICATE
                  | TOKEN_ADJUST_DEFAULT | TOKEN_ADJUST_SESSIONID)
        if not _advapi32.DuplicateTokenEx(token, access, None, SECURITY_IMPERSONATION,
                                          TOKEN_PRIMARY, ctypes.byref(primary)):
            return False
        si = STARTUPINFOW(cb=ctypes.sizeof(STARTUPINFOW))
        pi = PROCESS_INFORMATION()
        line = ctypes.create_unicode_buffer(subprocess.list2cmdline(cmd))
        if not _advapi32.CreateProcessWithTokenW(primary, 0, None, line,
                                                 CREATE_UNICODE_ENVIRONMENT, None, cwd,
                                                 ctypes.byref(si), ctypes.byref(pi)):
            log.warning("CreateProcessWithTokenW failed (error %d)", ctypes.get_last_error())
            return False
        _kernel32.CloseHandle(pi.hThread)
        _kernel32.CloseHandle(pi.hProcess)
        return True
    finally:
        for h in (primary, token):
            if h:
                _kernel32.CloseHandle(h)
        _kernel32.CloseHandle(proc)


def is_elevated() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def start_detached(cmd: list[str], cwd: str | None = None) -> None:
    subprocess.Popen(cmd, cwd=cwd, close_fds=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=subprocess.DETACHED_PROCESS
                     | subprocess.CREATE_NEW_PROCESS_GROUP)


_last_open = 0.0


def open_editor(config: Path) -> str:
    """Bring the editor of this config to the front, or start one. Returns what it did:
    'focused', 'started' or 'waiting' (one was started a moment ago)."""
    global _last_open
    windows = editor_windows(str(config))
    if windows:
        focus(windows[0])
        return "focused"
    if time.monotonic() - _last_open < OPEN_DEBOUNCE_S:
        return "waiting"
    _last_open = time.monotonic()
    exe, args = app_paths.gui_launch_parts()
    cmd = [exe, *args, "--config", str(config)]
    cwd = str(Path(exe).parent)
    _user32.AllowSetForegroundWindow(ASFW_ANY)  # let the new window come to the front
    if is_elevated() and run_as_shell_user(cmd, cwd):
        log.info("Editor started (not elevated)")
        return "started"
    start_detached(cmd, cwd)
    log.info("Editor started")
    return "started"
