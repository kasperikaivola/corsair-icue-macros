"""Non-Tk logic for the G-key editor: config document, daemon client, helpers.

Everything here works without a display so it can be unit tested. It imports
`macros` (validation + combo parser) but never `gkeys_daemon` or `cuesdk`.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

try:
    import macros
except ImportError:  # run from another directory
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import macros

parse_combo = macros.parse_combo
ACTION_TYPES = macros.ACTION_TYPES
DEFAULT_PRESET = macros.DEFAULT_PRESET

KEY_COUNT = 18
COLUMNS = 3
KEY_NAMES = tuple(f"G{i}" for i in range(1, KEY_COUNT + 1))
STATES = ("idle", "running", "success", "failed", "active")
COLOR_STATES = ("running", "success", "failed", "active")

# What the daemon assumes when a setting is missing (display only; never written unasked).
SETTING_DEFAULTS = {"fps": 30, "layer_priority": 200, "breathing_period_s": 1.6,
                    "breathing_min": 0.15, "success_hold_s": 10, "failed_hold_s": 0,
                    "fade_s": 1.5, "run_as_admin": False}
DEFAULT_STATE_COLORS = {"running": [0, 120, 255], "success": [0, 255, 60],
                        "failed": [255, 0, 0], "active": [0, 220, 200]}

ACTION_LABELS = {
    "none": "Nothing (the key does nothing here)",
    "arrange": "Tidy windows",
    "snap": "Snap the active window to the grid",
    "keys": "Send a key combination",
    "powertoys": "Launch a PowerToys tool",
    "open": "Open a URL, file, folder or app",
    "run": "Run a program",
}
SNAP_LABELS = {"left": "Left (like Win+Left)", "right": "Right (like Win+Right)",
               "up": "Up (like Win+Up)", "down": "Down (like Win+Down)"}
POWERTOYS_TOOLS = macros.POWERTOYS_TOOLS
POWERTOYS_LABELS = {tid: label for tid, label, _, _ in POWERTOYS_TOOLS}


@dataclass(frozen=True)
class Setting:
    name: str
    label: str
    unit: str
    kind: str  # "int" | "float"
    lo: float
    hi: float
    hint: str


SETTINGS = (
    Setting("breathing_period_s", "Breathing period", "seconds", "float", 0.1, 60,
            "One full breathe in and out while a task is running."),
    Setting("breathing_min", "Breathing dimmest level", "0 (off) to 1 (full)", "float", 0, 1,
            "How dim the key gets at the bottom of each breath."),
    Setting("success_hold_s", "Keep success color for", "seconds", "float", 0, 86400,
            "After success the key stays solid, then fades back to its resting color."),
    Setting("failed_hold_s", "Keep failed color for", "seconds (0 = until next state)", "float",
            0, 86400, "0 keeps red until something else happens on that key."),
    Setting("fade_s", "Fade-out time", "seconds", "float", 0, 60,
            "How long the fade back to the resting color takes."),
    Setting("fps", "Animation frame rate", "frames per second", "int", 1, 120,
            "Higher is smoother but uses a bit more CPU."),
    Setting("layer_priority", "Lighting layer priority", "0 to 255", "int", 0, 255,
            "Higher wins over other programs that also control the keyboard lights."),
)
SETTINGS_BY_NAME = {s.name: s for s in SETTINGS}


class ConfigError(Exception):
    """The config file can't be read or isn't usable."""


class ValidationFailed(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


class ConflictError(Exception):
    """The file changed on disk since it was loaded (or vanished)."""


# ---- key names ----------------------------------------------------------------


def key_number(name: str) -> int:
    return int(name[1:])


def key_row(name: str) -> int:
    """0-based row of G1..G18 (3 per row)."""
    return (key_number(name) - 1) // COLUMNS


def key_col(name: str) -> int:
    return (key_number(name) - 1) % COLUMNS


def row_keys(name: str) -> list[str]:
    r = key_row(name)
    return [f"G{r * COLUMNS + c + 1}" for c in range(COLUMNS)]


# ---- colors -------------------------------------------------------------------


def parse_color(text: str) -> list[int] | None:
    """'#0078ff', '0078ff', '#07f' or '0, 120, 255' -> [r, g, b]; '' -> None. ValueError if bad."""
    t = (text or "").strip()
    if not t:
        return None
    if "," in t:
        parts = [p.strip() for p in t.strip("[]()").split(",")]
        if len(parts) != 3 or not all(re.fullmatch(r"\d{1,3}", p) for p in parts):
            raise ValueError("write the color as #rrggbb or three numbers 0-255")
        vals = [int(p) for p in parts]
        if any(v > 255 for v in vals):
            raise ValueError("color numbers must be 0-255")
        return vals
    h = t.lstrip("#")
    if re.fullmatch(r"[0-9a-fA-F]{3}", h):
        h = "".join(c * 2 for c in h)
    if not re.fullmatch(r"[0-9a-fA-F]{6}", h):
        raise ValueError("write the color as #rrggbb (for example #0078ff)")
    return [int(h[i:i + 2], 16) for i in (0, 2, 4)]


def color_hex(color) -> str:
    return "#%02x%02x%02x" % tuple(color)


def _lin(c: float) -> float:
    c /= 255
    return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4


def luminance(color) -> float:
    r, g, b = (_lin(c) for c in color)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a, b) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def text_color_for(color) -> str:
    """Black or white, whichever reads better on `color`."""
    return "#000000" if contrast_ratio(color, (0, 0, 0)) >= contrast_ratio(color, (255, 255, 255)) \
        else "#ffffff"


def parse_number(text: str, setting: Setting):
    """Parse a settings field. Returns int/float. ValueError with a readable message."""
    t = (text or "").strip().replace(",", ".")
    if not t:
        raise ValueError("enter a number")
    if setting.kind == "int":
        if not re.fullmatch(r"[+-]?\d+", t):
            raise ValueError("enter a whole number")
        v: float = int(t)
    else:
        try:
            v = int(t) if re.fullmatch(r"[+-]?\d+", t) else float(t)
        except ValueError:
            raise ValueError("enter a number") from None
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError("enter a number")
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if not setting.lo <= v <= setting.hi:
        lo = int(setting.lo) if setting.lo == int(setting.lo) else setting.lo
        hi = int(setting.hi) if setting.hi == int(setting.hi) else setting.hi
        raise ValueError(f"must be between {lo} and {hi}")
    return v


# ---- key combos ---------------------------------------------------------------

_TOKEN_VK = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "pause": 0x13, "capslock": 0x14, "esc": 0x1B,
    "space": 0x20, "pageup": 0x21, "pagedown": 0x22, "end": 0x23, "home": 0x24, "left": 0x25,
    "up": 0x26, "right": 0x27, "down": 0x28, "printscreen": 0x2C, "insert": 0x2D, "delete": 0x2E,
    "scrolllock": 0x91, "volumemute": 0xAD, "volumedown": 0xAE, "volumeup": 0xAF,
    "medianext": 0xB0, "mediaprev": 0xB1, "mediastop": 0xB2, "mediaplay": 0xB3,
}
_VK_TOKEN = {v: k for k, v in _TOKEN_VK.items()}
MEDIA_KEY_NAMES = ("mediaplay", "medianext", "mediaprev", "mediastop",
                   "volumeup", "volumedown", "volumemute")
_MOD_ORDER = ("ctrl", "alt", "shift", "win")
_MOD_VKS = {0x10: "shift", 0xA0: "shift", 0xA1: "shift",
            0x11: "ctrl", 0xA2: "ctrl", 0xA3: "ctrl",
            0x12: "alt", 0xA4: "alt", 0xA5: "alt",
            0x5B: "win", 0x5C: "win"}
# modifier bits of the `state` argument to ComboRecorder.press
_STATE_SHIFT, _STATE_CTRL, _STATE_ALT = 0x1, 0x4, 0x20000


def vk_to_token(vk: int) -> str | None:
    """Windows virtual key -> the name the daemon's combo syntax uses, or None."""
    if 0x70 <= vk <= 0x87:
        return f"f{vk - 0x6F}"
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk).lower()
    return _VK_TOKEN.get(vk)


def normalize_combo(combo: str) -> str:
    """Canonical text for a valid combo ('Alt+Ctrl+F5' -> 'ctrl+alt+f5'). ValueError if bad."""
    mods, vk = parse_combo(combo)
    names = [n for n, flag in zip(_MOD_ORDER, (macros.MOD_CONTROL, macros.MOD_ALT,
                                               macros.MOD_SHIFT, macros.MOD_WIN)) if mods & flag]
    return "+".join(names + [vk_to_token(vk) or ""])


def combo_key(combo: str):
    try:
        return parse_combo(combo)
    except (ValueError, TypeError):
        return None


class ComboRecorder:
    """Turns key press/release events (Windows VK codes) into a combo string."""

    def __init__(self):
        self.held: set[str] = set()
        self.result: str | None = None
        self.message = "Hold modifiers and press a key"

    def current(self) -> str:
        return "+".join(m for m in _MOD_ORDER if m in self.held)

    def press(self, vk: int, state: int = 0) -> str | None:
        """Feed a KeyPress. Returns the finished combo, or None while still waiting."""
        if self.result:
            return self.result
        if vk in _MOD_VKS:
            self.held.add(_MOD_VKS[vk])
            self.message = (self.current() + "+ ...")
            return None
        mods = set(self.held)
        if state & _STATE_SHIFT:
            mods.add("shift")
        if state & _STATE_CTRL:
            mods.add("ctrl")
        if state & _STATE_ALT:
            mods.add("alt")
        token = vk_to_token(vk)
        if token is None:
            self.message = "That key can't be used here - try another, or type it in"
            return None
        combo = "+".join([m for m in _MOD_ORDER if m in mods] + [token])
        self.result = combo
        return combo

    def release(self, vk: int) -> None:
        if vk in _MOD_VKS and not self.result:
            self.held.discard(_MOD_VKS[vk])
            self.message = (self.current() + "+ ...") if self.held else \
                "Hold modifiers and press a key"


# ---- actions ------------------------------------------------------------------

ACTION_FIELDS = {"none": (), "arrange": ("preset", "keep_active_on_top"), "snap": ("direction",), "keys": ("keys",),
                 "powertoys": ("tool",), "open": ("target",), "run": ("command", "cwd")}


def normalize_action(a, default_preset: str = DEFAULT_PRESET) -> dict:
    """Canonical form (known fields only) for comparing two actions."""
    if not isinstance(a, dict):
        return {"type": "none"}
    t = a.get("type", "none")
    out: dict[str, Any] = {"type": t}
    for f in ACTION_FIELDS.get(t, ()):
        v = a.get(f)
        if f == "preset" and isinstance(v, str):
            v = v.strip()
            if not v or v.lower() == default_preset.lower():
                v = None
        if f == "keep_active_on_top":
            v = True if v is True else None  # off is the default: not stored
        if f == "cwd":
            v = v or None
        if f == "command":
            v = list(v) if isinstance(v, list) else v
        if v not in (None, ""):
            out[f] = v
    return out


def merge_action(cur, n: dict) -> dict:
    """The new normalized action `n`, keeping unknown extra fields of `cur` if the type is same."""
    base = dict(cur) if isinstance(cur, dict) and cur.get("type") == n["type"] else {}
    for k in ACTION_FIELDS.get(n["type"], ()):
        base.pop(k, None)
    base.update(n)
    return {"type": n["type"], **{k: x for k, x in base.items() if k != "type"}}


def action_summary(a, default_preset: str = DEFAULT_PRESET) -> str:
    n = normalize_action(a, default_preset)
    t = n["type"]
    if t == "none":
        return ""
    if t == "arrange":
        if n.get("preset"):
            return f"tidy ({n['preset']})"
        return f"tidy ({default_preset})" if default_preset != DEFAULT_PRESET else "tidy windows"
    if t == "snap":
        return "snap " + str(n.get("direction", "?"))
    if t == "keys":
        return "keys " + str(n.get("keys", "?"))
    if t == "powertoys":
        tid = str(n.get("tool", ""))
        return POWERTOYS_LABELS.get(tid, tid or "PowerToys")
    if t == "open":
        return "open " + str(n.get("target", "?"))
    if t == "run":
        cmd = n.get("command")
        return "run " + (os.path.basename(str(cmd[0])) if isinstance(cmd, list) and cmd else "?")
    return str(t)


# ---- JSON formatting ----------------------------------------------------------

_LINE = 88


def _scalar(v) -> str:
    return json.dumps(v, ensure_ascii=False, allow_nan=False)


def _flat(v) -> str | None:
    """One-line text for scalars and (nested) lists of them; None if v holds a dict."""
    if isinstance(v, dict):
        return None
    if isinstance(v, list):
        parts = [_flat(x) for x in v]
        return None if any(p is None for p in parts) else "[" + ", ".join(parts) + "]"
    return _scalar(v)


def _dump(v, level: int, indent: int) -> str:
    pad = " " * (indent * (level + 1))
    end = " " * (indent * level)
    if isinstance(v, dict):
        if not v:
            return "{}"
        items = [f"{pad}{_scalar(str(k))}: {_dump(x, level + 1, indent)}" for k, x in v.items()]
        return "{\n" + ",\n".join(items) + "\n" + end + "}"
    if isinstance(v, list):
        if not v:
            return "[]"
        flat = _flat(v)
        if flat is not None and len(flat) + indent * level <= _LINE:
            return flat
        return "[\n" + ",\n".join(pad + _dump(x, level + 1, indent) for x in v) + "\n" + end + "]"
    return _scalar(v)


def dumps(obj, indent: int = 2) -> str:
    """Indent-2 JSON where short lists of numbers/strings (colors...) stay on one line."""
    return _dump(obj, 0, indent) + "\n"


def _reject_constant(name):
    raise ValueError(f"{name} is not valid JSON")


# ---- the config document ------------------------------------------------------

_ENTRY_ORDER = ("label", "color", "trigger", "action", "apps")
SUGGESTED_APP = "Code - Insiders.exe"
UNDO_STEPS = 100


def _digest(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class ConfigDoc:
    """The config.json being edited: data + what was on disk when it was loaded."""

    def __init__(self, path: str, data: dict, raw: bytes):
        self.path = os.path.abspath(path)
        self.data = data
        self._history: list[dict] = []  # what was saved before each save
        self._set_baseline(raw)

    # -- loading
    @classmethod
    def load(cls, path: str) -> "ConfigDoc":
        data, raw = cls._read(path)
        return cls(path, data, raw)

    @staticmethod
    def _read(path: str):
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except FileNotFoundError:
            raise ConfigError(f"Config file not found:\n{path}") from None
        except OSError as e:
            raise ConfigError(f"Can't read {path}:\n{e}") from None
        try:
            data = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_constant)
        except UnicodeDecodeError as e:
            raise ConfigError(f"{path} is not valid UTF-8 text ({e}).") from None
        except json.JSONDecodeError as e:
            raise ConfigError(f"{path} is not valid JSON:\n"
                              f"line {e.lineno}, column {e.colno}: {e.msg}") from None
        except ValueError as e:
            raise ConfigError(f"{path} is not valid JSON: {e}") from None
        if not isinstance(data, dict):
            raise ConfigError(f"{path} must contain a JSON object at the top level.")
        return data, raw

    def _set_baseline(self, raw: bytes) -> None:
        self._base_text = dumps(self.data)
        self._base_data = copy.deepcopy(self.data)
        self._digest = _digest(raw)
        self._newline = "\r\n" if b"\r\n" in raw else "\n"

    def revert(self) -> None:
        """Discard edits and re-read the file. On error the current state is kept."""
        data, raw = self._read(self.path)
        self.data = data
        self._history.clear()  # the file may hold someone else's changes now
        self._set_baseline(raw)

    # -- undo
    @property
    def can_undo(self) -> bool:
        return self.dirty or bool(self._history)

    def undo(self) -> bool:
        """One step back: drop unsaved edits, else return to what was saved before.
        The caller saves the result with record=False. False if there is nothing."""
        if self.dirty:
            self.data = copy.deepcopy(self._base_data)
        elif self._history:
            self.data = self._history.pop()
        else:
            return False
        return True

    # -- state
    @property
    def dirty(self) -> bool:
        return dumps(self.data) != self._base_text

    def disk_changed(self) -> bool:
        """True if the file differs from what was loaded (or is gone)."""
        try:
            with open(self.path, "rb") as f:
                return _digest(f.read()) != self._digest
        except OSError:
            return True

    def validate(self) -> list[str]:
        return macros.validate_config(self.data)

    # -- connection settings
    @property
    def host(self) -> str:
        h = self.data.get("host")
        return h if isinstance(h, str) and h and h != "0.0.0.0" else "127.0.0.1"

    @property
    def port(self) -> int:
        p = self.data.get("port")
        return p if isinstance(p, int) and not isinstance(p, bool) and 0 < p < 65536 else 47800

    def client(self, timeout: float = 1.5) -> "DaemonClient":
        return DaemonClient(self.host, self.port, timeout)

    # -- keys
    def _keys(self, create: bool = False) -> dict:
        keys = self.data.get("keys")
        if keys is None:
            if not create:
                return {}
            keys = self.data["keys"] = {}
        if not isinstance(keys, dict):
            raise ConfigError("'keys' in the config is not an object; fix it in the file first.")
        return keys

    def get_key(self, name: str) -> dict:
        e = self._keys().get(name)
        return copy.deepcopy(e) if isinstance(e, dict) else {}

    def key_color(self, name: str):
        c = self.get_key(name).get("color")
        return c if isinstance(c, list) and len(c) == 3 else None

    def key_dirty(self, name: str) -> bool:
        base = (self._base_data.get("keys") or {}).get(name) if isinstance(
            self._base_data.get("keys"), dict) else None
        cur = self._keys().get(name)
        return dumps(cur) != dumps(base)

    def update_key(self, name: str, **changes) -> bool:
        """Set label/color/trigger/action of a key; None (or '' / {'type':'none'}) removes it.

        Fields whose effective value doesn't change are not touched, so merely selecting a
        key never makes the document dirty. Returns True if anything changed.
        """
        if name not in KEY_NAMES:
            raise KeyError(name)
        unknown = set(changes) - set(_ENTRY_ORDER)
        if unknown:
            raise KeyError(f"unknown key field {sorted(unknown)}")
        keys = self._keys(create=False)
        entry = keys.get(name)
        existed = isinstance(entry, dict)
        new = dict(entry) if existed else {}
        changed = False
        for f, v in changes.items():
            cur = new.get(f)
            if f in ("label", "trigger"):
                v = v if isinstance(v, str) and v.strip() else None
                if v is not None:
                    v = v.strip() if f == "trigger" else v
                if (cur or None) == v:
                    continue
            elif f == "color":
                v = list(v) if v is not None else None
                if cur == v:
                    continue
            elif f == "action":
                default_preset = self.default_preset_name()
                n = normalize_action(v, default_preset)
                if normalize_action(cur, default_preset) == n:
                    continue
                v = None if n["type"] == "none" else merge_action(cur, n)
            elif f == "apps":
                v = copy.deepcopy(v) if v else None
                if dumps(cur) == dumps(v):
                    continue
            if v is None:
                new.pop(f, None)
            else:
                new[f] = v
            changed = True
        if not changed:
            return False
        # known fields in canonical order after any unknown ones, existing order otherwise
        ordered = {k: new[k] for k in (entry or {}) if k in new}
        for k in _ENTRY_ORDER:
            if k in new and k not in ordered:
                ordered[k] = new[k]
        for k in new:
            ordered.setdefault(k, new[k])
        if not ordered and not self._existed_in_base(name):
            keys.pop(name, None)
            return True
        keys = self._keys(create=True)
        if existed:
            keys[name] = ordered
        else:
            self._insert_key(keys, name, ordered)
        return True

    def _existed_in_base(self, name: str) -> bool:
        k = self._base_data.get("keys")
        return isinstance(k, dict) and name in k

    def is_key_clear(self, name: str) -> bool:
        """True if `name` has no macro/label/trigger/apps and its lighting is off or unset."""
        e = self.get_key(name)
        color = e.get("color")
        return not (e.get("label") or e.get("trigger") or e.get("apps")
                    or normalize_action(e.get("action"), self.default_preset_name())["type"] != "none"
                    or (color is not None and color != [0, 0, 0]))

    def clear_key(self, name: str) -> bool:
        """Remove `name`'s macro, label, trigger and apps, and set its key lighting to RGB off."""
        if name not in KEY_NAMES:
            raise KeyError(name)
        return self.update_key(name, label="", color=[0, 0, 0], trigger="",
                               action={"type": "none"}, apps=None)

    def _insert_key(self, keys: dict, name: str, entry: dict) -> None:
        n = key_number(name)
        items = list(keys.items())
        pos = len(items)
        for i, (k, _) in enumerate(items):
            if re.fullmatch(r"G\d+", k) and key_number(k) > n:
                pos = i
                break
        items.insert(pos, (name, entry))
        keys.clear()
        keys.update(items)

    def swap_keys(self, a: str, b: str) -> bool:
        """Exchange everything configured for two keys. The key that flashes after a
        tidy (arrange.led_key) moves along."""
        for name in (a, b):
            if name not in KEY_NAMES:
                raise KeyError(name)
        keys = self._keys()
        first, second = keys.get(a), keys.get(b)
        if a == b or dumps(first) == dumps(second):
            return False
        keys = self._keys(create=True)
        for name, entry in ((a, second), (b, first)):
            if entry is None:
                keys.pop(name, None)
            elif name in keys:
                keys[name] = entry
            else:
                self._insert_key(keys, name, entry)
        arrange = self.data.get("arrange")
        if isinstance(arrange, dict) and arrange.get("led_key") in (a, b):
            arrange["led_key"] = b if arrange["led_key"] == a else a
        return True

    # -- per-app actions
    def get_apps(self, name: str) -> dict:
        a = self.get_key(name).get("apps")
        return a if isinstance(a, dict) else {}

    def find_app(self, name: str, app: str) -> str | None:
        """The stored spelling of `app` for this key (case-insensitive), if present."""
        for k in self.get_apps(name):
            if k.lower() == (app or "").strip().lower():
                return k
        return None

    def get_action(self, name: str, app: str | None = None) -> dict:
        """Normalized action of the default (app=None) or of one app."""
        e = self.get_key(name)
        default_preset = self.default_preset_name()
        if app is None:
            return normalize_action(e.get("action"), default_preset)
        return normalize_action(self.get_apps(name).get(app), default_preset)

    def set_action(self, name: str, app: str | None, action: dict) -> bool:
        if app is None:
            return self.update_key(name, action=action)
        apps = self.get_apps(name)
        if app not in apps:
            raise KeyError(app)
        default_preset = self.default_preset_name()
        n = normalize_action(action, default_preset)
        if normalize_action(apps[app], default_preset) == n:
            return False
        apps[app] = merge_action(apps[app], n)  # {"type": "none"} is kept: "nothing in this app"
        return self.update_key(name, apps=apps)

    def add_app(self, name: str, app: str) -> str:
        """Add an app entry (action: nothing yet). Returns the stored name. ValueError if bad."""
        app = (app or "").strip()
        if not app:
            raise ValueError("enter a program file name, for example Code - Insiders.exe")
        if any(c in app for c in r'\/:*?"<>|'):
            raise ValueError("use just the program's file name, without a folder")
        if self.find_app(name, app):
            raise ValueError(f"{self.find_app(name, app)} is already in the list")
        apps = self.get_apps(name)
        apps[app] = {"type": "none"}
        self.update_key(name, apps=apps)
        return app

    def remove_app(self, name: str, app: str) -> bool:
        apps = self.get_apps(name)
        if app not in apps:
            return False
        del apps[app]
        return self.update_key(name, apps=apps or None)

    def has_any_action(self, name: str) -> bool:
        e = self.get_key(name)
        return macros.has_action(e) if isinstance(e, dict) else False

    def apply_color_to_row(self, name: str) -> list[str]:
        """Copy `name`'s resting color (or 'no color') onto the other keys of its row."""
        color = self.key_color(name)
        changed = []
        for other in row_keys(name):
            if other != name and self.update_key(other, color=color):
                changed.append(other)
        return changed

    def key_summary(self, name: str) -> dict:
        e = self.get_key(name)
        return {"label": e.get("label") or "", "color": self.key_color(name),
                "trigger": e.get("trigger") or "",
                "action": normalize_action(e.get("action"), self.default_preset_name()),
                "apps": list(self.get_apps(name))}

    # -- triggers
    def trigger_users(self) -> dict[tuple[int, int], list[str]]:
        """Parsed trigger -> who uses it (key names, plus 'arrange.hotkey')."""
        users: dict[tuple[int, int], list[str]] = {}
        arrange = self.data.get("arrange")
        legacy = arrange.get("hotkey") if isinstance(arrange, dict) else None
        if isinstance(legacy, str) and legacy and (p := combo_key(legacy)):
            users.setdefault(p, []).append("arrange.hotkey")
        keys = self.data.get("keys")
        if isinstance(keys, dict):
            for n, e in keys.items():
                if isinstance(e, dict) and isinstance(e.get("trigger"), str) \
                        and (p := combo_key(e["trigger"])):
                    users.setdefault(p, []).append(n)
        return users

    def duplicate_triggers(self) -> dict[str, list[str]]:
        """key name -> the other users of the same trigger (only keys that clash)."""
        out: dict[str, list[str]] = {}
        for names in self.trigger_users().values():
            if len(names) > 1:
                for n in names:
                    out[n] = [o for o in names if o != n]
        return out

    # -- global settings
    def get_setting(self, name: str):
        v = self.data.get(name)
        return v if v is not None else SETTING_DEFAULTS[name]

    def set_setting(self, name: str, value) -> bool:
        if name in self.data and self.data[name] == value and type(self.data[name]) is type(value):
            return False
        if name not in self.data and SETTING_DEFAULTS.get(name) == value:
            return False
        self.data[name] = value
        return True

    def get_state_color(self, state: str) -> list[int]:
        colors = self.data.get("colors")
        c = colors.get(state) if isinstance(colors, dict) else None
        return list(c) if isinstance(c, list) and len(c) == 3 else list(DEFAULT_STATE_COLORS[state])

    def set_state_color(self, state: str, color: list[int]) -> bool:
        colors = self.data.get("colors")
        if colors is None:
            colors = self.data["colors"] = {}
        if not isinstance(colors, dict):
            raise ConfigError("'colors' in the config is not an object; fix it in the file first.")
        if colors.get(state) == list(color):
            return False
        colors[state] = list(color)
        return True

    # -- arrange.slots and presets: monitor -> layout id -> zone index (string) -> program,
    #    or {"program", "priority": "low"} for a tile other windows may cover
    def _arrange(self, create: bool = False) -> dict:
        arrange = self.data.get("arrange")
        if arrange is None:
            if not create:
                return {}
            arrange = self.data["arrange"] = {}
        if not isinstance(arrange, dict):
            raise ConfigError("'arrange' in the config is not an object; fix it in the file first.")
        return arrange

    def _presets(self, create: bool = False) -> dict:
        arrange = self._arrange(create=create)
        if not create and not arrange:
            return {}
        presets = arrange.get("presets")
        if presets is None:
            if not create:
                return {}
            presets = arrange["presets"] = {}
        if not isinstance(presets, dict):
            raise ConfigError("'arrange.presets' is not an object; fix it in the file first.")
        return presets

    def default_preset_name(self) -> str:
        return macros.default_preset_name(self._arrange())

    def is_default_preset(self, preset: str | None) -> bool:
        return not preset or (preset == self.default_preset_name() and preset not in self._presets())

    def _preset_container(self, preset: str | None = None, create: bool = False) -> dict:
        if not preset:
            return self._arrange(create=create)
        presets = self._presets(create=create)
        if preset in presets:
            entry = presets[preset]
            if not isinstance(entry, dict):
                raise ConfigError(f"'arrange.presets.{preset}' is not an object.")
            return entry
        if preset == self.default_preset_name():
            return self._arrange(create=create)
        if not create:
            return {}
        raise ConfigError(f"Unknown layout preset {preset!r}.")

    def list_presets(self) -> list[str]:
        return [self.default_preset_name()] + [str(k) for k in self._presets()]

    def preset_exists(self, preset: str | None) -> bool:
        return not preset or preset == self.default_preset_name() or preset in self._presets()

    def _validate_preset_name(self, name: str, ignore: str | None = None) -> str:
        t = (name or "").strip()
        if not t:
            raise ValueError("enter a preset name")
        default_name = self.default_preset_name()
        if ignore != default_name and t.lower() == default_name.lower():
            raise ValueError(f"{default_name!r} is already used by the main layout")
        for existing in self._presets():
            if existing != ignore and existing.lower() == t.lower():
                raise ValueError(f"preset {existing!r} already exists")
        return t

    def create_preset(self, name: str, copy_from: str | None = None) -> str:
        t = self._validate_preset_name(name)
        entry: dict[str, Any] = {}
        if copy_from:
            src = self._preset_container(copy_from)
            for k in ("slots", "layouts"):
                if isinstance(src.get(k), dict) and src[k]:
                    entry[k] = copy.deepcopy(src[k])
        self._presets(create=True)[t] = entry
        return t

    def _iter_arrange_actions(self):
        """Yield (owner_label, action_dict) for every key/app action with type == 'arrange'."""
        keys = self._keys()
        for key_name, k in keys.items():
            if not isinstance(k, dict):
                continue
            a = k.get("action")
            if isinstance(a, dict) and a.get("type") == "arrange":
                yield key_name, a
            apps = k.get("apps")
            if isinstance(apps, dict):
                for app_name, aa in apps.items():
                    if isinstance(aa, dict) and aa.get("type") == "arrange":
                        yield f"{key_name} ({app_name})", aa

    def preset_users(self, preset: str) -> list[str]:
        if self.is_default_preset(preset):
            return [who for who, a in self._iter_arrange_actions()
                    if not a.get("preset") or a.get("preset") == preset]
        return [who for who, a in self._iter_arrange_actions() if a.get("preset") == preset]

    def rename_preset(self, old: str, new: str) -> str:
        if self.is_default_preset(old):
            default_name = self.default_preset_name()
            t = self._validate_preset_name(new, ignore=default_name)
            if t == default_name:
                return t
            arrange = self._arrange(create=(t != DEFAULT_PRESET))
            if t == DEFAULT_PRESET:
                arrange.pop("default_name", None)
            else:
                arrange["default_name"] = t
            for _who, a in self._iter_arrange_actions():
                if a.get("preset") == old:
                    a.pop("preset", None)
            return t
        presets = self._presets()
        if old not in presets:
            raise KeyError(old)
        t = self._validate_preset_name(new, ignore=old)
        if t == old:
            return t
        items = [(t if k == old else k, v) for k, v in presets.items()]
        presets.clear()
        presets.update(items)
        for _who, a in self._iter_arrange_actions():
            if a.get("preset") == old:
                a["preset"] = t
        return t

    def delete_preset(self, name: str, reset_keys: bool = True) -> bool:
        presets = self._presets()
        if self.is_default_preset(name):
            if not presets:
                return False
            new_default, entry = next(iter(presets.items()))
            del presets[new_default]
            arrange = self._arrange(create=True)
            if not presets:
                arrange.pop("presets", None)
            for k in ("slots", "layouts"):
                arrange.pop(k, None)
            if isinstance(entry, dict):
                for k, v in entry.items():
                    arrange[k] = v
            if new_default == DEFAULT_PRESET:
                arrange.pop("default_name", None)
            else:
                arrange["default_name"] = new_default
            if reset_keys:
                for _who, a in self._iter_arrange_actions():
                    if a.get("preset") in (name, new_default):
                        a.pop("preset", None)
            return True
        if name not in presets:
            return False
        del presets[name]
        if not presets:
            del self._arrange()["presets"]
        if reset_keys:
            for _who, a in self._iter_arrange_actions():
                if a.get("preset") == name:
                    a.pop("preset", None)
        return True

    def _slots(self, preset: str | None = None, create: bool = False) -> dict:
        box = self._preset_container(preset, create=create)
        if not create and not box:
            return {}
        slots = box.get("slots")
        if slots is None:
            if not create:
                return {}
            slots = box["slots"] = {}
        if not isinstance(slots, dict):
            where = "arrange.slots" if self.is_default_preset(preset) else f"arrange.presets.{preset}.slots"
            raise ConfigError(f"{where!r} is not an object; fix it in the file first.")
        return slots

    def _slot_zones(self, monitor: str, layout_id: str, preset: str | None = None) -> dict:
        layouts = self._slots(preset).get(monitor)
        zones = layouts.get(layout_id) if isinstance(layouts, dict) else None
        return zones if isinstance(zones, dict) else {}

    def get_slots(self, monitor: str, layout_id: str, preset: str | None = None) -> dict[int, str]:
        """zone index (0-based) -> program for one monitor and layout."""
        out: dict[int, str] = {}
        for k, v in self._slot_zones(monitor, layout_id, preset).items():
            program, _prio = macros.slot_entry(v)
            if isinstance(k, str) and k.isdigit() and program.strip():
                out[int(k)] = program
        return out

    def get_low_slots(self, monitor: str, layout_id: str, preset: str | None = None) -> set[int]:
        """Zones (0-based) whose program has low priority."""
        return {z for z in self.get_slots(monitor, layout_id, preset)
                if self.get_slot_priority(monitor, layout_id, z, preset) == "low"}

    def get_slot_priority(self, monitor: str, layout_id: str, zone: int,
                          preset: str | None = None) -> str:
        """'normal' or 'low' ('normal' for an empty tile)."""
        return macros.slot_entry(self._slot_zones(monitor, layout_id, preset).get(str(zone)))[1]

    def set_slot_priority(self, monitor: str, layout_id: str, zone: int, priority: str,
                          preset: str | None = None) -> bool:
        """Low: the program still goes to this tile, but a window that finds no free tile
        may go on top of it. Only for a tile that has a program."""
        if priority not in macros.SLOT_PRIORITIES:
            raise ValueError(f"unknown priority {priority!r}")
        program = self.get_slot(monitor, layout_id, zone, preset)
        if program is None or self.get_slot_priority(monitor, layout_id, zone, preset) == priority:
            return False
        zones = self._slot_zones(monitor, layout_id, preset)
        zones[str(zone)] = program if priority == "normal" else {"program": program, "priority": priority}
        return True

    def get_slot(self, monitor: str, layout_id: str, zone: int,
                 preset: str | None = None) -> str | None:
        return self.get_slots(monitor, layout_id, preset).get(zone)

    def set_slot(self, monitor: str, layout_id: str, zone: int, program,
                 preset: str | None = None) -> bool:
        """Assign a program to a tile (None / '' / 'Any program' clears it). Other layouts and
        monitors are never touched; containers that become empty are removed."""
        program = normalize_program(program)
        if self.get_slot(monitor, layout_id, zone, preset) == program:
            return False
        key = str(zone)
        priority = self.get_slot_priority(monitor, layout_id, zone, preset)
        if program is None:
            slots = self._slots(preset)
            layouts = slots.get(monitor)
            zones = layouts.get(layout_id) if isinstance(layouts, dict) else None
            if not isinstance(zones, dict) or key not in zones:
                return False
            del zones[key]
            if not zones:
                del layouts[layout_id]
            if not layouts:
                del slots[monitor]
            if not slots:
                del self._preset_container(preset)["slots"]
            return True
        slots = self._slots(preset, create=True)
        layouts = slots.setdefault(monitor, {})
        if not isinstance(layouts, dict):
            raise ConfigError(f"'slots.{monitor}' is not an object.")
        zones = layouts.setdefault(layout_id, {})
        if not isinstance(zones, dict):
            raise ConfigError(f"'slots.{monitor}' has a malformed layout entry.")
        zones[key] = program if priority == "normal" else {"program": program, "priority": priority}
        return True

    def _put_slot(self, tile: tuple, entry: tuple, preset: str | None) -> bool:
        """Give a tile (monitor, layout id, zone) a (program or None, priority) entry."""
        program, priority = entry
        changed = self.set_slot(*tile, program, preset)
        if program is not None:
            changed |= self.set_slot_priority(*tile, priority, preset)
        return changed

    def move_slot(self, src: tuple, dst: tuple, preset: str | None = None,
                  copy: bool = False) -> bool:
        """Drag and drop between tiles, each (monitor, layout id, zone): `dst` gets `src`'s
        program and priority, and `src` gets what `dst` had (a swap; an empty `dst` makes
        it a move). With `copy`, `src` keeps its own. Nothing happens for an empty `src`."""
        def entry(tile):
            return (self.get_slot(*tile, preset), self.get_slot_priority(*tile, preset))
        if tuple(src) == tuple(dst):
            return False
        moved, replaced = entry(src), entry(dst)
        if moved[0] is None:
            return False
        changed = self._put_slot(dst, moved, preset)
        if not copy:
            changed |= self._put_slot(src, replaced, preset)
        return changed

    def clear_layout_slots(self, monitor: str, layout_id: str,
                           preset: str | None = None) -> int:
        """Clear every tile of one monitor's layout. Returns how many were cleared."""
        n = 0
        for zone in list(self.get_slots(monitor, layout_id, preset)):
            n += self.set_slot(monitor, layout_id, zone, None, preset)
        return n

    def get_preset_layouts(self, preset: str | None = None) -> dict[str, str]:
        layouts = self._preset_container(preset).get("layouts")
        if not isinstance(layouts, dict):
            return {}
        return {k: v for k, v in layouts.items() if isinstance(k, str) and isinstance(v, str) and v}

    def get_preset_layout(self, monitor: str, preset: str | None = None) -> str | None:
        return self.get_preset_layouts(preset).get(monitor)

    def set_preset_layout(self, monitor: str, layout_id: str | None,
                          preset: str | None = None) -> bool:
        lid = layout_id.strip() if isinstance(layout_id, str) and layout_id.strip() else None
        if self.get_preset_layout(monitor, preset) == lid:
            return False
        box = self._preset_container(preset, create=lid is not None)
        if lid is None:
            layouts = box.get("layouts")
            if not isinstance(layouts, dict) or monitor not in layouts:
                return False
            del layouts[monitor]
            if not layouts:
                del box["layouts"]
            return True
        layouts = box.get("layouts")
        if layouts is None:
            layouts = box["layouts"] = {}
        if not isinstance(layouts, dict):
            raise ConfigError("'layouts' in the config is not an object.")
        layouts[monitor] = lid
        return True

    def configured_programs(self) -> list[str]:
        """Program names mentioned anywhere in the config (slots, presets, arrange rules)."""
        found: list[str] = []
        slot_maps = [self._slots()]
        for p in self._presets().values():
            if isinstance(p, dict) and isinstance(p.get("slots"), dict):
                slot_maps.append(p["slots"])
        for slots in slot_maps:
            for layouts in slots.values():
                if isinstance(layouts, dict):
                    for zones in layouts.values():
                        if isinstance(zones, dict):
                            found += [p for p in (macros.slot_entry(v)[0] for v in zones.values()) if p]
        arrange = self.data.get("arrange")
        for r in (arrange.get("rules") if isinstance(arrange, dict) else None) or []:
            if isinstance(r, dict) and isinstance(r.get("process"), str):
                found.append(r["process"])
        return found

    # -- saving
    def render(self) -> bytes:
        text = dumps(self.data)
        if json.loads(text) != self.data:  # never write something we can't read back
            raise ConfigError("internal error: formatted config doesn't match the data")
        if self._newline != "\n":
            text = text.replace("\n", self._newline)
        return text.encode("utf-8")

    def save(self, overwrite: bool = False, record: bool = True) -> str:
        """Validate, then write atomically (previous file kept as <name>.bak).

        With `record`, undo() can later return to what the file held before.
        Raises ValidationFailed (nothing written) or ConflictError (file changed on disk,
        nothing written, unless overwrite=True). Returns the path written.
        """
        problems = self.validate()
        if problems:
            raise ValidationFailed(problems)
        if not overwrite and self.disk_changed():
            raise ConflictError("The config file changed on disk since it was loaded.")
        payload = self.render()
        directory = os.path.dirname(self.path)
        fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            if os.path.exists(self.path):
                shutil.copy2(self.path, self.path + ".bak")
            for attempt in range(6):  # the daemon may be reading it right now
                try:
                    os.replace(tmp, self.path)
                    break
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.1)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        if record and dumps(self._base_data) != dumps(self.data):
            self._history = self._history[1 - UNDO_STEPS:] + [self._base_data]
        self._set_baseline(payload)
        return self.path


# ---- daemon client ------------------------------------------------------------


@dataclass
class Reply:
    ok: bool
    status: int = 0
    data: Any = None
    error: str = ""

    @property
    def warnings(self) -> list[str]:
        w = self.data.get("warnings") if isinstance(self.data, dict) else None
        return [str(x) for x in w] if isinstance(w, list) else []


class DaemonClient:
    """Tiny HTTP client for the daemon. Never raises: failures come back as Reply(ok=False)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 47800, timeout: float = 1.5):
        self.base = f"http://{host}:{port}"
        self.timeout = timeout
        # no proxies: this is always a loopback call
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _call(self, method: str, path: str, payload=None, timeout: float | None = None) -> Reply:
        body = None
        headers = {"Accept": "application/json"}
        if payload is not None or method == "POST":
            body = json.dumps(payload if payload is not None else {}).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as r:
                return Reply(True, r.status, self._parse(r.read(1 << 20)))
        except urllib.error.HTTPError as e:
            data = self._parse(e.read(1 << 20))
            e.close()
            msg = data.get("error") if isinstance(data, dict) else None
            return Reply(False, e.code, data, str(msg or e.reason or f"HTTP {e.code}"))
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            reason = getattr(e, "reason", e)
            return Reply(False, 0, None, f"daemon not reachable ({reason})")
        except Exception as e:  # noqa: BLE001 - malformed reply etc.
            return Reply(False, 0, None, f"{type(e).__name__}: {e}")

    @staticmethod
    def _parse(raw: bytes):
        try:
            return json.loads(raw.decode("utf-8")) if raw else None
        except (ValueError, UnicodeDecodeError):
            return None

    def health(self) -> Reply:
        return self._call("GET", "/health")

    def state(self) -> Reply:
        return self._call("GET", "/state")

    def led(self, key: str, state: str, color=None) -> Reply:
        p: dict[str, Any] = {"key": key, "state": state}
        if color is not None:
            p["color"] = list(color)
        return self._call("POST", "/led", p)

    def preview(self, key: str, color) -> Reply:
        """Show a color on the keyboard without saving it; None ends the preview."""
        return self._call("POST", "/led",
                          {"key": key, "preview": list(color) if color else None})

    def clear(self) -> Reply:
        return self._call("POST", "/clear", {})

    def reload(self) -> Reply:
        return self._call("POST", "/reload", {})

    def arrange(self, dry_run: bool = False, preset: str | None = None,
                default_preset: str = DEFAULT_PRESET) -> Reply:
        """Tidy windows (or just plan it). Can take a few seconds."""
        payload: dict[str, Any] = {}
        if dry_run:
            payload["dry_run"] = True
        if preset and preset != default_preset:
            payload["preset"] = preset
        return self._call("POST", "/arrange", payload, timeout=30)

    def macro(self, key: str, app: str | None = None) -> Reply:
        p = {"key": key}
        if app:
            p["app"] = app
        return self._call("POST", "/macro", p)


def describe_health(r: Reply) -> tuple[str, str]:
    """(level, text): level is 'ok', 'warn' or 'down'."""
    if not r.ok:
        return "down", "Daemon not running (editing and saving still work)"
    d = r.data if isinstance(r.data, dict) else {}
    mk = d.get("macro_keys")
    presses = ("G-key presses: on" if mk is True else "G-key presses: off" if mk is False
               else "G-key presses: unknown")
    admin = " (admin)" if d.get("elevated") else ""
    if d.get("connected"):
        dev = d.get("device") or "keyboard"
        return ("ok" if mk is not False else "warn"), \
            f"Daemon running{admin}, connected to {dev}. {presses}"
    return "warn", f"Daemon running{admin}, but not connected to the keyboard (iCUE closed?). {presses}"


def describe_reload(r: Reply) -> tuple[bool, str]:
    """(clean, text) for the result of POST /reload."""
    if not r.ok and r.status == 0:
        return True, "Saved. Daemon is not running; it reads the file when it starts."
    if not r.ok:
        return False, f"Saved, but the daemon rejected the config: {r.error}"
    if r.warnings:
        return False, "Saved and reloaded, with warnings:\n- " + "\n- ".join(r.warnings)
    return True, "Saved and reloaded by the daemon."


# ---- appearance: palettes and per-user settings ---------------------------------------

PALETTES: dict[str, dict[str, str]] = {
    "dark": {
        "bg": "#1f2023", "field": "#2b2d31", "field_disabled": "#232427",
        "fg": "#e8e9ec", "muted": "#a9adb5", "disabled": "#8c9099", "border": "#7a7e86",
        "button": "#33363b", "button_hover": "#41454c", "button_pressed": "#2a2c30",
        "button_disabled": "#1f2023",
        "accent": "#5aa9ff", "accent_fg": "#0b1220", "select_bg": "#2f5d9e",
        "select_fg": "#ffffff",
        "tab": "#2a2c30", "tab_fg": "#c9ccd2", "tab_hover": "#34373d",
        "tab_sel": "#1f2023", "tab_sel_fg": "#ffffff",
        "trough": "#2a2c30", "thumb": "#555961", "thumb_hover": "#6a6e76",
        "err": "#ff8a8a", "err_bg": "#4a2226", "warn": "#ffbf5e", "ok": "#66d98a",
        "unset_bg": "#3b3e44", "unset_fg": "#d6d8dc", "ring": "#6a6e76", "focus": "#ffffff",
        "tooltip_bg": "#3a3d44", "tooltip_fg": "#f2f2f2",
        "dot_ok": "#3ddc84", "dot_warn": "#ffb020", "dot_down": "#ff5c5c",
    },
    "light": {
        "bg": "#f3f3f3", "field": "#ffffff", "field_disabled": "#f3f3f3",
        "fg": "#1b1b1b", "muted": "#505050", "disabled": "#6e6e6e", "border": "#808080",
        "button": "#e3e3e3", "button_hover": "#d4d4d4", "button_pressed": "#c4c4c4",
        "button_disabled": "#f3f3f3",
        "accent": "#0b57d0", "accent_fg": "#ffffff", "select_bg": "#0b57d0",
        "select_fg": "#ffffff",
        "tab": "#e6e6e6", "tab_fg": "#2b2b2b", "tab_hover": "#dadada",
        "tab_sel": "#f3f3f3", "tab_sel_fg": "#000000",
        "trough": "#dcdcdc", "thumb": "#b0b0b0", "thumb_hover": "#9a9a9a",
        "err": "#b00020", "err_bg": "#fde7ea", "warn": "#8a4b00", "ok": "#17692f",
        "unset_bg": "#dcdcdc", "unset_fg": "#3a3a3a", "ring": "#8a8a8a", "focus": "#000000",
        "tooltip_bg": "#fffbe6", "tooltip_fg": "#1b1b1b",
        "dot_ok": "#1b9e3f", "dot_warn": "#b36b00", "dot_down": "#c62828",
    },
}

# (text color, background color) pairs that must reach 4.5:1
TEXT_PAIRS = (
    ("fg", "bg"), ("fg", "field"), ("fg", "button"), ("fg", "button_hover"),
    ("fg", "button_pressed"), ("fg", "err_bg"), ("muted", "bg"), ("muted", "field"),
    ("disabled", "bg"), ("disabled", "field_disabled"), ("disabled", "button_disabled"),
    ("err", "bg"), ("err", "field"), ("warn", "bg"), ("ok", "bg"),
    ("select_fg", "select_bg"), ("accent_fg", "accent"),
    ("tab_fg", "tab"), ("tab_fg", "tab_hover"), ("tab_sel_fg", "tab_sel"),
    ("tooltip_fg", "tooltip_bg"), ("unset_fg", "unset_bg"),
)
# non-text parts that must reach 3:1 against the window background
UI_PAIRS = (("accent", "bg"), ("ring", "bg"), ("border", "bg"), ("focus", "bg"),
            ("dot_ok", "bg"), ("dot_warn", "bg"), ("dot_down", "bg"))


def hex_to_rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def palette_problems(p: dict[str, str]) -> list[str]:
    """Contrast failures in one palette (empty = fine)."""
    out = []
    for lo, pairs in ((4.5, TEXT_PAIRS), (3.0, UI_PAIRS)):
        for a, b in pairs:
            r = contrast_ratio(hex_to_rgb(p[a]), hex_to_rgb(p[b]))
            if r < lo:
                out.append(f"{a} on {b}: {r:.2f}:1 (needs {lo}:1)")
    return out


def default_settings_path() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "gkeys-gui", "settings.json")


def load_settings(path: str | None) -> dict:
    """Per-user GUI settings. Missing, unreadable or corrupt files give {} (never raise)."""
    if not path:
        return {}
    try:
        with open(path, "rb") as f:
            data = json.loads(f.read().decode("utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - anything wrong means "use defaults"
        return {}


def dark_mode(settings: dict) -> bool:
    """Dark unless the setting is explicitly false."""
    v = settings.get("dark_mode")
    return v if isinstance(v, bool) else True


def save_settings(path: str | None, settings: dict) -> bool:
    """Write settings atomically; returns False (never raises) if that isn't possible."""
    if not path:
        return False
    tmp = None
    try:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=directory)
        with os.fdopen(fd, "wb") as f:
            f.write(dumps(settings).encode("utf-8"))
        os.replace(tmp, path)
        return True
    except Exception:  # noqa: BLE001
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False


# ---- window layout editor: slots, snapshot, geometry ----------------------------------

ANY_PROGRAM = "Any program"


def normalize_program(text) -> str | None:
    """A program file name from whatever was typed or browsed ('C:\\x\\Code.exe' -> 'Code.exe').
    None for empty text and for the 'Any program' placeholder."""
    if not isinstance(text, str):
        return None
    t = text.strip().strip('"').strip()
    t = re.split(r"[\\/]", t)[-1].strip()
    if not t or t.lower() == ANY_PROGRAM.lower():
        return None
    return t


def merge_programs(running, configured, current=None) -> list[str]:
    """Programs to offer: running ones first, then those already in the config, then `current`.
    Case-insensitive de-duplication; the first spelling wins."""
    out: list[str] = []
    seen: set[str] = set()
    for group in (running or [], sorted(configured or [], key=str.lower), [current]):
        for p in group:
            if isinstance(p, str) and p.strip() and p.lower() not in seen:
                seen.add(p.lower())
                out.append(p)
    return out


def program_usage(assign: dict[int, str]) -> dict[str, list[int]]:
    """Programs that own several tiles -> their tile numbers (1-based, ascending)."""
    by: dict[str, list[int]] = {}
    names: dict[str, str] = {}
    for zone in sorted(assign):
        low = assign[zone].lower()
        names.setdefault(low, assign[zone])
        by.setdefault(low, []).append(zone + 1)
    return {names[k]: v for k, v in by.items() if len(v) > 1}


@dataclass
class Snapshot:
    monitors: list[dict]
    programs: list[str]


def parse_snapshot(raw) -> Snapshot:
    """Validate the shape of arranger.layout_snapshot() output. ValueError if unusable."""
    if not isinstance(raw, dict) or not isinstance(raw.get("monitors"), list):
        raise ValueError("the layout information has an unexpected shape")
    mons = []
    for m in raw["monitors"]:
        if not isinstance(m, dict) or not isinstance(m.get("name"), str):
            raise ValueError("a monitor entry is malformed")

        def rect(v, what):
            if (not isinstance(v, (list, tuple)) or len(v) != 4
                    or not all(isinstance(x, (int, float)) for x in v)):
                raise ValueError(f"{m['name']}: bad {what}")
            return [float(x) for x in v]

        zones = [rect(z, "zone") for z in (m.get("zones") or [])]
        lid = m.get("layout_id")
        options = []
        for opt in (m.get("layout_options") or []):
            if isinstance(opt, dict) and isinstance(opt.get("id"), str) and opt["id"]:
                options.append({
                    "id": opt["id"],
                    "name": str(opt.get("name") or opt["id"]),
                    "zones": [rect(z, "layout option zone") for z in (opt.get("zones") or [])],
                })
        mons.append({
            "name": m["name"], "title": str(m.get("title") or m["name"]),
            "rect": rect(m.get("rect"), "rect"), "work": rect(m.get("work") or m.get("rect"), "work"),
            "layout": str(m.get("layout") or ""), "layout_id": str(lid) if lid else "",
            "zones": zones, "managed": bool(m.get("managed", True)),
            "ignored": bool(m.get("ignored", False)),
            "layout_options": options,
        })
    progs = [p for p in (raw.get("programs") or []) if isinstance(p, str) and p.strip()]
    return Snapshot(mons, progs)


def resolve_monitor_layout(mon: dict, override_id: str | None) -> tuple[str, str, list[list[float]]]:
    """Effective (layout_name, layout_id, zones) for a monitor given an optional preset override."""
    if override_id:
        for opt in mon.get("layout_options") or ():
            if opt["id"] == override_id:
                return opt["name"], opt["id"], opt["zones"]
    return mon["layout"], mon["layout_id"], mon["zones"]


def monitor_editable(mon: dict) -> bool:
    return bool(mon["managed"] and not mon["ignored"] and mon["layout_id"] and mon["zones"])


def fetch_snapshot(provider, arrange_cfg) -> "Reply":
    """Run `provider(arrange_cfg)` (arranger.layout_snapshot) and wrap the outcome."""
    try:
        return Reply(True, 200, parse_snapshot(provider(arrange_cfg if isinstance(
            arrange_cfg, dict) else {})))
    except (OSError, ValueError, KeyError, ImportError, TypeError) as e:
        return Reply(False, 0, None, f"{type(e).__name__}: {e}")
    except Exception as e:  # noqa: BLE001 - never let a worker thread die silently
        return Reply(False, 0, None, f"{type(e).__name__}: {e}")


def default_snapshot_provider(arrange_cfg: dict) -> dict:
    import arranger  # lazy: only when the tab is used, and never in tests
    return arranger.layout_snapshot(arrange_cfg)


def _world_bounds(rects) -> tuple[float, float, float, float, float, float, float, float] | None:
    """(left, top, right, bottom, width, height, center_x, center_y) of rects, or None."""
    if not rects:
        return None
    l = min(r[0] for r in rects)
    t = min(r[1] for r in rects)
    rr = max(r[2] for r in rects)
    b = max(r[3] for r in rects)
    w, h = max(rr - l, 1.0), max(b - t, 1.0)
    return l, t, rr, b, w, h, (l + rr) / 2, (t + b) / 2


def fit_transform(rects, width: float, height: float, pad: float = 12.0):
    """(scale, dx, dy) so that canvas = world * scale + offset fits all rects, centered, with
    the same scale on both axes. Works with negative coordinates."""
    rects = list(rects)
    bounds = _world_bounds(rects)
    if not bounds or width <= 2 * pad or height <= 2 * pad:
        return 1.0, 0.0, 0.0
    l, t, _rr, _b, w, h, _cx, _cy = bounds
    aw, ah = width - 2 * pad, height - 2 * pad
    s = min(aw / w, ah / h)
    return s, pad + (aw - w * s) / 2 - l * s, pad + (ah - h * s) / 2 - t * s


def clamp_pan(rects, width: float, height: float, pad: float, zoom: float,
              pan: tuple[float, float]) -> tuple[float, float]:
    """Keep the zoomed world bounding box covering the padded viewport without drifting into void."""
    rects = list(rects)
    bounds = _world_bounds(rects)
    if not bounds or width <= 2 * pad or height <= 2 * pad or zoom <= 1.0:
        return 0.0, 0.0
    _l, _t, _rr, _b, w, h, _cx, _cy = bounds
    s0 = fit_transform(rects, width, height, pad)[0]
    s = s0 * zoom
    if s <= 0:
        return 0.0, 0.0
    max_px = max(0.0, w / 2 - (width - 2 * pad) / (2 * s))
    max_py = max(0.0, h / 2 - (height - 2 * pad) / (2 * s))
    return max(-max_px, min(max_px, float(pan[0]))), max(-max_py, min(max_py, float(pan[1])))


def view_transform(rects, width: float, height: float, pad: float = 12.0,
                   zoom: float = 1.0, pan: tuple[float, float] = (0.0, 0.0)):
    """(scale, dx, dy) for `zoom` (>= 1) and world-space `pan` offset from the layout center."""
    rects = list(rects)
    bounds = _world_bounds(rects)
    if not bounds or width <= 2 * pad or height <= 2 * pad:
        return 1.0, 0.0, 0.0
    zoom = max(1.0, float(zoom))
    s0 = fit_transform(rects, width, height, pad)[0]
    s = s0 * zoom
    px, py = clamp_pan(rects, width, height, pad, zoom, pan)
    _l, _t, _rr, _b, _w, _h, wcx, wcy = bounds
    return s, width / 2 - (wcx + px) * s, height / 2 - (wcy + py) * s


def zoom_at(rects, width: float, height: float, pad: float, zoom: float,
            pan: tuple[float, float], cx: float, cy: float, factor: float,
            max_zoom: float = 16.0) -> tuple[float, tuple[float, float]]:
    """Scale `zoom` by `factor` keeping the world point under canvas `(cx, cy)` fixed."""
    rects = list(rects)
    bounds = _world_bounds(rects)
    if not bounds or width <= 2 * pad or height <= 2 * pad:
        return 1.0, (0.0, 0.0)
    s_old, dx_old, dy_old = view_transform(rects, width, height, pad, zoom, pan)
    wx = (cx - dx_old) / s_old
    wy = (cy - dy_old) / s_old
    new_zoom = max(1.0, min(max_zoom, float(zoom) * float(factor)))
    if new_zoom <= 1.0:
        return 1.0, (0.0, 0.0)
    s_new = fit_transform(rects, width, height, pad)[0] * new_zoom
    _l, _t, _rr, _b, _w, _h, wcx, wcy = bounds
    raw_pan = (wx - wcx - (cx - width / 2) / s_new, wy - wcy - (cy - height / 2) / s_new)
    return new_zoom, clamp_pan(rects, width, height, pad, new_zoom, raw_pan)


def pan_by(rects, width: float, height: float, pad: float, zoom: float,
           pan: tuple[float, float], delta_cx: float, delta_cy: float) -> tuple[float, float]:
    """Shift `pan` by a canvas-pixel drag `(delta_cx, delta_cy)`, clamped to the layout."""
    rects = list(rects)
    s = view_transform(rects, width, height, pad, zoom, pan)[0]
    if s <= 0 or zoom <= 1.0:
        return 0.0, 0.0
    return clamp_pan(rects, width, height, pad, zoom, (pan[0] - delta_cx / s, pan[1] - delta_cy / s))


def to_canvas(rect, tf) -> tuple[float, float, float, float]:
    s, dx, dy = tf
    return (rect[0] * s + dx, rect[1] * s + dy, rect[2] * s + dx, rect[3] * s + dy)


def hit_tile(tiles, x: float, y: float):
    """tiles: [(key, (x1, y1, x2, y2))]. The smallest tile containing the point (later tiles win
    ties, as they are drawn on top); None if the point is on no tile."""
    best, best_area = None, None
    for key, (x1, y1, x2, y2) in tiles:
        if x1 <= x <= x2 and y1 <= y <= y2:
            area = (x2 - x1) * (y2 - y1)
            if best_area is None or area <= best_area:
                best, best_area = key, area
    return best


def neighbor_tile(tiles, current, direction: str):
    """The next tile from `current` towards 'left', 'right', 'up' or 'down' (current if none)."""
    centers = {k: ((r[0] + r[2]) / 2, (r[1] + r[3]) / 2) for k, r in tiles}
    if current not in centers:
        return next(iter(centers), None)
    cx, cy = centers[current]
    best, best_score = current, None
    for k, (x, y) in centers.items():
        if k == current:
            continue
        dx, dy = x - cx, y - cy
        main, cross = {"left": (-dx, abs(dy)), "right": (dx, abs(dy)),
                       "up": (-dy, abs(dx)), "down": (dy, abs(dx))}[direction]
        if main <= 0.5:
            continue
        score = main + 2 * cross
        if best_score is None or score < best_score:
            best, best_score = k, score
    return best


def fit_text(text: str, max_chars: int) -> str:
    """Shorten with an ellipsis so it fits in max_chars characters ('' if nothing fits)."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    return text[:max_chars] if max_chars == 1 else text[:max_chars - 1] + "\u2026"
