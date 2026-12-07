"""Remember where windows were for each monitor setup, and put them back when it returns.

When DisplayPort monitors sleep or a TV is switched off/on, Windows removes monitors and piles
their windows onto the remaining screens; when the monitors come back the windows stay piled.
`DisplayRestore` polls the set of active monitors (a "setup", see `fingerprint`), snapshots every
window while the setup has been steady, and after a change back to a known setup (and a short
settle time) moves the windows to where that snapshot had them.

Coordinates: `WinState.frame` is the visible bounds in screen coordinates; `normal` is
`rcNormalPosition`, which is in *workspace* coordinates (relative to the work area's top-left, so
it differs from screen coordinates when the taskbar is on the left/top). Non-maximized windows are
compared and restored by `frame`; `normal` is only used for maximized and minimized windows and
converted with `_workspace_to_screen` where it must become a screen rect.

    python display_restore.py --list     # current setup and window capture (moves nothing)
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import ctypes.wintypes as wt
import json
import logging
import os
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

import arranger
from arranger import Rect, user32

log = logging.getLogger("gkeys.displays")

TOLERANCE_PX = 4  # a window within this of its saved rect is "there"
SAVE_REFRESH_S = 60.0  # rewrite the file at least this often so its snapshot time stays current
SW_SHOWMINNOACTIVE = 7
LOCK_TIMEOUT_S = 30.0

# SetWindowPlacement is not declared in arranger; a private handle keeps its signature to ourselves.
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SetWindowPlacement.restype = wt.BOOL
_user32.SetWindowPlacement.argtypes = [wt.HWND, ctypes.c_void_p]
_user32.GetShellWindow.restype = wt.HWND
_user32.GetShellWindow.argtypes = []

Display = tuple[str, str, Rect]


@contextlib.contextmanager
def _dpi_aware():
    """Per-monitor-v2 awareness on this thread, so rects are real pixels whoever calls."""
    old = user32.SetThreadDpiAwarenessContext(
        ctypes.c_void_p(arranger.DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    try:
        yield
    finally:
        if old:
            user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(old))


def current_displays() -> list[Display]:
    """(model, instance, monitor rect) of each active monitor, sorted."""
    found: list[Display] = []

    def cb(h, _hdc, _rc, _lp):
        mi = arranger.MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(mi)
        if user32.GetMonitorInfoW(h, ctypes.byref(mi)):
            model, inst = arranger._monitor_id(mi.szDevice)
            found.append((model, inst, arranger._rect(mi.rcMonitor)))
        return True

    proc = arranger.MONITORENUMPROC(cb)
    with _dpi_aware():
        user32.EnumDisplayMonitors(None, None, proc, 0)
    return sorted(found)


def fingerprint(displays) -> str:
    """Stable text key for a monitor setup: 'DEL4080/inst@0,0,2560,1440|...'; '' for none."""
    return "|".join(f"{m}/{i}@{','.join(map(str, r))}" for m, i, r in sorted(displays))


def _session_id() -> str:
    """Changes when the desktop session does (logon, reboot, explorer restart): window handles
    saved under another id may belong to different windows now."""
    return hex(_user32.GetShellWindow() or 0)


# ---- windows ----------------------------------------------------------------


@dataclass
class WinState:
    hwnd: int
    process: str
    cls: str
    title: str
    normal: Rect  # rcNormalPosition (workspace coordinates)
    frame: Rect  # visible bounds (screen coordinates); == normal when minimized
    maximized: bool
    minimized: bool
    resizable: bool  # WS_THICKFRAME

    def label(self) -> str:
        t = self.title if len(self.title) <= 48 else self.title[:45] + "..."
        return f"{self.process} '{t}'"


def _placement(hwnd) -> arranger.WINDOWPLACEMENT | None:
    wp = arranger.WINDOWPLACEMENT()
    wp.length = ctypes.sizeof(wp)
    return wp if user32.GetWindowPlacement(hwnd, ctypes.byref(wp)) else None


def capture() -> list[WinState]:
    """Every top-level window worth restoring, on all monitors (managed or not)."""
    hwnds: list[int] = []

    def cb(h, _lp):
        hwnds.append(h)
        return True

    proc = arranger.WNDENUMPROC(cb)
    out: list[WinState] = []
    own_pid = os.getpid()
    with _dpi_aware():
        user32.EnumWindows(proc, 0)
        for h in hwnds:
            if not user32.IsWindowVisible(h) or user32.GetWindow(h, arranger.GW_OWNER):
                continue
            ex = user32.GetWindowLongW(h, arranger.GWL_EXSTYLE) & 0xFFFFFFFF
            if ex & (arranger.WS_EX_TOOLWINDOW | arranger.WS_EX_NOACTIVATE | arranger.WS_EX_TRANSPARENT):
                continue
            if arranger.is_cloaked(h):
                continue
            title, cls = arranger.window_text(h), arranger.class_name(h)
            if not title or cls in arranger.IGNORE_CLASSES:
                continue
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
            if pid.value == own_pid:
                continue
            wp = _placement(h)
            if wp is None:
                continue
            normal = arranger._rect(wp.rcNormalPosition)
            minimized = bool(user32.IsIconic(h))
            frame = normal if minimized else arranger.frame_rect(h)
            if frame[2] <= frame[0] or frame[3] <= frame[1]:
                continue
            style = user32.GetWindowLongW(h, arranger.GWL_STYLE) & 0xFFFFFFFF
            out.append(WinState(h, arranger.process_name(h), cls, title, normal, frame,
                                False if minimized else bool(user32.IsZoomed(h)), minimized,
                                bool(style & arranger.WS_THICKFRAME)))
    return out


# ---- deciding what to move ------------------------------------------------------


def _differs(saved: WinState, live: WinState) -> bool:
    if live.minimized:  # only its restored rect can be fixed (workspace coordinates both)
        return not arranger.close(saved.normal, live.normal, TOLERANCE_PX)
    if saved.maximized != live.maximized:
        return True
    if not live.resizable:  # size is not ours to change
        return not arranger.close(saved.frame[:2] * 2, live.frame[:2] * 2, TOLERANCE_PX)
    return not arranger.close(saved.frame, live.frame, TOLERANCE_PX)


def plan_restore(saved: list[WinState], live: dict[int, WinState], snapshot_time: float,
                 user_moved=None) -> list[tuple[WinState, WinState]]:
    """The (saved, live) pairs that should be moved back. Pure: no Win32."""
    out = []
    for s in saved:
        w = live.get(s.hwnd)
        if w is None:  # gone, or no longer a window worth restoring (e.g. cloaked)
            continue
        if w.process.lower() != s.process.lower() or w.cls != s.cls:
            continue  # the handle was reused by another window
        if s.minimized:
            continue  # no useful rect to fight for
        if user_moved is not None:
            t = user_moved(s.hwnd)
            if t is not None and t > snapshot_time:
                continue  # the user placed it themselves since
        if _differs(s, w):
            out.append((s, w))
    return out


def _target(s: WinState, live: WinState) -> str:
    if live.minimized:
        return f"{s.normal} (stays minimized)"
    if s.maximized:
        return f"{s.normal} maximized"
    return f"{s.frame}"


def _workspace_to_screen(rect: Rect) -> Rect:
    """rcNormalPosition is relative to the monitor's work area; shift it to screen coordinates."""
    r = wt.RECT(*rect)
    hmon = user32.MonitorFromRect(ctypes.byref(r), arranger.MONITOR_DEFAULTTONEAREST)
    mi = arranger.MONITORINFOEXW()
    mi.cbSize = ctypes.sizeof(mi)
    if not hmon or not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        return rect
    dx, dy = mi.rcWork.left - mi.rcMonitor.left, mi.rcWork.top - mi.rcMonitor.top
    return (rect[0] + dx, rect[1] + dy, rect[2] + dx, rect[3] + dy)


def _apply_win32(pairs: list[tuple[WinState, WinState]]) -> int:
    moved = 0
    with _dpi_aware():
        for s, live in pairs:
            h = live.hwnd
            arranger.OWN_MOVES[h] = time.monotonic()  # not a move the user made
            try:
                if user32.IsHungAppWindow(h):
                    log.warning("restore: skip (not responding): %s", live.label())
                    continue
                if live.minimized:  # fix the rect it will come back to, stay minimized
                    wp = _placement(h)
                    if wp is None:
                        continue
                    wp.showCmd = SW_SHOWMINNOACTIVE
                    wp.rcNormalPosition = wt.RECT(*s.normal)
                    ok = bool(_user32.SetWindowPlacement(h, ctypes.byref(wp)))
                elif not live.resizable:  # position only, keep the size
                    outer, frame = arranger.window_rect(h), arranger.frame_rect(h)
                    ok = bool(user32.SetWindowPos(
                        h, None, s.frame[0] - (frame[0] - outer[0]), s.frame[1] - (frame[1] - outer[1]),
                        0, 0, arranger.SWP_NOSIZE | arranger.SWP_NOZORDER | arranger.SWP_NOACTIVATE))
                else:
                    # a maximized window is placed on its restored rect, then maximized there
                    rect = _workspace_to_screen(s.normal) if s.maximized else s.frame
                    w = arranger.Win(h, live.title, live.cls, live.process, 0, live.frame,
                                     live.maximized, None, minimized=live.minimized)
                    ok = arranger.move_window(w, rect, s.maximized)
                moved += bool(ok)
                if not ok:
                    log.warning("restore: could not move %s", live.label())
            except Exception:
                log.exception("restore: %s", live.label())
            arranger.OWN_MOVES[h] = time.monotonic()
    return moved


# ---- the watcher ----------------------------------------------------------------


class DisplayRestore:
    def __init__(self, path: Path | None = None, *, settle_s: float = 3.0, stable_s: float = 10.0,
                 capture_every_s: float = 5.0, poll_s: float = 2.0, max_setups: int = 8,
                 user_moved: Callable[[int], float | None] | None = None,
                 lock: threading.Lock | None = None,
                 displays=current_displays, capture=capture, apply=None,
                 clock=time.time):
        self.path, self.settle_s, self.stable_s = path, settle_s, stable_s
        self.capture_every_s, self.poll_s, self.max_setups = capture_every_s, poll_s, max_setups
        self.user_moved, self.lock, self.apply, self._clock = user_moved, lock, apply, clock
        self._displays, self._capture = displays, capture
        self.current = ""
        self.enabled = True
        self._mu = threading.RLock()  # guards the fields below; tick(), stable() and restore() meet here
        self._seen = False
        self._changed_at = 0.0
        self._pending = False
        self._last_capture = float("-inf")
        self._snapshots: dict[str, dict] = {}  # fp -> {"time", "used", "windows": [WinState]}
        self._saved_sig: tuple | None = None
        self._saved_at = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._load()

    # -- thread --

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="displays", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t and t is not threading.current_thread():
            t.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("display tick failed")
            self._stop.wait(self.poll_s)

    # -- one step --

    def _on_change(self, fp: str, now: float, may_restore: bool) -> None:
        with self._mu:
            known = fp in self._snapshots
            log.info("monitor setup: %s%s", fp or "(none)", " (known)" if known else " (new)")
            self.current, self._changed_at = fp, now
            self._pending = may_restore and known and bool(fp)
            if known:
                self._snapshots[fp]["used"] = now

    def tick(self) -> None:
        now = self._clock()
        fp = fingerprint(self._displays())
        if not self._seen:  # daemon just (re)started: windows are where the user wants them
            self._seen = True
            self._on_change(fp, now, may_restore=False)
            return
        if fp != self.current:
            self._on_change(fp, now, may_restore=True)  # each change resets the settle clock
            return
        with self._mu:
            pending, since = self._pending, now - self._changed_at
            due = not pending and since >= self.stable_s and now - self._last_capture >= self.capture_every_s
        if pending and since >= self.settle_s:
            if self.enabled:
                self.restore()
            with self._mu:
                self._pending = False
        elif due and fp:
            states = self._capture()
            fp2 = fingerprint(self._displays())
            if fp2 != fp:  # the setup changed while we looked: those windows are mid-shuffle
                self._on_change(fp2, self._clock(), may_restore=True)
                return
            self._store(fp, states, now)

    def _store(self, fp: str, states: list[WinState], now: float) -> None:
        with self._mu:
            self._last_capture = now
            self._snapshots[fp] = {"time": now, "used": now, "windows": states}
            while len(self._snapshots) > self.max_setups:
                oldest = min((k for k in self._snapshots if k != fp),
                             key=lambda k: self._snapshots[k]["used"])
                log.info("forgetting monitor setup: %s", oldest)
                del self._snapshots[oldest]
        self._save(now)

    def stable(self) -> bool:
        """True when the setup has not changed for stable_s and nothing awaits restoring. The window
        learner uses it to ignore moves Windows makes during a monitor change."""
        try:
            fp = fingerprint(self._displays())
        except Exception:
            return False
        with self._mu:
            return (fp == self.current and not self._pending
                    and self._clock() - self._changed_at >= self.stable_s)

    # -- restoring --

    def restore(self, dry_run: bool = False) -> list[str]:
        """Put the current setup's windows back where its snapshot had them."""
        with self._mu:
            snap = self._snapshots.get(self.current)
            if snap is None:
                log.info("restore: no snapshot for %s", self.current or "(none)")
                return []
            saved, snap_time = list(snap["windows"]), snap["time"]
            if not dry_run:
                self._pending = False
        got = self.lock is None or dry_run or self.lock.acquire(timeout=LOCK_TIMEOUT_S)
        if not got:
            log.warning("restore: the arranger holds the lock, skipping")
            return []
        try:
            live = {w.hwnd: w for w in self._capture()}
            pairs = plan_restore(saved, live, snap_time, self.user_moved)
            actions = [f"{l.label()} -> {_target(s, l)}" for s, l in pairs]
            for a in actions:
                log.info("%srestore: %s", "[dry run] " if dry_run else "", a)
            moved = 0
            if not dry_run and pairs:
                moved = self._do_apply(pairs)
            log.info("restore: %d windows saved, %d %s", len(saved), len(pairs) if dry_run else moved,
                     "to move" if dry_run else "moved")
            return actions
        finally:
            if got and self.lock is not None and not dry_run:
                self.lock.release()

    def _do_apply(self, pairs: list[tuple[WinState, WinState]]) -> int:
        if self.apply is not None:
            self.apply(pairs)
            return len(pairs)
        fg = user32.GetForegroundWindow()
        moved = _apply_win32(pairs)
        # restoring or maximizing a window takes the focus: give it back
        if fg and not user32.IsIconic(fg) and user32.GetForegroundWindow() != fg:
            user32.SetForegroundWindow(fg)
        return moved

    def snapshot_info(self) -> dict:
        with self._mu:
            return {fp: {"time": s["time"], "windows": len(s["windows"])}
                    for fp, s in self._snapshots.items()}

    # -- persistence --

    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text("utf-8"))
            if data.get("session") != _session_id():
                log.info("display snapshots are from another session, ignored")
                return
            for fp, s in data["setups"].items():
                wins = [WinState(**{**w, "normal": tuple(w["normal"]), "frame": tuple(w["frame"])})
                        for w in s["windows"]]
                self._snapshots[fp] = {"time": float(s["time"]), "used": float(s.get("used", s["time"])),
                                       "windows": wins}
            self._saved_sig = self._signature()
            log.info("loaded %d monitor setups from %s", len(self._snapshots), self.path)
        except Exception as e:
            log.warning("can't read %s (%s), starting empty", self.path, e)
            self._snapshots.clear()

    def _signature(self) -> tuple:
        # titles change constantly (browser tabs); they are not worth a rewrite
        return tuple((fp, tuple((w.hwnd, w.normal, w.frame, w.maximized, w.minimized)
                                for w in s["windows"])) for fp, s in sorted(self._snapshots.items()))

    def _save(self, now: float) -> None:
        if not self.path:
            return
        with self._mu:
            sig = self._signature()
            if sig == self._saved_sig and now - self._saved_at < SAVE_REFRESH_S:
                return
            data = {"version": 1, "session": _session_id(), "setups": {
                fp: {"time": s["time"], "used": s["used"], "windows": [asdict(w) for w in s["windows"]]}
                for fp, s in self._snapshots.items()}}
            self._saved_sig, self._saved_at = sig, now
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent,
                                             suffix=".tmp", delete=False) as f:
                tmp = f.name
                json.dump(data, f)
            os.replace(tmp, self.path)
        except Exception as e:
            log.warning("can't save %s: %s", self.path, e)
            if tmp:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--list", action="store_true", help="print the monitor setup and windows (moves nothing)")
    args = ap.parse_args()
    if not args.list:
        ap.print_help()
        return
    sys.stdout.reconfigure(errors="replace")  # titles hold characters the console code page lacks
    displays = current_displays()
    print("fingerprint:", fingerprint(displays) or "(none)")
    for model, inst, rect in displays:
        print(f"  monitor {model}/{inst} {rect}")
    wins = capture()
    print(f"{len(wins)} windows:")
    for w in wins:
        flags = ("max " if w.maximized else "") + ("min " if w.minimized else "") + \
                ("" if w.resizable else "fixed")
        print(f"  {w.hwnd:#010x} {w.label()} [{w.cls}] frame={w.frame} normal={w.normal} {flags}".rstrip())


if __name__ == "__main__":
    main()
