"""G-key macros: config validation, global hotkeys and the actions they run.

The daemon gets G-key presses from the iCUE SDK and runs the key's action: the
entry in `apps` for the foreground program, otherwise `action`. A key's `trigger`
is an optional extra global hotkey for the same thing.

Importing this has no side effects and needs no cuesdk (the GUI imports it too).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import math
import os
import re
import subprocess
import threading
import time

log = logging.getLogger("gkeys.macros")

ACTION_TYPES = ("none", "arrange", "keys", "open", "run")
COLOR_STATES = ("running", "success", "failed", "active")

MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000
WM_HOTKEY, WM_QUIT, WM_APP = 0x0312, 0x0012, 0x8000

_MODS = {"ctrl": MOD_CONTROL, "control": MOD_CONTROL, "alt": MOD_ALT, "shift": MOD_SHIFT,
         "win": MOD_WIN, "super": MOD_WIN}
_VK = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "pause": 0x13, "capslock": 0x14, "esc": 0x1B,
    "space": 0x20, "pageup": 0x21, "pagedown": 0x22, "end": 0x23, "home": 0x24, "left": 0x25,
    "up": 0x26, "right": 0x27, "down": 0x28, "printscreen": 0x2C, "insert": 0x2D, "delete": 0x2E,
    "scrolllock": 0x91, "volumemute": 0xAD, "volumedown": 0xAE, "volumeup": 0xAF,
    "medianext": 0xB0, "mediaprev": 0xB1, "mediastop": 0xB2, "mediaplay": 0xB3,
}
# Keys that need KEYEVENTF_EXTENDEDKEY when sent.
_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E, 0x5B,
             *range(0xAD, 0xB4)}


def parse_combo(combo: str) -> tuple[int, int]:
    """'ctrl+alt+f5' -> (modifier flags, virtual key code)."""
    if not isinstance(combo, str) or not combo.strip():
        raise ValueError("empty key combo")
    mods, vk = 0, None
    for part in combo.lower().replace(" ", "").split("+"):
        if part in _MODS:
            mods |= _MODS[part]
            continue
        if vk is not None:
            raise ValueError(f"{combo!r} has more than one main key")
        if re.fullmatch(r"f([1-9]|1\d|2[0-4])", part):
            vk = 0x70 + int(part[1:]) - 1
        elif re.fullmatch(r"[a-z0-9]", part):
            vk = ord(part.upper())
        elif part in _VK:
            vk = _VK[part]
        else:
            raise ValueError(f"unknown key {part!r} in {combo!r}")
    if vk is None:
        raise ValueError(f"{combo!r} has no main key")
    return mods, vk


# ---- validation ---------------------------------------------------------------


def _is_color(c) -> bool:
    return (isinstance(c, list) and len(c) == 3
            and all(type(v) is int and 0 <= v <= 255 for v in c))


def _is_num(v, lo=-math.inf, hi=math.inf) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v) and lo <= v <= hi)


def _action_problem(a) -> str | None:
    if a is None:
        return None
    if not isinstance(a, dict):
        return "action must be an object"
    t = a.get("type", "none")
    if t not in ACTION_TYPES:
        return f"unknown action type {t!r}"
    if t == "keys":
        try:
            parse_combo(a.get("keys"))
        except ValueError as e:
            return str(e)
    if t == "open" and not (isinstance(a.get("target"), str) and a["target"].strip()):
        return "open needs a target"
    if t == "run":
        cmd = a.get("command")
        if not (isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd)
                and cmd[0].strip()):
            return "run needs a command (a list: program, then arguments)"
        if not isinstance(a.get("cwd") or "", str):
            return "cwd must be text"
    return None


def _slot_problems(slots) -> list[str]:
    """arrange.slots: monitor -> layout id -> zone index -> program."""
    if not isinstance(slots, dict):
        return ["arrange.slots must be an object"]
    out = []
    for mon, layouts in slots.items():
        for layout, zones in (layouts.items() if isinstance(layouts, dict) else [("", None)]):
            if not isinstance(zones, dict):
                out.append(f"arrange.slots.{mon}: expected layout -> zone -> program")
                continue
            for z, program in zones.items():
                if not re.fullmatch(r"\d+", z):
                    out.append(f"arrange.slots.{mon}: {z!r} is not a zone number")
                if not isinstance(program, str) or not program.strip() or re.search(r"[\\/]", program):
                    out.append(f"arrange.slots.{mon} zone {z}: program must be a file name")
    return out


def has_action(key_cfg: dict) -> bool:
    """Whether the key does something in at least one program."""
    actions = [key_cfg.get("action"), *(key_cfg.get("apps") or {}).values()]
    return any((a or {}).get("type", "none") != "none" for a in actions)


def action_for(key_cfg: dict, app: str | None) -> dict:
    for name, action in (key_cfg.get("apps") or {}).items():
        if app and name.lower() == app.lower():
            return action or {}
    return key_cfg.get("action") or {}


def validate_config(cfg) -> list[str]:
    """Human-readable problems with the lighting and macro settings; [] if valid."""
    if not isinstance(cfg, dict):
        return ["config must be an object"]
    out = []
    colors = cfg.get("colors")
    if not isinstance(colors, dict):
        out.append("colors is missing")
    else:
        out += [f"colors.{s}: must be three whole numbers from 0 to 255"
                for s in COLOR_STATES if not _is_color(colors.get(s))]
    for name, lo, hi in (("fps", 1, 120), ("breathing_period_s", 0.1, 60), ("breathing_min", 0, 1),
                         ("success_hold_s", 0, 86400), ("failed_hold_s", 0, 86400),
                         ("fade_s", 0, 60)):
        if not _is_num(cfg.get(name), lo, hi):
            out.append(f"{name}: must be a number from {lo} to {hi}")
    prio = cfg.get("layer_priority", 200)
    if type(prio) is not int or not 0 <= prio <= 255:
        out.append("layer_priority: must be a whole number from 0 to 255")

    keys = cfg.get("keys", {})
    if not isinstance(keys, dict):
        return out + ["keys must be an object"]
    seen: dict[tuple[int, int], str] = {}
    arrange = cfg.get("arrange", {})
    if not isinstance(arrange, dict):
        out.append("arrange must be an object")
    else:
        out += _slot_problems(arrange.get("slots", {}))
    legacy = arrange.get("hotkey") if isinstance(arrange, dict) else None
    if legacy:
        try:
            seen[parse_combo(legacy)] = "arrange.hotkey"
        except ValueError as e:
            out.append(f"arrange.hotkey: {e}")
    for name, k in keys.items():
        if not re.fullmatch(r"G([1-9]|1\d|20)", name):
            out.append(f"{name}: not a G-key name")
            continue
        if not isinstance(k, dict):
            out.append(f"{name}: must be an object")
            continue
        if not isinstance(k.get("label") or "", str):
            out.append(f"{name}: label must be text")
        if k.get("color") is not None and not _is_color(k["color"]):
            out.append(f"{name}: color must be three whole numbers from 0 to 255")
        actions = [("", k.get("action"))]
        apps = k.get("apps") or {}
        if isinstance(apps, dict):
            actions += [(f" in {app}", a) for app, a in apps.items()]
            if any(not app.strip() for app in apps):
                out.append(f"{name}: an app name is empty")
        else:
            out.append(f"{name}: apps must be an object")
        for where, a in actions:
            if problem := _action_problem(a):
                out.append(f"{name}{where}: {problem}")
        combo = k.get("trigger")
        if not combo:
            continue
        try:
            parsed = parse_combo(combo)
        except ValueError as e:
            out.append(f"{name}: trigger: {e}")
            continue
        if parsed in seen:
            out.append(f"{name}: trigger {combo} is already used by {seen[parsed]}")
        seen.setdefault(parsed, name)
        if not parsed[0] and not 0x7C <= parsed[1] <= 0x87:  # bare F13-F24 are fine
            out.append(f"{name}: trigger {combo} needs Ctrl, Alt, Shift or Win")
        for where, a in actions:
            if (isinstance(a, dict) and a.get("type") == "keys" and not _action_problem(a)
                    and parse_combo(a["keys"]) == parsed):
                out.append(f"{name}{where}: would send its own trigger")
    return out


# ---- sending keys ---------------------------------------------------------------


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _MOUSEINPUT(ctypes.Structure):  # only here to give the union its full size
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _UNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _UNION)]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
_user32.SendInput.restype = wt.UINT
_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short
_user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
_user32.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
_user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
_user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
_user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]

_MOD_VKS = ((MOD_CONTROL, 0x11), (MOD_ALT, 0x12), (MOD_SHIFT, 0x10), (MOD_WIN, 0x5B))


def _key_input(vk: int, up: bool) -> _INPUT:
    flags = (0x1 if vk in _EXTENDED else 0) | (0x2 if up else 0)
    return _INPUT(1, _UNION(ki=_KEYBDINPUT(vk, 0, flags, 0, 0)))


def combo_events(combo: str) -> list[tuple[int, bool]]:
    """(virtual key, is key-up) in the order they are sent."""
    mods, vk = parse_combo(combo)
    held = [v for flag, v in _MOD_VKS if mods & flag]
    return ([(v, False) for v in held] + [(vk, False), (vk, True)]
            + [(v, True) for v in reversed(held)])


def send_combo(combo: str) -> None:
    events = combo_events(combo)
    # iCUE may still be holding the trigger's modifiers; they'd mix into our combo.
    deadline = time.monotonic() + 1.0
    while (any(_user32.GetAsyncKeyState(v) & 0x8000 for v in (0x10, 0x11, 0x12, 0x5B, 0x5C))
           and time.monotonic() < deadline):
        time.sleep(0.01)
    arr = (_INPUT * len(events))(*(_key_input(v, up) for v, up in events))
    if _user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT)) != len(events):
        raise OSError("Windows blocked the keystroke (is an elevated window focused?)")


def run_action(action: dict | None, arrange) -> None:
    """Run one action now. `arrange` is called for the arrange type."""
    action = action or {}
    t = action.get("type", "none")
    if t == "arrange":
        result = arrange()
        if "error" in result:
            raise RuntimeError(result["error"])
    elif t == "keys":
        send_combo(action["keys"])
    elif t == "open":
        target = os.path.expandvars(action["target"]).strip()
        # Windows shows a blocking error dialog for a missing path; fail instead.
        if os.path.isabs(target) and not os.path.exists(target):
            raise FileNotFoundError(f"{target} does not exist")
        os.startfile(target)
    elif t == "run":
        subprocess.Popen([os.path.expandvars(a) for a in action["command"]],
                         cwd=os.path.expandvars(action.get("cwd") or "") or None,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)


# ---- global hotkeys -----------------------------------------------------------


class Hotkeys:
    """All global hotkeys on one thread with a message loop. set() replaces them."""

    def __init__(self, callback):
        self.callback = callback  # called with the name, on its own thread
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._done = threading.Event()
        self._want: dict[str, str] = {}
        self._failed: list[str] = []
        self._thread = threading.Thread(target=self._run, name="hotkeys", daemon=True)
        self._tid = 0

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(5)

    def set(self, combos: dict[str, str]) -> list[str]:
        """name -> combo. Returns warnings for combos that couldn't be registered."""
        with self._lock:
            self._want = dict(combos)
            self._done.clear()
            _user32.PostThreadMessageW(self._tid, WM_APP, 0, 0)
            if not self._done.wait(5):
                return ["hotkey thread did not respond"]
            return list(self._failed)

    def stop(self) -> None:
        if self._tid:
            _user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)

    def _run(self) -> None:
        self._tid = _kernel32.GetCurrentThreadId()
        msg = wt.MSG()
        _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # create the message queue
        self._ready.set()
        names: dict[int, str] = {}
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY and msg.wParam in names:
                threading.Thread(target=self.callback, args=(names[msg.wParam],),
                                 name="macro", daemon=True).start()
            elif msg.message == WM_APP:
                for i in names:
                    _user32.UnregisterHotKey(None, i)
                names, self._failed = {}, []
                for i, (name, combo) in enumerate(self._want.items(), 1):
                    mods, vk = parse_combo(combo)
                    if _user32.RegisterHotKey(None, i, mods | MOD_NOREPEAT, vk):
                        names[i] = name
                        log.info("%s hotkey: %s", name, combo)
                    else:
                        self._failed.append(f"{name}: hotkey {combo} is taken by another app")
                        log.error(self._failed[-1])
                self._done.set()
        for i in names:
            _user32.UnregisterHotKey(None, i)
