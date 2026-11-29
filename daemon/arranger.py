"""Tidy desktop windows into FancyZones zones across all monitors.

FancyZones has no API for "put window X in zone N", so this reads FancyZones'
own layout files (the FancyZones editor stays the source of truth for zone
geometry) and moves windows itself with SetWindowPos.

Goal: every window visible, moving as few windows as possible.

 1. Settled windows - already filling a zone, a block of adjacent zones, or
    maximized, and not covered by another settled window - stay where they are.
 2. Every other window, highest priority first, takes a free zone: its rule's
    preferred monitor(s) first, then `fill_order`.
 3. A preferred monitor that's full first makes a multi-zone window there give
    up all but one zone. If there's still no room, the same happens on any monitor.
 4. Still no room -> overlap. A window with higher priority than the
    lowest-priority window on screen takes that window's slot (the loser stays put,
    now behind it). Otherwise it is stacked behind a window of the same app, or
    behind the lowest-priority window.
 5. Monitors with `spans` re-flow when few windows land there (e.g. 1 window ->
    maximized, 2 -> 2/3 + 1/3), choosing the mapping that moves the fewest windows.

Standalone:
    python arranger.py --list       # monitors, zones, windows and where they sit
    python arranger.py --dry-run    # print the plan, move nothing
    python arranger.py              # tidy now
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import fnmatch
import itertools
import json
import logging
import math
import os
import re
import threading
import uuid
import winreg
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("gkeys.arrange")

Rect = tuple[int, int, int, int]  # left, top, right, bottom

FZ_DIR = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "PowerToys" / "FancyZones"

# ---- Win32 ------------------------------------------------------------------

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")

WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM
)


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", wt.RECT),
        ("rcWork", wt.RECT),
        ("dwFlags", wt.DWORD),
        ("szDevice", wt.WCHAR * 32),
    ]


class DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("DeviceName", wt.WCHAR * 32),
        ("DeviceString", wt.WCHAR * 128),
        ("StateFlags", wt.DWORD),
        ("DeviceID", wt.WCHAR * 128),
        ("DeviceKey", wt.WCHAR * 128),
    ]


def _sig(fn, restype, *argtypes):
    fn.restype, fn.argtypes = restype, list(argtypes)


_sig(user32.EnumWindows, wt.BOOL, WNDENUMPROC, wt.LPARAM)
_sig(user32.EnumDisplayMonitors, wt.BOOL, wt.HDC, ctypes.c_void_p, MONITORENUMPROC, wt.LPARAM)
_sig(user32.GetMonitorInfoW, wt.BOOL, wt.HMONITOR, ctypes.c_void_p)
_sig(user32.EnumDisplayDevicesW, wt.BOOL, wt.LPCWSTR, wt.DWORD, ctypes.c_void_p, wt.DWORD)
_sig(user32.MonitorFromWindow, wt.HMONITOR, wt.HWND, wt.DWORD)
_sig(user32.IsWindowVisible, wt.BOOL, wt.HWND)
_sig(user32.IsIconic, wt.BOOL, wt.HWND)
_sig(user32.IsZoomed, wt.BOOL, wt.HWND)
_sig(user32.IsHungAppWindow, wt.BOOL, wt.HWND)
_sig(user32.GetWindow, wt.HWND, wt.HWND, wt.UINT)
_sig(user32.GetWindowLongW, wt.LONG, wt.HWND, ctypes.c_int)
_sig(user32.GetWindowTextLengthW, ctypes.c_int, wt.HWND)
_sig(user32.GetWindowTextW, ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int)
_sig(user32.GetClassNameW, ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int)
_sig(user32.GetWindowRect, wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT))
_sig(user32.GetWindowThreadProcessId, wt.DWORD, wt.HWND, ctypes.POINTER(wt.DWORD))
_sig(user32.SetWindowPos, wt.BOOL, wt.HWND, wt.HWND,
     ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT)
_sig(user32.ShowWindow, wt.BOOL, wt.HWND, ctypes.c_int)
_sig(user32.RegisterHotKey, wt.BOOL, wt.HWND, ctypes.c_int, wt.UINT, wt.UINT)
_sig(user32.UnregisterHotKey, wt.BOOL, wt.HWND, ctypes.c_int)
_sig(user32.GetMessageW, wt.BOOL, ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
_sig(user32.PostThreadMessageW, wt.BOOL, wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM)
_sig(user32.SetThreadDpiAwarenessContext, ctypes.c_void_p, ctypes.c_void_p)
_sig(dwmapi.DwmGetWindowAttribute, ctypes.c_long, wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD)
_sig(kernel32.OpenProcess, wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_sig(kernel32.QueryFullProcessImageNameW, wt.BOOL, wt.HANDLE, wt.DWORD, wt.LPWSTR,
     ctypes.POINTER(wt.DWORD))
_sig(kernel32.CloseHandle, wt.BOOL, wt.HANDLE)
_sig(kernel32.ProcessIdToSessionId, wt.BOOL, wt.DWORD, ctypes.POINTER(wt.DWORD))
_sig(kernel32.GetCurrentThreadId, wt.DWORD)

GWL_STYLE, GWL_EXSTYLE, GW_OWNER = -16, -20, 4
WS_CAPTION, WS_THICKFRAME = 0x00C00000, 0x00040000
WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x00000080, 0x08000000
DWMWA_EXTENDED_FRAME_BOUNDS, DWMWA_CLOAKED = 9, 14
MONITOR_DEFAULTTONEAREST = 2
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER = 0x1, 0x2, 0x4
SWP_NOACTIVATE, SWP_NOOWNERZORDER = 0x10, 0x200
SW_MAXIMIZE, SW_SHOWNOACTIVATE = 3, 4
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
EDD_GET_DEVICE_INTERFACE_NAME, DISPLAY_DEVICE_ACTIVE = 1, 1
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
WM_HOTKEY, WM_QUIT = 0x0312, 0x0012
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000

# Shell surfaces and other windows that are never "app windows".
IGNORE_CLASSES = {
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
    "Windows.UI.Core.CoreWindow", "ApplicationManager_ImmersiveShellWindow",
}


def _rect(r: wt.RECT) -> Rect:
    return (r.left, r.top, r.right, r.bottom)


def window_rect(hwnd) -> Rect:
    r = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return _rect(r)


def frame_rect(hwnd) -> Rect:
    """Visible bounds, without Windows 10's invisible resize borders."""
    r = wt.RECT()
    if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS,
                                    ctypes.byref(r), ctypes.sizeof(r)) == 0:
        return _rect(r)
    return window_rect(hwnd)


def is_cloaked(hwnd) -> bool:
    """Cloaked = on another virtual desktop, or a suspended UWP shell window."""
    v = wt.DWORD()
    ok = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(v), ctypes.sizeof(v))
    return ok == 0 and v.value != 0


def window_text(hwnd) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def class_name(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def process_name(hwnd) -> str:
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name
        return ""
    finally:
        kernel32.CloseHandle(h)


# ---- geometry ---------------------------------------------------------------


def area(r: Rect) -> int:
    return max(0, r[2] - r[0]) * max(0, r[3] - r[1])


def intersect(a: Rect, b: Rect) -> Rect:
    return (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))


def bbox(rects) -> Rect:
    rects = list(rects)
    return (min(r[0] for r in rects), min(r[1] for r in rects),
            max(r[2] for r in rects), max(r[3] for r in rects))


def close(a: Rect, b: Rect, tol: int) -> bool:
    return all(abs(x - y) <= tol for x, y in zip(a, b))


def center(r: Rect) -> tuple[float, float]:
    return ((r[0] + r[2]) / 2, (r[1] + r[3]) / 2)


# ---- FancyZones layouts -------------------------------------------------------


def _even(n: int) -> list[int]:
    return [10000 // n + (1 if i < 10000 % n else 0) for i in range(n)]


def _template_info(kind: str, n: int) -> dict | None:
    """Grid info for FancyZones' built-in templates (priority-grid and grid are
    approximations of FancyZones' own math; blank/focus have no tiling zones)."""
    if n < 1:
        return None
    if kind == "columns":
        return {"rows-percentage": [10000], "columns-percentage": _even(n),
                "cell-child-map": [list(range(n))]}
    if kind == "rows":
        return {"rows-percentage": _even(n), "columns-percentage": [10000],
                "cell-child-map": [[i] for i in range(n)]}
    if kind == "priority-grid" and n <= 3:
        cols = {1: [10000], 2: [6667, 3333], 3: [2500, 5000, 2500]}[n]
        return {"rows-percentage": [10000], "columns-percentage": cols,
                "cell-child-map": [list(range(n))]}
    if kind in ("grid", "priority-grid"):
        rows = 1
        while n / rows >= rows:
            rows += 1
        rows = max(1, rows - 1)
        cols = math.ceil(n / rows)
        cmap = [[min(r * cols + c, n - 1) for c in range(cols)] for r in range(rows)]
        return {"rows-percentage": _even(rows), "columns-percentage": _even(cols),
                "cell-child-map": cmap}
    return None


def grid_zones(info: dict, work: Rect, spacing: int = 0) -> list[Rect]:
    l, t, r, b = work

    def edges(perc, start, size):
        out, acc = [start], 0
        for p in perc:
            acc += p
            out.append(start + round(size * acc / 10000))
        return out

    rows = edges(info["rows-percentage"], t, b - t)
    cols = edges(info["columns-percentage"], l, r - l)
    nrows, ncols = len(rows) - 1, len(cols) - 1
    cells: dict[int, list[tuple[int, int]]] = {}
    for ri, row in enumerate(info["cell-child-map"]):
        for ci, z in enumerate(row):
            cells.setdefault(z, []).append((ri, ci))

    half, rest = spacing // 2, spacing - spacing // 2
    zones = []
    for z in sorted(cells):
        r0 = min(c[0] for c in cells[z]); r1 = max(c[0] for c in cells[z])
        c0 = min(c[1] for c in cells[z]); c1 = max(c[1] for c in cells[z])
        zones.append((
            cols[c0] + (spacing if c0 == 0 else half),
            rows[r0] + (spacing if r0 == 0 else half),
            cols[c1 + 1] - (spacing if c1 == ncols - 1 else rest),
            rows[r1 + 1] - (spacing if r1 == nrows - 1 else rest),
        ))
    return zones


def canvas_zones(info: dict, work: Rect) -> list[Rect]:
    l, t, r, b = work
    sx, sy = (r - l) / info["ref-width"], (b - t) / info["ref-height"]
    return [(l + round(z["X"] * sx), t + round(z["Y"] * sy),
             l + round((z["X"] + z["width"]) * sx), t + round((z["Y"] + z["height"]) * sy))
            for z in info["zones"]]


def current_virtual_desktop() -> str | None:
    paths = []
    sid = wt.DWORD()
    if kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)):
        paths.append(rf"Software\Microsoft\Windows\CurrentVersion\Explorer\SessionInfo"
                     rf"\{sid.value}\VirtualDesktops")  # Windows 10
    paths.append(r"Software\Microsoft\Windows\CurrentVersion\Explorer\VirtualDesktops")
    for p in paths:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, p) as k:
                raw, _ = winreg.QueryValueEx(k, "CurrentVirtualDesktop")
                return "{" + str(uuid.UUID(bytes_le=bytes(raw))).upper() + "}"
        except OSError:
            continue
    return None


# ---- model ----------------------------------------------------------------------


@dataclass(eq=False)
class Monitor:
    handle: int
    device: str
    model: str
    instance: str
    rect: Rect
    work: Rect
    name: str = ""
    layout: str = ""
    zones: list[Rect] = field(default_factory=list)
    blocks: dict[tuple[int, ...], Rect] = field(default_factory=dict)
    managed: bool = False
    spans: dict = field(default_factory=dict)

    def compute_blocks(self) -> None:
        """Every set of zones whose bounding box is exactly those zones, i.e.
        what a FancyZones multi-zone snap (or a maximized window) looks like."""
        self.blocks = {}
        n = len(self.zones)
        if not n or n > 12:
            return
        for k in range(1, n + 1):
            for combo in itertools.combinations(range(n), k):
                bb = bbox(self.zones[i] for i in combo)
                if any(area(intersect(bb, self.zones[j])) > 0.05 * area(self.zones[j])
                       for j in range(n) if j not in combo):
                    continue
                self.blocks[combo] = bb

    def placement_rect(self, zones: tuple[int, ...]) -> Rect:
        return self.blocks.get(zones) or bbox(self.zones[i] for i in zones)


@dataclass(frozen=True)
class Placement:
    mon: Monitor
    zones: tuple[int, ...]
    maximize: bool = False


@dataclass(eq=False)
class Win:
    hwnd: int
    title: str
    cls: str
    process: str
    z: int  # 0 = topmost
    frame: Rect
    maximized: bool
    monitor: Monitor
    priority: int = 50
    prefer: list[str] = field(default_factory=list)
    prefer_zones: list[int] = field(default_factory=list)
    current: tuple[int, ...] | None = None  # zones it fills now, on .monitor
    target: Placement | None = None
    under: "Win | None" = None  # overflow: stacked behind this window

    def label(self) -> str:
        t = self.title if len(self.title) <= 48 else self.title[:45] + "..."
        return f"{self.process} '{t}'"


# ---- discovery --------------------------------------------------------------


def _monitor_id(device: str) -> tuple[str, str]:
    """\\\\.\\DISPLAY1 -> ('DELD070', '7&1d17743d&3&UID268'), as FancyZones names it."""
    i = 0
    while True:
        dd = DISPLAY_DEVICEW()
        dd.cb = ctypes.sizeof(dd)
        if not user32.EnumDisplayDevicesW(device, i, ctypes.byref(dd), EDD_GET_DEVICE_INTERFACE_NAME):
            break
        if dd.StateFlags & DISPLAY_DEVICE_ACTIVE:
            parts = dd.DeviceID.split("#")
            if len(parts) >= 3:
                return parts[1], parts[2]
        i += 1
    return device, ""


def load_monitors(cfg: dict) -> list[Monitor]:
    mons: list[Monitor] = []

    def cb(h, _hdc, _rc, _lp):
        mi = MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(mi)
        user32.GetMonitorInfoW(h, ctypes.byref(mi))
        model, inst = _monitor_id(mi.szDevice)
        mons.append(Monitor(h, mi.szDevice, model, inst, _rect(mi.rcMonitor), _rect(mi.rcWork)))
        return True

    proc = MONITORENUMPROC(cb)
    user32.EnumDisplayMonitors(None, None, proc, 0)
    mons.sort(key=lambda m: (m.rect[0], m.rect[1]))

    models = [m.model for m in mons]
    for m in mons:
        m.name = m.model if models.count(m.model) == 1 else f"{m.model}#{m.instance}"

    applied = json.loads((FZ_DIR / "applied-layouts.json").read_text(encoding="utf-8"))["applied-layouts"]
    custom = {c["uuid"]: c for c in
              json.loads((FZ_DIR / "custom-layouts.json").read_text(encoding="utf-8"))["custom-layouts"]}
    vd = current_virtual_desktop()

    fill = cfg.get("fill_order") or [m.name for m in mons]
    mcfg = cfg.get("monitors", {})
    for m in mons:
        cands = [a for a in applied
                 if a["device"]["monitor"] == m.model and a["device"]["monitor-instance"] == m.instance]
        pick = next((a for a in cands if a["device"].get("virtual-desktop") == vd),
                    cands[0] if cands else None)
        if not pick:
            log.warning("%s: no FancyZones layout applied", m.name)
            continue
        al = pick["applied-layout"]
        spacing = al.get("spacing", 0) if al.get("show-spacing") else 0
        if al["type"] == "custom":
            c = custom.get(al["uuid"])
            if not c:
                log.warning("%s: custom layout %s not found", m.name, al["uuid"])
                continue
            m.layout = c["name"]
            info = c["info"]
            if c["type"] == "grid":
                sp = info.get("spacing", 0) if info.get("show-spacing") else 0
                m.zones = grid_zones(info, m.work, sp)
            elif c["type"] == "canvas":
                m.zones = canvas_zones(info, m.work)
        else:
            m.layout = al["type"]
            info = _template_info(al["type"], int(al.get("zone-count", 0)))
            if info:
                m.zones = grid_zones(info, m.work, spacing)
        m.compute_blocks()
        m.managed = bool(m.zones) and (m.name in fill or m.model in fill)
        m.spans = (mcfg.get(m.name) or mcfg.get(m.model) or {}).get("spans", {})
    return mons


def match_rule(rules: list[dict], proc: str, cls: str, title: str) -> dict:
    for r in rules:
        if "process" in r and not fnmatch.fnmatch(proc.lower(), r["process"].lower()):
            continue
        if "class" in r and not fnmatch.fnmatchcase(cls, r["class"]):
            continue
        if "title" in r and not re.search(r["title"], title):
            continue
        return r
    return {}


def load_windows(monitors: list[Monitor], cfg: dict) -> list[Win]:
    hwnds: list[int] = []

    def cb(h, _lp):
        hwnds.append(h)
        return True

    proc = WNDENUMPROC(cb)
    user32.EnumWindows(proc, 0)  # top-to-bottom z-order

    by_handle = {m.handle: m for m in monitors}
    rules = cfg.get("rules", [])
    ignore_classes = IGNORE_CLASSES | set(cfg.get("ignore_classes", []))
    tol = int(cfg.get("match_tolerance_px", 20))
    default_prio = int(cfg.get("default_priority", 50))
    own_pid = os.getpid()

    wins = []
    for z, h in enumerate(hwnds):
        if not user32.IsWindowVisible(h) or user32.IsIconic(h) or user32.GetWindow(h, GW_OWNER):
            continue
        style = user32.GetWindowLongW(h, GWL_STYLE) & 0xFFFFFFFF
        ex = user32.GetWindowLongW(h, GWL_EXSTYLE) & 0xFFFFFFFF
        if ex & (WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE) or not style & WS_THICKFRAME:
            continue
        if is_cloaked(h):
            continue
        title = window_text(h)
        cls = class_name(h)
        if not title or cls in ignore_classes:
            continue
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        if pid.value == own_pid:
            continue
        mon = by_handle.get(user32.MonitorFromWindow(h, MONITOR_DEFAULTTONEAREST))
        if mon is None or not mon.managed:
            continue  # windows on unmanaged monitors are left alone
        frame = frame_rect(h)
        maximized = bool(user32.IsZoomed(h))
        if not maximized and not style & WS_CAPTION and close(frame, mon.rect, 2):
            continue  # borderless fullscreen (games, video)
        pname = process_name(h)
        rule = match_rule(rules, pname, cls, title)
        if rule.get("ignore"):
            continue
        prefer = rule.get("monitor", [])
        w = Win(h, title, cls, pname, z, frame, maximized, mon,
                priority=int(rule.get("priority", default_prio)),
                prefer=[prefer] if isinstance(prefer, str) else list(prefer),
                prefer_zones=list(rule.get("zones", [])))
        if maximized:
            w.current = tuple(range(len(mon.zones)))
        else:
            w.current = next((zs for zs, r in mon.blocks.items() if close(frame, r, tol)), None)
        wins.append(w)
    return wins


# ---- planning -----------------------------------------------------------------


def plan(monitors: list[Monitor], wins: list[Win], cfg: dict) -> None:
    """Fill in .target / .under on every window (see module docstring)."""
    managed = [m for m in monitors if m.managed]
    by_name = {}
    for m in managed:
        by_name[m.name] = by_name[m.model] = m
    fill = [by_name[n] for n in cfg.get("fill_order", []) if n in by_name]
    fill += [m for m in managed if m not in fill]

    occ: dict[tuple[Monitor, int], Win] = {}

    def take(w: Win, m: Monitor, zones, maximize=False):
        w.target = Placement(m, tuple(sorted(zones)), maximize)
        for z in zones:
            occ[(m, z)] = w

    def release(w: Win):
        for k in [k for k, v in occ.items() if v is w]:
            del occ[k]
        w.target = None

    def holders() -> list[Win]:
        return list(dict.fromkeys(occ.values()))

    def free(m: Monitor) -> list[int]:
        return [i for i in range(len(m.zones)) if (m, i) not in occ]

    def spanners(m: Monitor) -> list[Win]:
        return [h for h in holders() if h.target.mon is m and len(h.target.zones) > 1]

    def wanted_zones(w: Win, m: Monitor) -> list[int]:
        return w.prefer_zones if m.name in w.prefer or m.model in w.prefer else []

    def shrink(m: Monitor, w: Win):
        """The lowest-priority multi-zone window on m keeps a single zone."""
        h = min(spanners(m), key=lambda h: (h.priority, -h.z))
        zs = h.target.zones
        keep = next((z for z in zs if z not in wanted_zones(w, m)), zs[0])
        release(h)
        take(h, m, [keep])

    def pick(w: Win, m: Monitor, fz: list[int]) -> int:
        for z in wanted_zones(w, m):
            if z in fz:
                return z
        c = center(w.frame)
        return min(fz, key=lambda i: (math.dist(center(m.zones[i]), c), i))

    def order(w: Win) -> list[Monitor]:
        out = [by_name[n] for n in w.prefer if n in by_name]
        return list(dict.fromkeys(out + fill))

    # 1. settled windows keep their place; the topmost wins a contested zone
    unsettled = []
    for w in sorted(wins, key=lambda w: w.z):
        if w.current is not None and all((w.monitor, z) not in occ for z in w.current):
            take(w, w.monitor, w.current, maximize=w.maximized)
        else:
            unsettled.append(w)

    # 2-4. everything else, most important first
    unsettled.sort(key=lambda w: (-w.priority, w.z))
    for w in unsettled:
        mons = order(w)
        placed = False
        for m in mons:
            fz = free(m)
            if not fz and m in mons[:len(w.prefer)] and spanners(m):
                shrink(m, w)
                fz = free(m)
            if fz:
                take(w, m, [pick(w, m, fz)])
                placed = True
                break
        if not placed:
            for m in mons:
                if spanners(m):
                    shrink(m, w)
                    take(w, m, [pick(w, m, free(m))])
                    placed = True
                    break
        if placed:
            continue
        hs = holders()
        if not hs:
            continue
        rank = {m: i for i, m in enumerate(mons)}
        low = min(hs, key=lambda h: (h.priority, rank.get(h.target.mon, 99), -h.z))
        if w.priority > low.priority:
            p = low.target
            release(low)
            take(w, p.mon, p.zones, p.maximize)
            low.under = w
        else:
            same = [h for h in hs if h.process.lower() == w.process.lower()]
            w.under = (min(same, key=lambda h: (rank.get(h.target.mon, 99), -h.z))
                       if same else low)

    # 5. re-flow monitors that have a special arrangement for this many windows
    for m in managed:
        hs = [h for h in holders() if h.target.mon is m]
        spec = m.spans.get(str(len(hs))) if hs else None
        if not spec:
            continue
        everything = tuple(range(len(m.zones)))
        groups = [(True, everything)] if spec == "max" else [(False, tuple(sorted(g))) for g in spec]
        if len(groups) != len(hs):
            log.warning("%s: spans[%d] has %d groups", m.name, len(hs), len(groups))
            continue

        def cost(perm):
            moves = sum(h.monitor is not m or h.current != g for h, (_, g) in zip(hs, perm))
            drift = sum(not set(h.target.zones) & set(g) for h, (_, g) in zip(hs, perm))
            return (moves, drift)

        best = min(itertools.permutations(groups), key=cost)
        for h, (maximize, g) in zip(hs, best):
            release(h)
            take(h, m, g, maximize)


def resolve(w: Win) -> tuple[Placement | None, Win | None]:
    """Final placement of w, and the window it sits behind (if overflowed)."""
    h, seen = w, set()
    while h.target is None and h.under is not None and h not in seen:
        seen.add(h)
        h = h.under
    return h.target, (h if h is not w else None)


# ---- applying -------------------------------------------------------------------


def move_window(w: Win, rect: Rect, maximize: bool) -> bool:
    h = w.hwnd
    if user32.IsHungAppWindow(h):
        log.warning("skip (not responding): %s", w.label())
        return False
    if user32.IsZoomed(h):
        user32.ShowWindow(h, SW_SHOWNOACTIVATE)  # restore first, or SetWindowPos is ignored
    for _ in range(2):  # second pass fixes border insets after a DPI change
        outer, frame = window_rect(h), frame_rect(h)
        dl, dt = frame[0] - outer[0], frame[1] - outer[1]
        dr, db = outer[2] - frame[2], outer[3] - frame[3]
        ok = user32.SetWindowPos(h, None, rect[0] - dl, rect[1] - dt,
                                 rect[2] - rect[0] + dl + dr, rect[3] - rect[1] + dt + db,
                                 SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER)
        if not ok:
            log.warning("can't move %s (error %d; elevated window?)", w.label(), ctypes.get_last_error())
            return False
        if close(frame_rect(h), rect, 2):
            break
    if maximize:
        user32.ShowWindow(h, SW_MAXIMIZE)
    return True


def _describe(p: Placement) -> str:
    if p.maximize:
        return f"{p.mon.name} maximized"
    zs = "+".join(str(z + 1) for z in p.zones)
    return f"{p.mon.name} zone {zs}"


def arrange(cfg: dict, dry_run: bool = False) -> dict:
    """Tidy all windows now. cfg is the "arrange" section of config.json."""
    user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    monitors = load_monitors(cfg)
    wins = load_windows(monitors, cfg)
    plan(monitors, wins, cfg)

    moves, stacks, actions = [], [], []
    for w in wins:
        p, host = resolve(w)
        if p is None:
            continue
        unchanged = w.monitor is p.mon and w.current == p.zones and (w.maximized or not p.maximize)
        if host is not None:
            stacks.append((w, host))
            if not unchanged:
                moves.append((w, p))
            actions.append(f"{w.label()} -> behind {host.label()} ({_describe(p)})")
        elif not unchanged:
            moves.append((w, p))
            actions.append(f"{w.label()} -> {_describe(p)}")

    for a in actions:
        log.info("%s%s", "[dry run] " if dry_run else "", a)
    moved = 0
    if not dry_run:
        for w, p in moves:
            rect = p.mon.work if p.maximize else p.mon.placement_rect(p.zones)
            moved += move_window(w, rect, p.maximize)
        for w, host in stacks:  # put overflow windows directly behind their slot's owner
            user32.SetWindowPos(w.hwnd, host.hwnd, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
    log.info("arrange: %d windows, %d %s, %d overlapping",
             len(wins), len(moves) if dry_run else moved,
             "to move" if dry_run else "moved", len(stacks))
    return {"windows": len(wins), "moves": len(moves), "overlapping": len(stacks),
            "dry_run": dry_run, "actions": actions}


def describe(cfg: dict) -> str:
    user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    monitors = load_monitors(cfg)
    lines = ["Monitors (left to right):"]
    for m in monitors:
        state = "managed" if m.managed else "ignored"
        lines.append(f"  {m.name:<10} {m.rect[2]-m.rect[0]}x{m.rect[3]-m.rect[1]} at {m.rect[:2]}"
                     f"  layout '{m.layout}' ({len(m.zones)} zones)  {state}")
    lines.append("Windows (top of z-order first):")
    for w in load_windows(monitors, cfg):
        where = ("maximized" if w.maximized else
                 f"zone {'+'.join(str(z + 1) for z in w.current)}" if w.current else "unzoned")
        lines.append(f"  [{w.priority:>3}] {w.label():<64} {w.monitor.name:<10} {where}")
    return "\n".join(lines)


# ---- global hotkey ----------------------------------------------------------------

_VK_NAMES = {"pause": 0x13, "scrolllock": 0x91, "insert": 0x2D, "home": 0x24, "end": 0x23,
             "pageup": 0x21, "pagedown": 0x22, "space": 0x20, "enter": 0x0D}


def parse_hotkey(combo: str) -> tuple[int, int]:
    mods, vk = 0, None
    for part in combo.lower().replace(" ", "").split("+"):
        if part in ("ctrl", "control"):
            mods |= MOD_CONTROL
        elif part == "alt":
            mods |= MOD_ALT
        elif part == "shift":
            mods |= MOD_SHIFT
        elif part in ("win", "super"):
            mods |= MOD_WIN
        elif re.fullmatch(r"f([1-9]|1\d|2[0-4])", part):
            vk = 0x70 + int(part[1:]) - 1
        elif len(part) == 1 and part.isalnum():
            vk = ord(part.upper())
        elif part in _VK_NAMES:
            vk = _VK_NAMES[part]
        else:
            raise ValueError(f"unknown key {part!r} in hotkey {combo!r}")
    if vk is None:
        raise ValueError(f"hotkey {combo!r} has no key")
    return mods, vk


class Hotkey(threading.Thread):
    """RegisterHotKey on a thread with its own message loop."""

    def __init__(self, combo: str, callback):
        super().__init__(name="hotkey", daemon=True)
        self.combo, self.callback = combo, callback
        self.mods, self.vk = parse_hotkey(combo)
        self.tid = 0

    def run(self) -> None:
        self.tid = kernel32.GetCurrentThreadId()
        if not user32.RegisterHotKey(None, 1, self.mods | MOD_NOREPEAT, self.vk):
            log.error("Hotkey %s is already taken by another app", self.combo)
            return
        log.info("Arrange hotkey: %s", self.combo)
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY:
                threading.Thread(target=self.callback, name="arrange", daemon=True).start()
        user32.UnregisterHotKey(None, 1)

    def stop(self) -> None:
        if self.tid:
            user32.PostThreadMessageW(self.tid, WM_QUIT, 0, 0)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent / "config.json"))
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--list", action="store_true", help="show monitors and windows, move nothing")
    g.add_argument("--dry-run", action="store_true", help="print the plan, move nothing")
    args = ap.parse_args()
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # window titles are arbitrary Unicode
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8")).get("arrange", {})
    if args.list:
        print(describe(cfg))
    else:
        arrange(cfg, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
