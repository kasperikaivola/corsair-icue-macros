"""Watches top-level windows: focus changes, finished moves, new windows, closed ones.

One thread owns the WinEvent hooks and its message loop; the hook callback only
queues (it runs for every location change on the desktop, the mouse pointer's too).
A worker thread turns the queue into calls:

    on_focus(hwnd)      a window came to the front (its root owner; 0 = none)
    on_moved(hwnd)      a window's position stayed put for `settle_s` after changing
                        (not within `fresh_s` of it opening: that's the program placing itself)
    on_new(hwnd)        a window nobody has seen before was shown, `new_delay_s` ago
    on_closed(hwnd)     a window was destroyed

Callbacks run on the worker thread, one at a time, so they may take a moment (moving
a window), but meanwhile no other events are handled. They must not raise.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import queue
import threading
import time

import arranger

log = logging.getLogger("gkeys.events")

user32 = ctypes.WinDLL("user32", use_last_error=True)  # own handle: own argtypes
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WINEVENTPROC = ctypes.WINFUNCTYPE(None, wt.HANDLE, wt.DWORD, wt.HWND, wt.LONG, wt.LONG,
                                  wt.DWORD, wt.DWORD)
WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

user32.SetWinEventHook.restype = wt.HANDLE
user32.SetWinEventHook.argtypes = [wt.DWORD, wt.DWORD, wt.HMODULE, WINEVENTPROC, wt.DWORD,
                                   wt.DWORD, wt.DWORD]
user32.UnhookWinEvent.argtypes = [wt.HANDLE]
user32.GetAncestor.restype = wt.HWND
user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
user32.GetForegroundWindow.restype = wt.HWND
user32.IsWindow.argtypes = [wt.HWND]
user32.IsWindowVisible.argtypes = [wt.HWND]
user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]

EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_OBJECT_DESTROY, EVENT_OBJECT_SHOW = 0x8001, 0x8002
EVENT_OBJECT_LOCATIONCHANGE = 0x800B
WINEVENT_OUTOFCONTEXT, WINEVENT_SKIPOWNPROCESS = 0x0, 0x2
OBJID_WINDOW, CHILDID_SELF = 0, 0
GA_ROOT, GA_ROOTOWNER = 2, 3
WM_QUIT = 0x0012

FOCUS, MOVED, SHOWN, CLOSED = "focus", "moved", "shown", "closed"


class WindowEvents:
    def __init__(self, on_focus=None, on_moved=None, on_new=None, on_closed=None, *,
                 settle_s: float = 0.8, new_delay_s: float = 1.0, fresh_s: float = 3.0,
                 clock=time.monotonic, is_top_level=None, known=None):
        self.on_focus, self.on_moved = on_focus, on_moved
        self.on_new, self.on_closed = on_new, on_closed
        self.settle_s, self.new_delay_s, self.fresh_s = settle_s, new_delay_s, fresh_s
        self.clock = clock
        self._is_top_level = is_top_level or _is_top_level
        self._initial = known  # tests: the windows that exist already
        self.queue: queue.SimpleQueue = queue.SimpleQueue()
        self._known: set[int] = set()  # windows that existed or were already shown
        self._shown_at: dict[int, float] = {}  # windows opened lately
        self._moving: dict[int, float] = {}  # hwnd -> last location change
        self._new: dict[int, float] = {}  # hwnd -> when it was shown
        self._tid = 0
        self._stop = threading.Event()
        self._proc = None  # keeps the ctypes callback alive while hooked

    # ---- threads ---------------------------------------------------------------

    def start(self) -> None:
        self._known = set(self._initial) if self._initial is not None else _top_level_windows()
        ready = threading.Event()
        threading.Thread(target=self._hook_loop, args=(ready,), name="winevents", daemon=True).start()
        ready.wait(5)
        threading.Thread(target=self._worker, name="winevents-worker", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        if self._tid:
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
        self.queue.put(None)

    def _callback(self, _hook, event, hwnd, id_object, id_child, _thread, _time):
        # Runs for every event of the hooked kinds on the desktop: keep it trivial.
        if hwnd and id_object == OBJID_WINDOW and id_child == CHILDID_SELF:
            self.queue.put((event, hwnd))

    def _hook_loop(self, ready: threading.Event) -> None:
        self._tid = kernel32.GetCurrentThreadId()
        msg = wt.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # create the message queue
        self._proc = WINEVENTPROC(self._callback)
        flags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS
        hooks = [user32.SetWinEventHook(lo, hi, None, self._proc, 0, 0, flags)
                 for lo, hi in ((EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND),
                                (EVENT_OBJECT_DESTROY, EVENT_OBJECT_SHOW),
                                (EVENT_OBJECT_LOCATIONCHANGE, EVENT_OBJECT_LOCATIONCHANGE))]
        if not all(hooks):
            log.error("SetWinEventHook failed (error %d)", ctypes.get_last_error())
        ready.set()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass  # out-of-context hooks are delivered while this thread waits for messages
        for h in hooks:
            if h:
                user32.UnhookWinEvent(h)

    def _worker(self) -> None:
        # the DPI awareness that coordinates are read with is per thread
        arranger.user32.SetThreadDpiAwarenessContext(
            ctypes.c_void_p(arranger.DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
        while not self._stop.is_set():
            timeout = self._next_due()
            try:
                item = self.queue.get(timeout=timeout)
            except queue.Empty:
                item = False
            if item is None:
                break
            try:
                if item:
                    self.handle(*item)
                self.due()
            except Exception:  # noqa: BLE001 - one bad event must not end the watching
                log.exception("window event failed")

    def _next_due(self) -> float | None:
        times = [t + self.settle_s for t in self._moving.values()]
        times += [t + self.new_delay_s for t in self._new.values()]
        if not times:
            return None
        return max(0.01, min(times) - self.clock())

    # ---- logic (tests drive these directly) -------------------------------------

    def handle(self, event: int, hwnd: int) -> None:
        now = self.clock()
        if event == EVENT_SYSTEM_FOREGROUND:
            root = user32.GetAncestor(hwnd, GA_ROOTOWNER) or hwnd
            self._call(self.on_focus, root)
        elif event == EVENT_OBJECT_LOCATIONCHANGE:
            if hwnd in self._moving or self._is_top_level(hwnd):
                self._moving[hwnd] = now
        elif event == EVENT_OBJECT_SHOW:
            if hwnd not in self._known and self._is_top_level(hwnd):
                self._known.add(hwnd)
                self._new[hwnd] = self._shown_at[hwnd] = now
        elif event == EVENT_OBJECT_DESTROY:
            if hwnd in self._known:
                self._known.discard(hwnd)
                for d in (self._moving, self._new, self._shown_at):
                    d.pop(hwnd, None)
                self._call(self.on_closed, hwnd)

    def due(self) -> None:
        """Report windows whose wait is over."""
        now = self.clock()
        for hwnd, t in list(self._new.items()):
            if now - t >= self.new_delay_s:
                del self._new[hwnd]
                self._moving.pop(hwnd, None)  # its own opening moves
                self._call(self.on_new, hwnd)
        for hwnd, t in list(self._moving.items()):
            if now - t >= self.settle_s:
                del self._moving[hwnd]
                shown = self._shown_at.get(hwnd)
                if shown is not None and now - shown < self.fresh_s:
                    continue
                self._call(self.on_moved, hwnd)
        for hwnd, t in list(self._shown_at.items()):
            if now - t >= self.fresh_s and hwnd not in self._new:
                del self._shown_at[hwnd]

    def _call(self, fn, hwnd: int) -> None:
        if fn is not None:
            try:
                fn(hwnd)
            except Exception:  # noqa: BLE001
                log.exception("window event handler failed")


def _is_top_level(hwnd: int) -> bool:
    return bool(user32.IsWindow(hwnd)) and user32.GetAncestor(hwnd, GA_ROOT) == hwnd


def _top_level_windows() -> set[int]:
    out: set[int] = set()

    def cb(h, _lp):
        out.add(h)
        return True

    proc = WNDENUMPROC(cb)
    user32.EnumWindows(proc, 0)
    return out
