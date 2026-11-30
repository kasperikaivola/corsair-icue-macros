"""Volume wheel -> MIDI control changes (Genelec GLM) instead of Windows volume.

The wheel sends the ordinary Volume Up/Down keys, so a low-level keyboard hook
swallows those and a worker sends the MIDI message. Keys the daemon's own macros
send carry macros.OWN_KEYS and pass through. If the MIDI port can't be opened, the
keys pass through too, so the wheel never goes dead because of a missing port.

mode "absolute" sends the level itself (GLM: CC 20, 27 = -100 dB ... 127 = 0 dB, so
dB = value - 127). A wrong idea of the current level would make the volume jump, so
before each turn of the wheel the level is refreshed from GLM: from the CC it sends
back on the port, and from GLM-Control's log while that program runs. If neither has
said anything yet, the wheel starts from the minimum. mode "relative" sends one up or
down CC per notch.

Any volume up/down key is caught, not only the wheel's: the hook can't see which
device a key came from. Mute is left alone.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import glob
import json
import logging
import math
import os
import queue
import threading
import time

import macros

log = logging.getLogger("gkeys.volume")

VK_VOLUME_DOWN, VK_VOLUME_UP = 0xAE, 0xAF
WH_KEYBOARD_LL, WM_KEYDOWN, WM_SYSKEYDOWN, WM_QUIT = 13, 0x0100, 0x0104, 0x0012
LRESULT = ctypes.c_ssize_t


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MIDIOUTCAPSW(ctypes.Structure):
    _fields_ = [("wMid", wt.WORD), ("wPid", wt.WORD), ("vDriverVersion", wt.DWORD),
                ("szPname", wt.WCHAR * 32), ("wTechnology", wt.WORD), ("wVoices", wt.WORD),
                ("wNotes", wt.WORD), ("wChannelMask", wt.WORD), ("dwSupport", wt.DWORD)]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]


class MIDIINCAPSW(ctypes.Structure):
    _fields_ = [("wMid", wt.WORD), ("wPid", wt.WORD), ("vDriverVersion", wt.DWORD),
                ("szPname", wt.WCHAR * 32), ("dwSupport", wt.DWORD)]


MIDIINPROC = ctypes.WINFUNCTYPE(None, wt.HANDLE, wt.UINT, ctypes.c_size_t, ctypes.c_size_t,
                                ctypes.c_size_t)
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_winmm = ctypes.WinDLL("winmm")
_user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
_user32.SetWindowsHookExW.restype = wt.HHOOK
_user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
_user32.CallNextHookEx.restype = LRESULT
_user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
_user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
_user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
_user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
_kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wt.HMODULE
_winmm.midiOutGetDevCapsW.argtypes = [ctypes.c_size_t, ctypes.POINTER(MIDIOUTCAPSW), wt.UINT]
_winmm.midiOutOpen.argtypes = [ctypes.POINTER(wt.HANDLE), wt.UINT, ctypes.c_size_t,
                               ctypes.c_size_t, wt.DWORD]
_winmm.midiOutShortMsg.argtypes = [wt.HANDLE, wt.DWORD]
_winmm.midiOutClose.argtypes = [wt.HANDLE]
_winmm.midiInGetDevCapsW.argtypes = [ctypes.c_size_t, ctypes.POINTER(MIDIINCAPSW), wt.UINT]
_winmm.midiInOpen.argtypes = [ctypes.POINTER(wt.HANDLE), wt.UINT, MIDIINPROC, ctypes.c_size_t,
                              wt.DWORD]
for _f in (_winmm.midiInStart, _winmm.midiInReset, _winmm.midiInClose):
    _f.argtypes = [wt.HANDLE]
_kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
_kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
_kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
_kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
_kernel32.CloseHandle.argtypes = [wt.HANDLE]

MIM_DATA, CALLBACK_FUNCTION = 0x3C3, 0x30000
CC_0_DB = 127  # GLM: value 127 is 0 dB, one value per dB
IDLE_S = 0.7  # refresh the level when the wheel has rested this long


def output_ports() -> list[str]:
    out = []
    for i in range(_winmm.midiOutGetNumDevs()):
        caps = MIDIOUTCAPSW()
        ok = _winmm.midiOutGetDevCapsW(i, ctypes.byref(caps), ctypes.sizeof(caps)) == 0
        out.append(caps.szPname if ok else "")
    return out


class MidiOut:
    def __init__(self, port: str):
        self.port = port
        self._handle: wt.HANDLE | None = None

    def open(self) -> bool:
        if self._handle:
            return True
        ports = output_ports()
        if self.port not in ports:
            return False
        h = wt.HANDLE()
        if _winmm.midiOutOpen(ctypes.byref(h), ports.index(self.port), 0, 0, 0) != 0:
            return False
        self._handle = h
        return True

    def close(self) -> None:
        if self._handle:
            _winmm.midiOutClose(self._handle)
            self._handle = None

    def control_change(self, channel: int, cc: int, value: int) -> bool:
        msg = (0xB0 | (channel - 1)) | cc << 8 | value << 16
        for _ in range(2):  # reopen once: the port may have been recreated
            if not self.open():
                return False
            if _winmm.midiOutShortMsg(self._handle, msg) == 0:
                return True
            self.close()
        return False


class MidiIn:
    """Calls on_cc(channel, cc, value) on a system thread for every control change."""

    def __init__(self, port: str, on_cc):
        self.port, self.on_cc = port, on_cc
        self._handle: wt.HANDLE | None = None
        self._cb = MIDIINPROC(self._on_midi)  # must outlive the open port

    def _on_midi(self, _handle, msg, _inst, p1, _p2):
        if msg == MIM_DATA and p1 & 0xF0 == 0xB0:
            self.on_cc((p1 & 0x0F) + 1, p1 >> 8 & 0x7F, p1 >> 16 & 0x7F)

    def open(self) -> bool:
        if self._handle:
            return True
        for i in range(_winmm.midiInGetNumDevs()):
            caps = MIDIINCAPSW()
            if (_winmm.midiInGetDevCapsW(i, ctypes.byref(caps), ctypes.sizeof(caps)) == 0
                    and caps.szPname == self.port):
                h = wt.HANDLE()
                if _winmm.midiInOpen(ctypes.byref(h), i, self._cb, 0, CALLBACK_FUNCTION) == 0:
                    self._handle = h
                    return _winmm.midiInStart(h) == 0
        return False

    def close(self) -> None:
        if self._handle:
            _winmm.midiInReset(self._handle)
            _winmm.midiInClose(self._handle)
            self._handle = None


def process_running(name: str) -> bool:
    snap = _kernel32.CreateToolhelp32Snapshot(0x2, 0)
    e = PROCESSENTRY32W(dwSize=ctypes.sizeof(PROCESSENTRY32W))
    try:
        ok = _kernel32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            if e.szExeFile.lower() == name.lower():
                return True
            ok = _kernel32.Process32NextW(snap, ctypes.byref(e))
        return False
    finally:
        _kernel32.CloseHandle(snap)


def _latest_log_file(pattern: str) -> tuple[str, tuple[str, int, int]] | None:
    try:
        path = max(glob.glob(os.path.expandvars(pattern)), key=os.path.getmtime)
        st = os.stat(path)
        return path, (path, st.st_mtime_ns, st.st_size)
    except (OSError, ValueError):
        return None


def level_from_log(pattern: str) -> float | None:
    """The last master volume (dB) GLM-Control logged, or None. Only meaningful
    while GLM-Control runs: afterwards the log no longer follows GLM."""
    found = _latest_log_file(pattern)
    if not found:
        return None
    return _read_level_file(found[0])


def _read_level_file(path: str) -> float | None:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 262144))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if '"masterVolumeDb"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("event") in ("volume-observed", "ready", "enabled"):
            state = e.get("state")
            v = e.get("masterVolumeDb", state.get("masterVolumeDb") if isinstance(state, dict) else None)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return float(v)
    return None


def validate(cfg) -> list[str]:
    """Problems with the volume_wheel section of config.json."""
    if cfg is None:
        return []
    if not isinstance(cfg, dict):
        return ["volume_wheel must be an object"]
    out = []
    if not isinstance(cfg.get("enabled", True), bool):
        out.append("volume_wheel.enabled must be true or false")
    if not (isinstance(cfg.get("port"), str) and cfg["port"].strip()):
        out.append("volume_wheel.port: a MIDI port name is needed")
    mode = cfg.get("mode", "relative")
    if mode not in ("relative", "absolute"):
        out.append("volume_wheel.mode must be relative or absolute")
    fields = [("channel", 1, 16, 1)]
    if mode == "absolute":
        fields += [("cc", 0, 127, 20), ("min", 0, 127, 27), ("max", 0, 127, 127), ("step", 1, 20, 1)]
    else:
        fields += [("up_cc", 0, 127, None), ("down_cc", 0, 127, None), ("value", 0, 127, 127)]
    for name, lo, hi, default in fields:
        v = cfg.get(name, default)
        if type(v) is not int or not lo <= v <= hi:
            out.append(f"volume_wheel.{name}: must be a whole number from {lo} to {hi}")
    if mode == "absolute" and not out and cfg.get("min", 27) >= cfg.get("max", 127):
        out.append("volume_wheel.min must be below max")
    if not isinstance(cfg.get("level_log") or "", str):
        out.append("volume_wheel.level_log must be text")
    return out


class VolumeWheel:
    def __init__(self, make_midi=MidiOut, make_midi_in=MidiIn, read_level=None):
        self._make_midi, self._make_midi_in = make_midi, make_midi_in
        self._read_level = read_level or self._level_from_glm_control
        self._midi_in = None
        self._level: float | None = None  # CC value GLM is believed to be at
        self._log_stamp: tuple[str, int, int] | None = None  # last events.jsonl stat read
        self._sent: list[tuple[float, int]] = []  # (time, value): our messages come back too
        self._last_step = 0.0
        self._cfg: dict = {}
        self._midi = None
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._swallowed: set[int] = set()  # keys whose key-up must be swallowed as well
        self._tid = 0
        self._proc = HOOKPROC(self._hook)  # must outlive the hook
        self.active = False  # port open: keys are turned into MIDI

    def start(self, cfg: dict | None) -> None:
        self.configure(cfg)
        threading.Thread(target=self._worker, name="midi", daemon=True).start()
        threading.Thread(target=self._hook_loop, name="volume-hook", daemon=True).start()

    def configure(self, cfg: dict | None) -> None:
        self._queue.put(("configure", dict(cfg or {})))

    def stop(self) -> None:
        self.active = False
        if self._tid:
            _user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)

    # -- hook: must return within milliseconds, so it only decides and queues

    def on_key(self, vk: int, down: bool, extra: int) -> bool:
        """True = swallow the key."""
        if vk not in (VK_VOLUME_UP, VK_VOLUME_DOWN) or extra == macros.OWN_KEYS:
            return False
        if not down:
            if vk in self._swallowed:
                self._swallowed.discard(vk)
                return True
            return False
        if not self.active:
            self._queue.put(("retry", None))
            return False
        self._swallowed.add(vk)
        self._queue.put(("step", vk))
        return True

    def _hook(self, code, wparam, lparam):
        try:
            if code == 0:
                k = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if self.on_key(k.vkCode, wparam in (WM_KEYDOWN, WM_SYSKEYDOWN), k.dwExtraInfo):
                    return 1
        except Exception:  # noqa: BLE001 - never break the keyboard
            log.exception("volume hook")
        return _user32.CallNextHookEx(None, code, wparam, lparam)

    def _hook_loop(self) -> None:
        self._tid = _kernel32.GetCurrentThreadId()
        msg = wt.MSG()
        _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        hook = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._proc,
                                         _kernel32.GetModuleHandleW(None), 0)
        if not hook:
            log.error("Can't install the volume key hook (error %d)", ctypes.get_last_error())
            return
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass
        _user32.UnhookWindowsHookEx(hook)

    # -- worker: owns the MIDI port

    def _worker(self) -> None:
        while True:
            kind, arg = self._queue.get()
            try:
                if kind == "configure":
                    self._apply(arg)
                elif kind == "retry":
                    self._open()
                elif kind == "step":
                    self._step(arg)
                elif kind == "feedback":
                    self._feedback(arg)
            except Exception:  # noqa: BLE001
                log.exception("volume wheel")
                self.active = False

    def _apply(self, cfg: dict) -> None:
        self.active = False
        for m in (self._midi, self._midi_in):
            if m:
                m.close()
        self._midi_in = None
        self._level, self._log_stamp, self._sent = None, None, []
        self._cfg = cfg
        enabled = bool(cfg) and cfg.get("enabled", True)
        self._midi = self._make_midi(cfg["port"]) if enabled else None
        if enabled and cfg.get("mode") == "absolute":
            self._midi_in = self._make_midi_in(cfg["port"], self._on_cc)
        self._open(report=True)

    def _open(self, report: bool = False) -> None:
        if not self._midi:
            return
        was = self.active
        self.active = self._midi.open()
        if self._midi_in:
            self._midi_in.open()
        if self.active and not was:
            log.info("Volume wheel -> MIDI port %s", self._cfg["port"])
        elif report and not self.active:
            log.warning("MIDI port %r not available; the wheel controls Windows volume",
                        self._cfg["port"])

    def _step(self, vk: int) -> None:
        if not self._midi:
            return
        if self._cfg.get("mode") == "absolute":
            return self._step_absolute(1 if vk == VK_VOLUME_UP else -1)
        cc = self._cfg["up_cc"] if vk == VK_VOLUME_UP else self._cfg["down_cc"]
        self._send(cc, self._cfg.get("value", 127))

    def _send(self, cc: int, value: int) -> bool:
        if self._midi.control_change(self._cfg.get("channel", 1), cc, value):
            log.debug("CC %d = %d", cc, value)
            return True
        self.active = False
        log.warning("MIDI port %r is gone; the wheel controls Windows volume", self._cfg["port"])
        return False

    # -- absolute level

    def _on_cc(self, channel: int, cc: int, value: int) -> None:
        # Runs on a MIDI thread: only queue it.
        if channel == self._cfg.get("channel", 1) and cc == self._cfg.get("cc", 20):
            self._queue.put(("feedback", value))

    def _feedback(self, value: int) -> None:
        now = time.monotonic()
        self._sent = [(t, v) for t, v in self._sent if now - t < 2]
        own = next((x for x in self._sent if x[1] == value), None)
        if own:
            self._sent.remove(own)  # our own message looped back
        else:
            self._level = float(value)

    def _level_from_glm_control(self) -> float | None:
        pattern = self._cfg.get("level_log")
        if not pattern or not process_running("GLM-Control.exe"):
            return None
        found = _latest_log_file(pattern)
        if not found:
            return None
        path, stamp = found
        # Only overwrite our tracked level if GLM-Control logged something new (or first read)
        if self._level is not None and stamp == self._log_stamp:
            return None
        self._log_stamp = stamp
        return _read_level_file(path)

    def _step_absolute(self, direction: int) -> None:
        c = self._cfg
        lo, hi, step = c.get("min", 27), c.get("max", 127), c.get("step", 1)
        now = time.monotonic()
        if now - self._last_step > IDLE_S:
            db = self._read_level()
            if db is not None:
                self._level = db + CC_0_DB
            log.info("Wheel: GLM is at %s",
                     "an unknown level" if self._level is None else f"{self._level - CC_0_DB:g} dB")
        self._last_step = now
        level = lo if self._level is None else self._level
        # GLM can be between two values (0.5 dB steps): go to the next whole one
        value = math.floor(level) + step if direction > 0 else math.ceil(level) - step
        value = max(lo, min(hi, value))
        self._sent.append((now, value))
        if self._send(c.get("cc", 20), value):
            self._level = float(value)
