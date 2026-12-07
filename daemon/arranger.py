"""Tidy desktop windows into FancyZones zones across all monitors.

FancyZones has no API for "put window X in zone N", so this reads FancyZones'
own layout files (the FancyZones editor stays the source of truth for zone
geometry) and moves windows itself with SetWindowPos.

Goal: every window visible, moving as few windows as possible.

 0. `slots` gives zones to programs (per FancyZones layout): a program's first windows
    go to its zones, one each, even if they were visible elsewhere. Windows already
    in one of those zones come first and stay; then others on that monitor, then the
    most recently used (normal slots before low ones). Nothing evicts them, but a
    `low` slot takes windows that find no free zone, like an Any tile (below).
 1. Settled windows - already filling a zone, a block of adjacent zones, or
    maximized, and not covered by another settled window - stay where they are.
    So do fully visible windows outside any zone, unless they cover a settled
    window (then moving the floating one is the smallest fix). The zones such a
    window touches count as taken. Windows on `ignore_monitors` never settle:
    they are brought back to the managed monitors.
 2. Every other window, highest priority first, takes a free zone: its rule's
    preferred monitor(s) first, then `fill_order`.
 3. A preferred monitor that's full first makes a multi-zone window there give
    up all but one zone. If there's still no room, the same happens on any monitor.
 4. Still no room -> overlap. Overflow windows are spread evenly over `low` slots and
    Any tiles (zones without a `slots` entry), low slots first when equally full: the
    first one covers the low slot's program (it stays put, behind), later ones go behind
    that window. Without either, they go behind existing holders. A higher-priority
    window may cover a lower-priority unpinned window.
    The active window never ends up behind another window: it covers whatever holds
    the zone it gets (on its own monitor), and nothing covers it.
 5. Monitors with `spans` that gained or resized a window above re-flow (e.g. 1
    window -> maximized, 2 -> 2/3 + 1/3), choosing the mapping that moves the
    fewest windows. Visible windows outside zones are never re-flowed.
 6. With `cycle=True` (the same arrange G-key pressed again soon), windows of the same
    program trade places after planning: each takes the next one's place (in monitor,
    zone and front-to-back order), the last the first's, so hidden ones come forward
    in turn. Windows of other programs stay where the plan put them. With
    `keep_active=True` the active window keeps its front place and the rest of its
    program's windows rotate through the other places.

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
import time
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


class WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [
        ("length", wt.UINT),
        ("flags", wt.UINT),
        ("showCmd", wt.UINT),
        ("ptMinPosition", wt.POINT),
        ("ptMaxPosition", wt.POINT),
        ("rcNormalPosition", wt.RECT),
    ]


def _sig(fn, restype, *argtypes):
    fn.restype, fn.argtypes = restype, list(argtypes)


_sig(user32.EnumWindows, wt.BOOL, WNDENUMPROC, wt.LPARAM)
_sig(user32.EnumDisplayMonitors, wt.BOOL, wt.HDC, ctypes.c_void_p, MONITORENUMPROC, wt.LPARAM)
_sig(user32.GetMonitorInfoW, wt.BOOL, wt.HMONITOR, ctypes.c_void_p)
_sig(user32.EnumDisplayDevicesW, wt.BOOL, wt.LPCWSTR, wt.DWORD, ctypes.c_void_p, wt.DWORD)
_sig(user32.MonitorFromWindow, wt.HMONITOR, wt.HWND, wt.DWORD)
_sig(user32.MonitorFromRect, wt.HMONITOR, ctypes.POINTER(wt.RECT), wt.DWORD)
_sig(user32.GetForegroundWindow, wt.HWND)
_sig(user32.SetForegroundWindow, wt.BOOL, wt.HWND)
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
_sig(user32.GetWindowPlacement, wt.BOOL, wt.HWND, ctypes.c_void_p)
_sig(user32.GetWindowThreadProcessId, wt.DWORD, wt.HWND, ctypes.POINTER(wt.DWORD))
_sig(user32.SetWindowPos, wt.BOOL, wt.HWND, wt.HWND,
     ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT)
_sig(user32.ShowWindow, wt.BOOL, wt.HWND, ctypes.c_int)
_sig(user32.SetThreadDpiAwarenessContext, ctypes.c_void_p, ctypes.c_void_p)
_sig(dwmapi.DwmGetWindowAttribute, ctypes.c_long, wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD)
_sig(kernel32.OpenProcess, wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_sig(kernel32.QueryFullProcessImageNameW, wt.BOOL, wt.HANDLE, wt.DWORD, wt.LPWSTR,
     ctypes.POINTER(wt.DWORD))
_sig(kernel32.CloseHandle, wt.BOOL, wt.HANDLE)
_sig(kernel32.ProcessIdToSessionId, wt.BOOL, wt.DWORD, ctypes.POINTER(wt.DWORD))

GWL_STYLE, GWL_EXSTYLE, GW_OWNER = -16, -20, 4
WS_CAPTION, WS_THICKFRAME = 0x00C00000, 0x00040000
WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE, WS_EX_TRANSPARENT = 0x00000080, 0x08000000, 0x00000020
DWMWA_EXTENDED_FRAME_BOUNDS, DWMWA_CLOAKED = 9, 14
MONITOR_DEFAULTTONEAREST = 2
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER = 0x1, 0x2, 0x4
SWP_NOACTIVATE, SWP_NOOWNERZORDER = 0x10, 0x200
SW_MAXIMIZE, SW_SHOWNOACTIVATE, SW_RESTORE = 3, 4, 9
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
EDD_GET_DEVICE_INTERFACE_NAME, DISPLAY_DEVICE_ACTIVE = 1, 1
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4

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


def foreground_process() -> str:
    hwnd = user32.GetForegroundWindow()
    return process_name(hwnd) if hwnd else ""


# hwnd -> time.monotonic() of our last move, so window_events can tell the user's moves apart
OWN_MOVES: dict[int, float] = {}
OWN_MOVE_S = 3.0  # events for a window this long after we moved it are ours


def moved_by_us(hwnd: int, within: float = OWN_MOVE_S) -> bool:
    t = OWN_MOVES.get(hwnd)
    return t is not None and time.monotonic() - t < within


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


def uncovered(r: Rect, covers) -> float:
    """Fraction of r that none of the cover rects overlap."""
    pieces = [r]
    for c in covers:
        nxt = []
        for p in pieces:
            i = intersect(p, c)
            if i[0] >= i[2] or i[1] >= i[3]:
                nxt.append(p)
                continue
            nxt += [q for q in ((p[0], p[1], p[2], i[1]), (p[0], i[3], p[2], p[3]),
                                (p[0], i[1], i[0], i[3]), (i[2], i[1], p[2], i[3])) if area(q)]
        pieces = nxt
    return sum(map(area, pieces)) / max(1, area(r))


def overlaps(a: Rect, b: Rect) -> bool:
    """Ignores slivers (borders, rounding) under 2% of the smaller rect."""
    return area(intersect(a, b)) > 0.02 * min(area(a), area(b))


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
    layout_id: str = ""  # custom layout uuid, or e.g. "rows:3" for a template
    zones: list[Rect] = field(default_factory=list)
    blocks: dict[tuple[int, ...], Rect] = field(default_factory=dict)
    managed: bool = False
    ignored: bool = False  # in ignore_monitors: windows there are moved away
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
    keep: bool = False  # visible outside the zones: leave its size and position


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
    active: bool = False
    minimized: bool = False
    pinned: bool = False
    low: bool = False  # pinned to a low-priority slot: an overflow window may cover it
    current: tuple[int, ...] | None = None  # zones it fills now, on .monitor
    visible: bool = False  # within its monitor and not covered by anything
    auto_place: bool = True  # rule's place_new: placed when it opens
    # from window_memory (all empty without one):
    usage: float = 0.0  # seconds in front lately; busier windows are placed first
    home: "tuple[Monitor, tuple[int, ...]] | None" = None  # zones it was last put in
    learned: list = field(default_factory=list)  # [(Monitor, zones)] the user puts its program in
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


def slot_entry(value) -> tuple[str, bool]:
    """A slot's value -> (program, low). "x.exe" or {"program": "x.exe", "priority": "low"}."""
    if isinstance(value, dict):
        program = value.get("program")
        return (program if isinstance(program, str) else "", value.get("priority") == "low")
    return (value if isinstance(value, str) else "", False)


def _default_name(cfg: dict) -> str:
    name = cfg.get("default_name")
    return name.strip() if isinstance(name, str) and name.strip() else "Default"


def resolve_config(cfg: dict, preset: str | None = None) -> dict:
    """Return the effective arrange config for `preset` (None / '' / default name uses base)."""
    if not preset:
        return cfg
    presets = cfg.get("presets")
    if isinstance(presets, dict) and preset in presets:
        entry = presets[preset]
        if not isinstance(entry, dict):
            raise ValueError(f"layout preset {preset!r} is malformed")
        merged = {k: v for k, v in cfg.items() if k not in ("presets", "default_name")}
        merged["slots"] = entry.get("slots") or {}
        for k, v in entry.items():
            if k != "slots":
                merged[k] = v
        return merged
    if preset == _default_name(cfg):
        return cfg
    raise ValueError(f"unknown layout preset {preset!r}")


def _read_fancyzones() -> tuple[list[dict], list[dict], dict[str, dict]]:
    applied = json.loads((FZ_DIR / "applied-layouts.json").read_text(encoding="utf-8"))["applied-layouts"]
    custom_list = json.loads((FZ_DIR / "custom-layouts.json").read_text(encoding="utf-8"))["custom-layouts"]
    custom = {c["uuid"]: c for c in custom_list}
    return applied, custom_list, custom


def _zones_for_layout(layout_id: str, work: Rect, custom: dict,
                      spacing: int = 0) -> tuple[str, list[Rect]] | None:
    if layout_id in custom:
        c = custom[layout_id]
        info = c["info"]
        if c["type"] == "grid":
            sp = info.get("spacing", 0) if info.get("show-spacing") else 0
            return c["name"], grid_zones(info, work, sp)
        if c["type"] == "canvas":
            return c["name"], canvas_zones(info, work)
        return None
    if ":" in layout_id:
        kind, cnt = layout_id.split(":", 1)
        if cnt.isdigit():
            info = _template_info(kind, int(cnt))
            if info:
                return kind, grid_zones(info, work, spacing)
    return None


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

    applied, _custom_list, custom = _read_fancyzones()
    vd = current_virtual_desktop()

    fill = cfg.get("fill_order") or [m.name for m in mons]
    mcfg = cfg.get("monitors", {})
    overrides = cfg.get("layouts") or {}
    ignored = set(cfg.get("ignore_monitors", []))  # wins over fill_order and rules
    for m in mons:
        m.ignored = m.name in ignored or m.model in ignored
        cands = [a for a in applied
                 if a["device"]["monitor"] == m.model and a["device"]["monitor-instance"] == m.instance]
        pick = next((a for a in cands if a["device"].get("virtual-desktop") == vd),
                    cands[0] if cands else None)
        spacing = 0
        if pick:
            al = pick["applied-layout"]
            spacing = al.get("spacing", 0) if al.get("show-spacing") else 0
            if al["type"] == "custom":
                lid = al["uuid"]
            else:
                lid = f"{al['type']}:{al.get('zone-count', 0)}"
            if res := _zones_for_layout(lid, m.work, custom, spacing):
                m.layout, m.layout_id, m.zones = res[0], lid, res[1]
            elif al["type"] == "custom":
                log.warning("%s: custom layout %s not found", m.name, al["uuid"])
            else:
                m.layout, m.layout_id = al["type"], lid
        else:
            log.warning("%s: no FancyZones layout applied", m.name)

        ov = overrides.get(m.name) or overrides.get(m.model)
        if isinstance(ov, str) and ov:
            if res := _zones_for_layout(ov, m.work, custom, spacing):
                m.layout, m.layout_id, m.zones = res[0], ov, res[1]
            else:
                log.warning("%s: override layout %s not found", m.name, ov)

        m.compute_blocks()
        m.managed = not m.ignored and bool(m.zones) and (m.name in fill or m.model in fill)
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
    min_visible = float(cfg.get("visible_threshold", 0.97))
    fg = user32.GetForegroundWindow()

    wins = []
    above: list[Rect] = []  # everything higher in z-order that can hide a window
    for z, h in enumerate(hwnds):
        if not user32.IsWindowVisible(h) or user32.GetWindow(h, GW_OWNER):
            continue
        minimized = bool(user32.IsIconic(h))
        style = user32.GetWindowLongW(h, GWL_STYLE) & 0xFFFFFFFF
        ex = user32.GetWindowLongW(h, GWL_EXSTYLE) & 0xFFFFFFFF
        if ex & (WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT):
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
        pname = process_name(h)
        rule = match_rule(rules, pname, cls, title)
        if rule.get("ignore"):
            continue
        if minimized:
            wp = WINDOWPLACEMENT()
            wp.length = ctypes.sizeof(wp)
            if user32.GetWindowPlacement(h, ctypes.byref(wp)):
                frame = _rect(wp.rcNormalPosition)
                hmon = user32.MonitorFromRect(ctypes.byref(wp.rcNormalPosition), MONITOR_DEFAULTTONEAREST)
            else:
                frame = frame_rect(h)
                hmon = user32.MonitorFromWindow(h, MONITOR_DEFAULTTONEAREST)
            covers = []
        else:
            frame = frame_rect(h)
            covers = list(above)
            above.append(frame)
            hmon = user32.MonitorFromWindow(h, MONITOR_DEFAULTTONEAREST)
        mon = by_handle.get(hmon)
        if mon is None or not (mon.managed or mon.ignored):
            continue  # other monitors' windows are left alone
        if not style & WS_THICKFRAME:
            continue  # can't be resized
        maximized = False if minimized else bool(user32.IsZoomed(h))
        if not minimized and not maximized and not style & WS_CAPTION and close(frame, mon.rect, 2):
            continue  # borderless fullscreen (games, video)
        prefer = rule.get("monitor", [])
        w = Win(h, title, cls, pname, z, frame, maximized, mon,
                priority=int(rule.get("priority", default_prio)),
                prefer=[prefer] if isinstance(prefer, str) else list(prefer),
                prefer_zones=list(rule.get("zones", [])),
                auto_place=rule.get("place_new", True) is not False,
                active=(not minimized and h == fg),
                minimized=minimized)
        w.visible = (not minimized and mon.managed and uncovered(frame, covers) >= min_visible
                     and area(intersect(frame, mon.work)) >= min_visible * area(frame))
        if minimized or not mon.managed:
            pass  # minimized or on an ignored monitor: always needs a layout slot
        elif maximized:
            w.current = tuple(range(len(mon.zones)))
        else:
            w.current = next((zs for zs, r in mon.blocks.items() if close(frame, r, tol)), None)
        wins.append(w)
    return wins


# ---- planning -----------------------------------------------------------------

USAGE_LEAD_S = 60.0  # a window this much in front lately, and twice as much as another...


def outranks(a: Win, b: Win) -> bool:
    """a may cover b: more important, or as important and clearly busier lately."""
    if a.priority != b.priority:
        return a.priority > b.priority
    return a.usage >= USAGE_LEAD_S and a.usage > 2 * b.usage



def plan(monitors: list[Monitor], wins: list[Win], cfg: dict, cycle: bool = False,
         keep_active: bool = False) -> None:
    """Fill in .target / .under on every window (see module docstring)."""
    managed = [m for m in monitors if m.managed]
    by_name = {}
    for m in managed:
        by_name[m.name] = by_name[m.model] = m
    fill = [by_name[n] for n in cfg.get("fill_order", []) if n in by_name]
    fill += [m for m in managed if m not in fill]

    occ: dict[tuple[Monitor, int], Win] = {}
    tile_windows: dict[Win, list[Win]] = {}  # front holder -> [front, ...stacked behind]
    marked: dict[Monitor, set[int]] = {m: set() for m in managed}

    def take(w: Win, m: Monitor, zones, maximize=False, keep=False):
        w.target = Placement(m, tuple(sorted(zones)), maximize, keep)
        for z in zones:
            occ[(m, z)] = w
        tile_windows.setdefault(w, [w])

    def release(w: Win):
        for k in [k for k, v in occ.items() if v is w]:
            del occ[k]
        tile_windows.pop(w, None)
        w.target = None

    def holders() -> list[Win]:
        return list(dict.fromkeys(occ.values()))

    def free(m: Monitor) -> list[int]:
        return [i for i in range(len(m.zones)) if (m, i) not in occ]

    def spanners(m: Monitor) -> list[Win]:
        return [h for h in holders() if h.target.mon is m and len(h.target.zones) > 1]

    def wanted_zones(w: Win, m: Monitor) -> list[int]:
        return w.prefer_zones if m.name in w.prefer or m.model in w.prefer else []

    def remembered_places(w: Win, m: Monitor) -> list[tuple[int, ...]]:
        out = [w.home[1]] if w.home and w.home[0] is m else []
        out += [(z,) for z in wanted_zones(w, m) if 0 <= z < len(m.zones)]
        return out + [zs for lm, zs in w.learned if lm is m]

    def shrink(m: Monitor, w: Win):
        """The lowest-priority multi-zone window on m keeps a single zone."""
        h = min(spanners(m), key=lambda h: (h.priority, -h.z))
        zs = h.target.zones
        keep = next((z for z in zs if z not in wanted_zones(w, m)), zs[0])
        release(h)
        take(h, m, [keep])

    def pick(w: Win, m: Monitor, fz: list[int]) -> list[int]:
        """Zones for w on m: where it was last, its rule's zones, where the user puts its
        program (a whole block if free, else one free zone of it), else the nearest free zone."""
        cands = remembered_places(w, m)
        for zs in cands:
            if all(z in fz for z in zs):
                return list(zs)
        for zs in cands:
            for z in zs:
                if z in fz:
                    return [z]
        c = center(w.frame)
        return [min(fz, key=lambda i: (math.dist(center(m.zones[i]), c), i))]

    def preferred(w: Win) -> list[Monitor]:
        """Monitors w has a claim on: its last place, then its rule's monitors."""
        out = [w.home[0]] if w.home and w.home[0].managed else []
        out += [by_name[n] for n in w.prefer if n in by_name]
        return list(dict.fromkeys(out))

    def order(w: Win) -> list[Monitor]:
        out = [w.monitor] if w.active and w.monitor.managed else []
        out += preferred(w) + [lm for lm, _ in w.learned if lm.managed]
        return list(dict.fromkeys(out + fill))

    def cover(w: Win, h: Win):
        """w takes h's place; h stays where it is, behind w."""
        p = h.target
        under_h = tile_windows.get(h, [h])
        release(h)
        take(w, p.mon, p.zones, p.maximize)
        h.under = w
        tile_windows[w] = [w, *under_h]
        if h.pinned:
            w.pinned, w.low = True, h.low  # holds the slot now: not evicted, not re-flowed

    def stack_under(w: Win, h: Win):
        w.under = h
        tile_windows[h].append(w)

    def is_any_tile(h: Win) -> bool:
        return (not h.pinned and h.target is not None and bool(h.target.zones)
                and all(z not in marked[h.target.mon] for z in h.target.zones))

    # 0. zones that belong to a program
    slots: dict[str, list[tuple[Monitor, int, bool]]] = {}
    owners: set[Win] = set()  # windows holding their own program's slot
    for m in managed:
        by_layout = cfg.get("slots", {}).get(m.name, {})
        for z, value in sorted(by_layout.get(m.layout_id, {}).items(), key=lambda kv: int(kv[0])):
            program, low = slot_entry(value)
            if program and int(z) < len(m.zones):
                zi = int(z)
                marked[m].add(zi)
                slots.setdefault(program.lower(), []).append((m, zi, low))
    for program, places in slots.items():
        waiting = sorted((w for w in wins if w.process.lower() == program),
                         key=lambda w: (-w.usage, w.z))

        def pin(w: Win, place: tuple[Monitor, int, bool]):
            take(w, place[0], [place[1]])
            w.pinned, w.low = True, place[2]
            owners.add(w)
            waiting.remove(w)
            places.remove(place)

        for place in list(places):  # windows already in place
            w = next((w for w in waiting if w.monitor is place[0] and not w.maximized
                      and w.current == (place[1],)), None)
            if w:
                pin(w, place)
        for low_too in (False, True):  # normal slots first, then low ones
            for w in list(waiting):  # then windows on the same monitor, to the nearest zone
                near = [p for p in places if p[0] is w.monitor and (low_too or not p[2])]
                if near:
                    pin(w, min(near, key=lambda p: math.dist(center(p[0].zones[p[1]]),
                                                             center(w.frame))))
            for w in list(waiting):  # then the most recently used
                open_ = [p for p in places if low_too or not p[2]]
                if open_:
                    pin(w, open_[0])

    # 1. settled windows keep their place; the topmost wins a contested zone
    unsettled = []
    for w in sorted((w for w in wins if not w.pinned), key=lambda w: w.z):
        if w.current is not None and all((w.monitor, z) not in occ for z in w.current):
            take(w, w.monitor, w.current, maximize=w.maximized)
        else:
            unsettled.append(w)

    # ... and so do visible windows outside zones, unless they cover a kept one
    # (the currently active window is always snapped to a tile, not left floating)
    kept = [w.target.mon.placement_rect(w.target.zones) if w.pinned else w.frame
            for w in wins if w.target]
    for w in list(unsettled):
        if w.visible and not w.active and not any(overlaps(w.frame, r) for r in kept):
            touched = [i for i, r in enumerate(w.monitor.zones) if overlaps(w.frame, r)]
            take(w, w.monitor, touched, keep=True)
            kept.append(w.frame)
            unsettled.remove(w)

    # 2-4. everything else, active window first, then most important
    unsettled.sort(key=lambda w: (not w.active, -w.priority, -w.usage, w.z))
    for w in unsettled:
        mons = order(w)
        placed = False
        if w.active and w.monitor.managed:
            m = w.monitor
            fz = free(m)
            if not fz and spanners(m):
                shrink(m, w)
                fz = free(m)
            if fz:
                take(w, m, pick(w, m, fz))
                placed = True
            else:
                # never behind another window: cover a low slot, else the least important
                # window, else (only normal slots left) the nearest slot's window
                on_mon = [h for h in holders() if h.target.mon is m]
                if on_mon:
                    c = center(w.frame)
                    cover(w, min(on_mon, key=lambda h: (
                        2 if h.pinned and not h.low else 0 if h.pinned else 1,
                        0 if h.pinned else h.priority, 0 if h.pinned else -h.z,
                        math.dist(center(h.target.mon.placement_rect(h.target.zones)), c))))
                    placed = True
            if placed:
                continue
        for m in mons:
            fz = free(m)
            if not fz and m in preferred(w) and spanners(m):
                shrink(m, w)
                fz = free(m)
            if fz:
                take(w, m, pick(w, m, fz))
                placed = True
                break
        if not placed:
            for m in mons:
                if spanners(m):
                    shrink(m, w)
                    take(w, m, pick(w, m, free(m)))
                    placed = True
                    break
        if placed:
            continue
        hs = holders()
        if not hs:
            continue
        rank = {m: i for i, m in enumerate(mons)}
        c = center(w.frame)
        any_hs = [h for h in hs if is_any_tile(h)]
        # low slots take overflow like Any tiles do, and first when they are equally full
        low_slots = [h for h in hs if h.pinned and h.low and not h.active]
        if low_slots:
            best = min(low_slots, key=lambda h: (
                len(tile_windows[h]), rank.get(h.target.mon, 99),
                math.dist(center(h.target.mon.placement_rect(h.target.zones)), c)))
            if not any_hs or len(tile_windows[best]) <= min(len(tile_windows[h]) for h in any_hs):
                if best in owners:
                    cover(w, best)  # the slot's own program goes behind
                else:
                    stack_under(w, best)  # already covered: behind the window covering it
                continue
        pool = any_hs or hs
        others = [h for h in pool if not h.active]  # the active window is never covered
        low = min(others or pool, key=lambda h: (
            h.pinned, h.priority, len(tile_windows[h]), h.usage, rank.get(h.target.mon, 99), -h.z))
        if w.active or (outranks(w, low) and not low.pinned and not low.active):
            cover(w, low)
        else:
            def stack_key(h: Win):
                at_tile = 0 if (w.monitor is h.target.mon and w.current == h.target.zones) else 1
                diff_proc = 0 if h.process.lower() == w.process.lower() else 1
                return (len(tile_windows[h]), at_tile, rank.get(h.target.mon, 99), diff_proc, -h.z)

            if any_hs:
                stack_under(w, min(any_hs, key=stack_key))
            else:
                unpinned = [h for h in hs if not h.pinned]
                candidates = unpinned or [h for h in hs if h.process.lower() == w.process.lower()]
                stack_under(w, min(candidates, key=stack_key) if candidates else low)

    # 5. re-flow monitors that have a special arrangement for this many windows
    for m in managed:
        hs = [h for h in holders() if h.target.mon is m]
        spec = m.spans.get(str(len(hs))) if hs else None
        if not spec or any(h.pinned for h in hs):
            continue
        if all(h.target.keep or (h.monitor is m and h.current == h.target.zones) for h in hs):
            continue  # nothing changes here, so leave visible windows alone
        everything = tuple(range(len(m.zones)))
        groups = [(True, everything)] if spec == "max" else [(False, tuple(sorted(g))) for g in spec]
        if len(groups) != len(hs):
            log.warning("%s: spans[%d] has %d groups", m.name, len(hs), len(groups))
            continue

        def cost(perm):
            moves = sum(not h.target.keep and (h.monitor is not m or h.current != g)
                        for h, (_, g) in zip(hs, perm))
            drift = sum(not set(h.target.zones) & set(g) for h, (_, g) in zip(hs, perm))
            return (moves, drift)

        perms = [p for p in itertools.permutations(groups)
                 if all(not h.target.keep or set(h.target.zones) <= set(g)
                        for h, (_, g) in zip(hs, p))]
        if not perms:
            continue
        for h, (maximize, g) in zip(hs, min(perms, key=cost)):
            if not h.target.keep:
                saved = tile_windows.get(h, [h])
                release(h)
                take(h, m, g, maximize)
                tile_windows[h] = saved

    # 6. behind each front window: windows already at that tile first, then by z-order
    for h in list(holders()):
        stack = tile_windows.get(h, [h])
        if len(stack) <= 1:
            continue
        p = h.target
        tail = sorted(
            stack[1:],
            key=lambda u: (0 if (u.monitor is p.mon and u.current == p.zones) else 1, u.z),
        )
        prev = h
        for u in tail:
            u.target = None
            u.under = prev
            prev = u

    # 7. a repeat press: windows of the same program trade places
    if cycle:
        rotate_programs(wins, keep_active)


def rotate_programs(wins: list[Win], keep_active: bool = False) -> None:
    """Move each program's planned windows one place on: the window in place i takes
    place i + 1, the last takes the first. Places are ordered by monitor (left to right),
    zones, then front to back, so that pressing again keeps going the same way and every
    hidden window comes forward in turn. Windows left floating (keep) don't take part,
    nor, with keep_active, the active window: it stays on top where the plan put it."""
    def depth(w: Win) -> int:
        d, h, seen = 0, w, set()
        while h.target is None and h.under is not None and h not in seen:
            seen.add(h)
            h, d = h.under, d + 1
        return d

    stacks: dict[Win, list[Win]] = {}
    for w in wins:
        p, host = resolve(w)
        if p is not None and not p.keep:
            stacks.setdefault(host or w, []).append(w)
    if not stacks:
        return
    for s in stacks.values():
        s.sort(key=lambda w: (depth(w), w.z))
    places = {front: front.target for front in stacks}

    def place_key(pos: tuple[Win, int]):
        p = places[pos[0]]
        return (p.mon.rect[0], p.mon.rect[1], p.zones, pos[1])

    groups: dict[str, list[tuple[Win, int]]] = {}
    for front, s in stacks.items():
        for i, w in enumerate(s):
            if keep_active and w.active and i == 0:
                continue
            groups.setdefault(w.process.lower(), []).append((front, i))
    new = {front: list(s) for front, s in stacks.items()}
    for positions in groups.values():
        if len(positions) < 2:
            continue
        positions.sort(key=place_key)
        movers = [stacks[f][i] for f, i in positions]
        for (f, i), w in zip(positions[1:] + positions[:1], movers):
            new[f][i] = w
    for front, s in new.items():
        s[0].target, s[0].under = places[front], None
        for above, w in zip(s, s[1:]):
            w.target, w.under = None, above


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
    OWN_MOVES[h] = time.monotonic()
    try:
        return _move_window(w, rect, maximize)
    finally:
        OWN_MOVES[h] = time.monotonic()  # the events of the move arrive after it


def _move_window(w: Win, rect: Rect, maximize: bool) -> bool:
    h = w.hwnd
    if w.minimized or user32.IsIconic(h):
        user32.ShowWindow(h, SW_RESTORE)  # un-minimize before SetWindowPos
    if user32.IsZoomed(h):
        user32.ShowWindow(h, SW_SHOWNOACTIVATE)  # restore first, or SetWindowPos is ignored
    for _ in range(3):  # later passes fix border insets after a DPI change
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


def _focus_after(wins: list[Win], fg: int) -> int:
    """The window to focus afterwards: the foreground one, unless the plan puts it behind
    another. Then its program's window that takes its place (a repeat press rotated them),
    else the window in front of it."""
    w = next((w for w in wins if w.hwnd == fg), None)
    host = resolve(w)[1] if w is not None else None
    if host is None:
        return fg
    same = next((o for o in wins if o.target is not None and o is not w
                 and o.process.lower() == w.process.lower()
                 and o.target.mon is w.monitor and o.target.zones == w.current), None)
    return (same or host).hwnd


def _describe(p: Placement) -> str:
    if p.maximize:
        return f"{p.mon.name} maximized"
    zs = "+".join(str(z + 1) for z in p.zones)
    return f"{p.mon.name} zone {zs}"


def arrange(cfg: dict, dry_run: bool = False, preset: str | None = None,
            cycle: bool = False, memory=None, keep_active: bool = False) -> dict:
    """Tidy all windows now. cfg is the "arrange" section of config.json; memory is a
    window_memory.WindowMemory (usage, homes, learned places), or None. keep_active: a
    repeat press (cycle) leaves the active window on top in its place."""
    user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    cfg = resolve_config(cfg, preset)
    monitors = load_monitors(cfg)
    wins = load_windows(monitors, cfg)
    if memory is not None:
        memory.annotate(wins, monitors)
    plan(monitors, wins, cfg, cycle=cycle, keep_active=keep_active)

    moves, stacks, actions = [], [], []
    for w in wins:
        p, host = resolve(w)
        if p is None:
            continue
        if host is None and p.keep:
            continue
        unchanged = (not w.minimized and w.monitor is p.mon and w.current == p.zones
                     and (w.maximized or not p.maximize))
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
        fg = user32.GetForegroundWindow()
        target_fg = _focus_after(wins, fg)
        for w, p in moves:
            rect = p.mon.work if p.maximize else p.mon.placement_rect(p.zones)
            moved += move_window(w, rect, p.maximize)
        # Place each stacked window behind its immediate predecessor so cycle order is preserved.
        placed_hosts = {w for w in wins if w.target is not None}
        pending = [(w, w.under) for w, _host in stacks if w.under is not None]
        while pending:
            next_round, progressed = [], False
            for w, above_w in pending:
                if above_w in placed_hosts:
                    user32.SetWindowPos(w.hwnd, above_w.hwnd, 0, 0, 0, 0,
                                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
                    placed_hosts.add(w)
                    progressed = True
                else:
                    next_round.append((w, above_w))
            if not progressed:
                for w, above_w in next_round:
                    user32.SetWindowPos(w.hwnd, above_w.hwnd, 0, 0, 0, 0,
                                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
                break
            pending = next_round
        # restoring or maximizing a window takes the focus: give it back
        if target_fg and not user32.IsIconic(target_fg) and user32.GetForegroundWindow() != target_fg:
            user32.SetForegroundWindow(target_fg)
        if memory is not None:
            memory.placed(homes(wins))
    log.info("arrange: %d windows, %d %s, %d overlapping",
             len(wins), len(moves) if dry_run else moved,
             "to move" if dry_run else "moved", len(stacks))
    return {"windows": len(wins), "moves": len(moves), "overlapping": len(stacks),
            "dry_run": dry_run, "actions": actions}


def homes(wins: list[Win]) -> list[tuple[int, str, tuple[str, str, tuple[int, ...]]]]:
    """Where the plan put each window, for WindowMemory.placed()."""
    out = []
    for w in wins:
        p, _host = resolve(w)
        if p is not None and not p.keep:
            out.append((w.hwnd, w.process, (p.mon.name, p.mon.layout_id, p.zones)))
    return out


def zone_block(w: Win) -> tuple[Monitor, tuple[int, ...]] | None:
    """The managed monitor and zones w fills now (maximized: all of them), else None."""
    if w.minimized or not w.monitor.managed:
        return None
    if w.maximized:
        return w.monitor, tuple(range(len(w.monitor.zones)))
    return (w.monitor, w.current) if w.current else None


def window_place(cfg: dict, hwnd: int, preset: str | None = None) -> tuple[Win, tuple | None] | None:
    """(the window, (monitor name, layout id, zones) it fills now or None), for learning
    where the user puts windows. None if the arranger doesn't manage that window."""
    user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    cfg = resolve_config(cfg, preset)
    monitors = load_monitors(cfg)
    w = next((w for w in load_windows(monitors, cfg) if w.hwnd == hwnd), None)
    if w is None:
        return None
    block = zone_block(w)
    return w, ((block[0].name, block[0].layout_id, block[1]) if block else None)


def slot_marks(m: Monitor, cfg: dict) -> dict[int, tuple[str, bool]]:
    """Zone -> (program, low) of m's `slots` for its current layout."""
    out = {}
    for z, value in (cfg.get("slots", {}).get(m.name, {}) or {}).get(m.layout_id, {}).items():
        program, low = slot_entry(value)
        if program and str(z).isdigit() and int(z) < len(m.zones):
            out[int(z)] = (program.lower(), low)
    return out


def plan_new(monitors: list[Monitor], wins: list[Win], cfg: dict, w: Win) -> Placement | None:
    """Where w, a window that just opened, should go, without moving any other window.
    None: leave it (maximized, or already alone in a zone block).

    A zone is free if no other window overlaps it. In order: a free zone of its program's
    `slots`; its rule's zones, then the places the user puts its program; a free zone on
    its own monitor (the nearest), then on its rule's monitors and `fill_order` (zones not
    slotted for another program first; an empty monitor with `spans` gets spans["1"]).
    Nothing free: it covers a zone on its own monitor (a low slot, else an Any tile, else the
    nearest), as an active window does in plan()."""
    managed = [m for m in monitors if m.managed]
    if not managed or w.maximized or w.minimized:
        return None
    others = [o for o in wins if o is not w and not o.minimized]
    free = {m: [z for z, r in enumerate(m.zones) if not any(overlaps(o.frame, r) for o in others)]
            for m in managed}
    marks = {m: slot_marks(m, cfg) for m in managed}
    program = w.process.lower()

    if w.current and w.monitor in free and all(z in free[w.monitor] for z in w.current):
        mine = all(marks[w.monitor].get(z, (program,))[0] == program for z in w.current)
        if mine:
            return None  # opened in a zone block of its own: leave it

    # 1. its program's slots
    for m in managed:
        for z, (prog, _low) in sorted(marks[m].items()):
            if prog == program and z in free[m]:
                return Placement(m, (z,))

    # 2. its rule's zones, then where the user puts this program (whole block if free)
    by_name = {}
    for m in managed:
        by_name.setdefault(m.name, m)
        by_name.setdefault(m.model, m)
    rule_mons = [by_name[n] for n in w.prefer if n in by_name]
    cands = [(m, (z,)) for m in rule_mons for z in w.prefer_zones if 0 <= z < len(m.zones)]
    cands += [(m, zs) for m, zs in w.learned if m in free]
    for m, zs in cands:
        if all(z in free[m] for z in zs):
            return Placement(m, tuple(zs))

    # 3. a free zone: its own monitor first
    c = center(w.frame)

    def best_free(m: Monitor) -> Placement | None:
        if not free[m]:
            return None
        if len(free[m]) == len(m.zones) and (spec := m.spans.get("1")):
            if spec == "max":
                return Placement(m, tuple(range(len(m.zones))), maximize=True)
            if isinstance(spec, list) and len(spec) == 1:
                return Placement(m, tuple(sorted(spec[0])))
        z = min(free[m], key=lambda i: (marks[m].get(i, (program,))[0] != program,
                                        math.dist(center(m.zones[i]), c), i))
        return Placement(m, (z,))

    fill = [by_name[n] for n in cfg.get("fill_order", []) if n in by_name]
    own = [w.monitor] if w.monitor.managed else []
    for m in dict.fromkeys(own + rule_mons + fill + managed):
        if p := best_free(m):
            return p

    # 4. nothing free: cover a zone, in front
    m = w.monitor if w.monitor.managed else (fill or managed)[0]
    z = min(range(len(m.zones)), key=lambda i: (
        0 if marks[m].get(i, ("", False))[1] else 1 if i not in marks[m] else 2,
        math.dist(center(m.zones[i]), c), i))
    return Placement(m, (z,))


def place_new(cfg: dict, hwnd: int, preset: str | None = None, memory=None,
              dry_run: bool = False) -> dict:
    """Put a window that just opened in a zone (see plan_new). Other windows stay put."""
    user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    cfg = resolve_config(cfg, preset)
    monitors = load_monitors(cfg)
    wins = load_windows(monitors, cfg)
    w = next((w for w in wins if w.hwnd == hwnd), None)
    if w is None or not w.auto_place:
        return {"placed": False}
    if memory is not None:
        memory.annotate(wins, monitors)
    p = plan_new(monitors, wins, cfg, w)
    if p is None:
        return {"placed": False}
    action = f"{w.label()} -> {_describe(p)} (opened)"
    log.info("%s%s", "[dry run] " if dry_run else "", action)
    if dry_run:
        return {"placed": True, "dry_run": True, "action": action}
    fg = user32.GetForegroundWindow()
    rect = p.mon.work if p.maximize else p.mon.placement_rect(p.zones)
    ok = move_window(w, rect, p.maximize)
    if fg and user32.GetForegroundWindow() != fg and not user32.IsIconic(fg):
        user32.SetForegroundWindow(fg)
    if ok and memory is not None:
        memory.placed([(w.hwnd, w.process, (p.mon.name, p.mon.layout_id, p.zones))])
    return {"placed": ok, "action": action}


SNAP_TOL_PX = 20


def snap_up_step(zones: list[Rect], frame: Rect, maximized: bool,
                 normal: Rect | None = None) -> tuple[str, Rect | None]:
    """What "snap up" does with a window on a monitor with these zones:
    ("keys", None) - a zone is above it: FancyZones moves it there (Win+Up);
    ("maximize", None) - it is at the top already;
    ("move", rect) - it is maximized: it goes to the bottom zone below where it was
    before (`normal`, its restored position), so the key cycles bottom -> top -> max."""
    if not zones:
        return ("keys", None)
    if maximized:
        ref = normal or frame
        lowest = max(z[3] for z in zones)
        bottom = [z for z in zones if z[3] >= lowest - SNAP_TOL_PX]
        cx = (ref[0] + ref[2]) / 2

        def overlap(z: Rect) -> int:
            return max(0, min(z[2], ref[2]) - max(z[0], ref[0]))

        return ("move", min(bottom, key=lambda z: (-overlap(z), abs((z[0] + z[2]) / 2 - cx))))
    above = any(z[3] <= frame[1] + SNAP_TOL_PX and min(z[2], frame[2]) > max(z[0], frame[0])
                for z in zones)
    return ("keys", None) if above else ("maximize", None)


def snap_up(cfg: dict, preset: str | None = None) -> None:
    """The snap-up key on the foreground window: see snap_up_step. The window ends up where
    the user asked, so the move is not marked as ours (it is learned like a FancyZones snap)."""
    from macros import send_combo  # macros doesn't import arranger; keep it that way

    user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    h = user32.GetForegroundWindow()
    mon = None
    if h and not user32.IsIconic(h):
        hmon = user32.MonitorFromWindow(h, MONITOR_DEFAULTTONEAREST)
        mon = next((m for m in load_monitors(resolve_config(cfg, preset)) if m.handle == hmon), None)
    maximized = bool(h and user32.IsZoomed(h))
    normal = None
    if maximized:
        wp = WINDOWPLACEMENT()
        wp.length = ctypes.sizeof(wp)
        if user32.GetWindowPlacement(h, ctypes.byref(wp)):
            normal = _rect(wp.rcNormalPosition)
    step, rect = snap_up_step(mon.zones if mon else [], frame_rect(h) if h else (0, 0, 0, 0),
                              maximized, normal)
    log.info("snap up: %s", step)
    if step == "maximize":
        user32.ShowWindow(h, SW_MAXIMIZE)
    elif step == "move":
        w = Win(h, window_text(h), class_name(h), process_name(h), 0, frame_rect(h), True, mon)
        _move_window(w, rect, False)
    else:
        send_combo("win+up")


def monitor_title(m: Monitor) -> str:
    """The monitor's own name from its EDID, e.g. 'DELL U2713HM'."""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"SYSTEM\CurrentControlSet\Enum\DISPLAY"
                            rf"\{m.model}\{m.instance}\Device Parameters") as k:
            edid, _ = winreg.QueryValueEx(k, "EDID")
    except OSError:
        return m.name
    for i in range(54, 126, 18):
        if edid[i:i + 5] == b"\0\0\0\xfc\0":
            return edid[i + 5:i + 18].split(b"\n")[0].decode("cp437").strip() or m.name
    return m.name


def layout_snapshot(cfg: dict) -> dict:
    """Monitors, their FancyZones tiles and the running programs, for the GUI."""
    user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    base_cfg = {k: v for k, v in cfg.items() if k not in ("layouts", "presets")}
    monitors = load_monitors(base_cfg)
    _applied, custom_list, custom = _read_fancyzones()
    sorted_custom = sorted(custom_list, key=lambda c: str(c.get("name", "")).lower())

    def options_for(m: Monitor) -> list[dict]:
        out = []
        for c in sorted_custom:
            if res := _zones_for_layout(c["uuid"], m.work, custom):
                out.append({"id": c["uuid"], "name": res[0], "zones": [list(z) for z in res[1]]})
        return out

    return {
        "monitors": [{"name": m.name, "title": monitor_title(m), "rect": list(m.rect),
                      "work": list(m.work), "layout": m.layout, "layout_id": m.layout_id,
                      "zones": [list(z) for z in m.zones], "managed": m.managed,
                      "ignored": m.ignored, "layout_options": options_for(m)} for m in monitors],
        "programs": sorted({w.process for w in load_windows(monitors, base_cfg) if w.process},
                           key=str.lower),
    }


def describe(cfg: dict, preset: str | None = None) -> str:
    user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    cfg = resolve_config(cfg, preset)
    monitors = load_monitors(cfg)
    lines = ["Monitors (left to right):"]
    for m in monitors:
        state = "managed" if m.managed else "ignored"
        lines.append(f"  {m.name:<10} {m.rect[2]-m.rect[0]}x{m.rect[3]-m.rect[1]} at {m.rect[:2]}"
                     f"  layout '{m.layout}' ({len(m.zones)} zones)  {state}")
    lines.append("Windows (top of z-order first):")
    for w in load_windows(monitors, cfg):
        where = ("minimized" if w.minimized else
                 "maximized" if w.maximized else
                 f"zone {'+'.join(str(z + 1) for z in w.current)}" if w.current else
                 "unzoned, fully visible" if w.visible else "unzoned")
        lines.append(f"  [{w.priority:>3}] {w.label():<64} {w.monitor.name:<10} {where}")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent / "config.json"))
    ap.add_argument("--preset", help="layout preset name under arrange.presets")
    ap.add_argument("--cycle", action="store_true",
                    help="as a repeat press: windows of the same program trade places")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--list", action="store_true", help="show monitors and windows, move nothing")
    g.add_argument("--dry-run", action="store_true", help="print the plan, move nothing")
    ap.add_argument("--keep-active", action="store_true",
                    help="with --cycle: the active window stays on top in its place")
    args = ap.parse_args()
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # window titles are arbitrary Unicode
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8")).get("arrange", {})
    if args.list:
        print(describe(cfg, preset=args.preset))
    else:
        arrange(cfg, dry_run=args.dry_run, preset=args.preset, cycle=args.cycle,
                keep_active=args.keep_active)


if __name__ == "__main__":
    main()
