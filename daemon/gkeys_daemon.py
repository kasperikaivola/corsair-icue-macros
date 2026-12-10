"""G-key status lighting daemon.

Owns the lighting state of the keyboard's G-keys and renders it through the
iCUE SDK (v4) in *shared* mode, so every key we don't touch keeps the active
iCUE profile's lighting.

Clients (the VS Code extension, scripts, CI pollers, ...) drive it over a tiny
localhost HTTP API:

    POST /led    {"key": "G10", "state": "running"}            -> set one key
                 {"key": "G10", "state": "running", "window": "w1"}
                                                               -> only while that window
                                                                  is in front
                 {"key": 10, "state": "failed", "color": [255, 0, 128]}
                 {"key": 10, "preview": [255, 0, 128]}    -> show a color for a few
                 {"key": 10, "preview": null}                seconds / stop showing it
    POST /clear                                                -> all keys idle
    POST /context {"id": "w1", "app": "Code.exe",              -> which keys have something
                   "keys": {"G10": true, "G9": false},            to do in that window
                   "focused": true, "gained": true}               (and: it is in front)
                  {"id": "w1", "keys": null}                   -> forget the window
    GET  /context                                              -> windows, and what is dark
    POST /arrange {"dry_run": false}                           -> tidy windows (arranger.py)
    POST /displays/restore {"dry_run": false}                  -> windows back to where they were
                                                                  in this monitor setup
    GET  /memory                                               -> learned places, usage, setups
    POST /reload                                               -> re-read config.json
    POST /macro {"key": "G1"}                                  -> run a key's action
    POST /quit                                                 -> shut the daemon down
    POST /restart                                              -> check the code on disk, then
                                                                  restart on it (keeps admin)
    GET  /state                                               -> current states
    GET  /health                                               -> session info

States: idle | running | success | failed | active  (see README.md)
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import math
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path

from cuesdk import (
    CorsairAccessLevel,
    CorsairDeviceFilter,
    CorsairDeviceType,
    CorsairError,
    CorsairEventId,
    CorsairKeyEventConfiguration,
    CorsairLedColor,
    CorsairLedGroup,
    CorsairSessionState,
    CueSdk,
)

import app_paths
import arranger
import autostart
import display_restore
import launcher
import macros
import tray
import volume
import window_events
import window_memory

log = logging.getLogger("gkeys")

# a private handle, so these argument types don't affect other users of user32
_get_ancestor = ctypes.WinDLL("user32").GetAncestor
_get_ancestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
_get_ancestor.restype = ctypes.c_void_p

STATES = ("idle", "running", "success", "failed", "active")
MAX_GKEY = 20  # SDK defines G1..G20; the original K95 RGB has 18
PREVIEW_S = 10.0  # a color preview ends by itself unless it is sent again
GA_ROOTOWNER = 3  # a dialog counts as the window that owns it
INIT_RETRY_S = 2.0  # connected but no keyboard yet (iCUE still starting): try again
STALL_S = 15.0  # render loop silent this long -> log where every thread is
SETTLE_S = 120.0  # stuck again this soon after a new session -> only a new process helps
STALL_RESTARTS_ENV = "GKEYS_STALL_RESTARTS"  # epoch times of such restarts, for the successor
STALL_RESTARTS_MAX = 3  # per hour; beyond that the daemon stays up without lighting


def thread_stacks() -> str:
    """Python stacks of all threads, for logging (a hung DLL call shows its caller)."""
    names = {t.ident: t.name for t in threading.enumerate()}
    out = []
    for ident, frame in sys._current_frames().items():
        out.append(f"--- thread {names.get(ident, ident)}:\n"
                   + "".join(traceback.format_stack(frame)))
    return "\n".join(out)


def gkey_luid(n: int) -> int:
    """SDK v4 LED id: (group << 16) | index. G-keys are their own group."""
    return (CorsairLedGroup.CLG_KeyboardGKeys << 16) | n


def parse_key(raw) -> int:
    """Accept 10, "10", "G10" or "g10" -> 10."""
    s = str(raw).strip().upper().removeprefix("G")
    n = int(s)
    if not 1 <= n <= MAX_GKEY:
        raise ValueError(f"G-key out of range: {raw}")
    return n


@dataclass
class KeyState:
    state: str = "idle"
    since: float | None = 0.0  # None: starts when the key first shows it
    color: tuple[int, int, int] | None = None  # per-request override


@dataclass
class Window:
    """What a program's window has reported about the keys."""

    app: str = ""  # program file name, lower case
    keys: dict[int, bool] = field(default_factory=dict)  # has something to do
    states: dict[int, KeyState] = field(default_factory=dict)


class Lights:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.sdk = CueSdk()
        self.lock = threading.Lock()
        self.keys: dict[int, KeyState] = {}
        self.base: dict[int, tuple[int, int, int]] = {}  # resting colors
        self.previews: dict[int, tuple[tuple[int, ...], float]] = {}  # color, expiry
        self.foreground = ""  # program in front, lower case
        self._hwnd = None  # the window in front, `foreground` is its program
        self.windows: dict[str, Window] = {}  # by the id a window reports itself with
        self.bound: dict[int, str] = {}  # window handle -> that id
        self.app_only: dict[int, set[str]] = {}  # keys that only do something in these
        self.needs_report: set[int] = set()  # off unless the front window says otherwise
        self._touched: set[int] = set()  # keys to keep sending, so they can be handed back
        self._apply_base(cfg)
        self.device_id: str | None = None
        self.device_model: str | None = None
        self.available: set[int] = set()  # G-key numbers the device reports
        self.session_state = CorsairSessionState.CSS_Invalid
        self.presses: queue.SimpleQueue[int] = queue.SimpleQueue()  # G-keys pressed
        self.macro_keys = False  # iCUE delivers G-key presses to us
        self._intercepted: set[int] = set()
        self._handlers: list = []  # ctypes callbacks the DLL may still call
        self._needs_init = threading.Event()
        self._needs_apply = threading.Event()
        self._stop = threading.Event()
        self._beat = time.monotonic()  # the render loop's last turn
        self._retry_at: float | None = None  # when to look for the keyboard again
        self._missing_logged = False  # "No keyboard found" once per connection
        # The SDK stays stuck even in new sessions: no more disconnects (each one races
        # the stuck call inside the DLL and can corrupt the heap); `on_wedged` is called.
        self.wedged = False
        self.on_wedged: Callable[[], None] | None = None

    # ---- SDK session -----------------------------------------------------

    def start(self) -> None:
        err = self.sdk.connect(self._on_session_state)
        if err != CorsairError.CE_Success:
            log.error("CorsairConnect failed: %s", err)
        threading.Thread(target=self._render_loop, name="render", daemon=True).start()
        threading.Thread(target=self._watchdog, name="watchdog", daemon=True).start()

    def _watchdog(self, poll_s: float = 5.0, stall_s: float = STALL_S,
                  settle_s: float = SETTLE_S) -> None:
        """After resuming from sleep, CorsairGetDevices can block for hours after the
        session reconnects. Ending the session releases it (it returns CE_NotConnected),
        so a stuck render loop gets a fresh session; the reconnect then re-inits.

        That is done once. If the loop is stuck again within `settle_s` of the new
        session, the SDK in this process is beyond repair (seen 2026-12-08: every new
        session hung in get_devices, and the 13th disconnect corrupted the heap), so
        the watchdog hands over to `on_wedged` instead of disconnecting again."""
        reported, last_reset = False, None
        while not self._stop.wait(poll_s):
            now = time.monotonic()
            stalled = now - self._beat
            if stalled <= stall_s:
                if reported:
                    reported = False
                    log.info("Render loop running again")
                # Frames right after a reset don't count: the released call returns,
                # and the next one may hang the same way.
                if last_reset is not None and now - last_reset > settle_s:
                    last_reset = None
                continue
            if not reported:
                reported = True
                log.error("Render loop stuck for %.0f s (iCUE session %s):\n%s",
                          stalled, self.session_state, thread_stacks())
            if self.wedged:
                continue
            if last_reset is None:
                last_reset = now
                self._reconnect()
            else:
                self.wedged = True
                log.error("Stuck again %.0f s after a new iCUE session: the SDK needs a "
                          "new process", now - last_reset)
                if self.on_wedged:
                    try:
                        self.on_wedged()
                    except Exception:  # noqa: BLE001 - the daemon stays up, unlit
                        log.exception("Handling the stuck SDK failed")

    def _reconnect(self) -> None:
        log.warning("Reconnecting to iCUE to release the stuck call")
        # see stop(): the wrapper drops its callback before CorsairDisconnect
        self._handlers.append(getattr(self.sdk, "session_state_changed_event_handler", None))
        try:
            self.sdk.disconnect()
            err = self.sdk.connect(self._on_session_state)
            if err != CorsairError.CE_Success:
                log.error("CorsairConnect failed: %s", err)
        except Exception:  # noqa: BLE001 - try again on the next stall
            log.exception("Reconnecting failed")

    def stop(self) -> None:
        self._stop.set()
        if self.wedged:
            return  # a disconnect would race the stuck call (heap corruption)
        # cuesdk 4.0.84 drops its ctypes callback *before* CorsairDisconnect, and the
        # DLL then fires a final state change into freed memory (0xC000001D crash).
        # Holding our own reference keeps the callback alive for the call.
        keepalive = (getattr(self.sdk, "session_state_changed_event_handler", None),
                     getattr(self.sdk, "event_handler", None))
        try:
            self.sdk.disconnect()
        except Exception:  # noqa: BLE001 - best effort on shutdown
            pass
        del keepalive

    def _on_session_state(self, evt) -> None:
        # Runs on an SDK thread: only record it, do the work in the render loop.
        self.session_state = int(evt.state.value)
        log.info("iCUE session: %s", evt.state)
        if self.session_state == CorsairSessionState.CSS_Connected:
            self._missing_logged = False
            self._needs_init.set()
        else:
            self.device_id = None
            self.macro_keys = False
            self._retry_at = None

    def _on_event(self, evt) -> None:
        # Runs on an SDK thread: only queue it.
        if int(evt.id.value) == CorsairEventId.CEI_KeyEvent and evt.data.is_pressed:
            self.presses.put(int(evt.data.key_id.value))

    def _listen(self, device_id: str) -> bool:
        """Subscribe to G-key presses. Needs key-listening access, which keeps
        lighting shared. Returns False if iCUE refuses."""
        err = self.sdk.request_control(device_id, CorsairAccessLevel.CAL_ExclusiveKeyEventsListening)
        if err != CorsairError.CE_Success:
            log.warning("G-key listening refused (%s); macros only work by shortcut", err)
            return False
        if handler := getattr(self.sdk, "event_handler", None):
            self._handlers.append(handler)  # see stop(): must outlive the unsubscribe
            self.sdk.unsubscribe_from_events()
        err = self.sdk.subscribe_for_events(self._on_event)
        if err != CorsairError.CE_Success:
            log.warning("subscribe_for_events: %s", err)
            return False
        self._intercepted = set()
        return True

    def _apply_settings(self) -> None:
        """Layer priority, and take over exactly the keys that have an action."""
        self.sdk.set_layer_priority(int(self.cfg.get("layer_priority", 200)))
        if not self.macro_keys:
            return
        want = {parse_key(n) for n, k in self.cfg.get("keys", {}).items() if macros.has_action(k)}
        want &= self.available
        for n in sorted(want ^ self._intercepted):
            err = self.sdk.configure_key_event(
                self.device_id, CorsairKeyEventConfiguration(key_id=n, is_intercepted=n in want))
            if err != CorsairError.CE_Success:
                log.warning("G%d: configure_key_event(%s): %s", n, n in want, err)
            elif n in want:
                self._intercepted.add(n)
            else:
                self._intercepted.discard(n)
        log.info("Handling presses of: %s",
                 ", ".join(f"G{n}" for n in sorted(self._intercepted)) or "none")

    def _init_device(self) -> None:
        devices, err = self.sdk.get_devices(
            CorsairDeviceFilter(device_type_mask=CorsairDeviceType.CDT_Keyboard)
        )
        if err != CorsairError.CE_Success or not devices:
            # Right after iCUE (re)starts it lists no devices for a while.
            if not self._missing_logged:
                log.warning("No keyboard found (err=%s); retrying every %g s",
                            err, INIT_RETRY_S)
                self._missing_logged = True
            if self.session_state == CorsairSessionState.CSS_Connected:
                self._retry_at = time.monotonic() + INIT_RETRY_S
            return
        self._retry_at = None
        want = self.cfg.get("device_model_contains", "").lower()
        dev = next((d for d in devices if want in d.model.lower()), devices[0])

        positions, err = self.sdk.get_led_positions(dev.device_id)
        ids = {p.id for p in positions or []}
        self.available = {n for n in range(1, MAX_GKEY + 1) if gkey_luid(n) in ids}

        self.macro_keys = self._listen(dev.device_id)
        if not self.macro_keys:
            err = self.sdk.request_control(dev.device_id, CorsairAccessLevel.CAL_Shared)
            if err != CorsairError.CE_Success:
                log.warning("request_control(shared) returned %s", err)
        self.device_id, self.device_model = dev.device_id, dev.model
        log.info(
            "Using %s - G-keys available: %s",
            dev.model,
            ", ".join(f"G{n}" for n in sorted(self.available)) or "none?!",
        )

    # ---- state -----------------------------------------------------------

    def _apply_base(self, cfg: dict) -> None:
        self.base = {parse_key(n): tuple(k["color"])
                     for n, k in cfg.get("keys", {}).items() if k.get("color") is not None}
        self.app_only = {}
        self.needs_report = {parse_key(n) for n, k in cfg.get("keys", {}).items()
                             if k.get("needs_report")}
        for name, k in cfg.get("keys", {}).items():
            apps = {app.lower() for app, a in (k.get("apps") or {}).items()
                    if (a or {}).get("type", "none") != "none"}
            if apps and (k.get("action") or {}).get("type", "none") == "none":
                self.app_only[parse_key(name)] = apps
        self._touched |= self.base.keys() | self.app_only.keys() | self.needs_report

    def reconfigure(self, cfg: dict) -> None:
        with self.lock:
            self.cfg = cfg
            self._apply_base(cfg)
        self._needs_apply.set()

    def set_state(self, n: int, state: str, color=None, window: str | None = None) -> None:
        """Without a window the state shows whatever is in front; with one, only while
        that window is."""
        if state not in STATES:
            raise ValueError(f"unknown state {state!r}; expected one of {STATES}")
        color = tuple(color) if color else None
        with self.lock:
            if window is None:
                self.keys[n] = KeyState(state, time.monotonic(), color)
            else:
                states = self.windows.setdefault(window, Window()).states
                if state == "idle":
                    states.pop(n, None)
                else:
                    # a success isn't used up while nobody is looking at its window
                    states[n] = KeyState(state, None, color)
                self._touched.add(n)
        log.info("G%d -> %s%s", n, state, f" (window {window[:8]})" if window else "")

    def set_preview(self, n: int, color) -> None:
        """Show `color` on a key over whatever it is doing; None ends it. The key's
        state carries on underneath."""
        with self.lock:
            if color is None:
                self.previews.pop(n, None)
            else:
                self.previews[n] = (tuple(color), time.monotonic() + PREVIEW_S)
            self._touched.add(n)

    def report(self, window: str, app: str, keys: dict[int, bool],
               focused: bool = False, gained: bool = False) -> None:
        """A window says which keys have something to do in it. If it says it has focus,
        remember that the window in front is this one.

        `gained` marks the moment of getting focus and may take over a window handle.
        A repeated report may only claim an unknown one: it can arrive just after the
        user has switched to another window."""
        hwnd, program = self._front_window() if focused else (0, "")
        with self.lock:
            if not (window in self.windows and self.windows[window].app):
                log.info("Window %s (%s) is reporting its keys", window[:8], app)
            entry = self.windows.setdefault(window, Window())
            entry.app, entry.keys = app.lower(), dict(keys)
            self._touched |= keys.keys()
            if hwnd and program == entry.app and (gained or hwnd not in self.bound):
                self.bound = {h: i for h, i in self.bound.items() if i != window}
                self.bound[hwnd] = window

    def drop_window(self, window: str) -> None:
        """A window closed: forget what it reported."""
        with self.lock:
            self.windows.pop(window, None)
            self.bound = {h: i for h, i in self.bound.items() if i != window}

    def context_snapshot(self) -> dict:
        with self.lock:
            return {
                "foreground": self.foreground,
                "front": self.bound.get(self._hwnd),
                "windows": {
                    window: {
                        "app": w.app,
                        "keys": {f"G{n}": usable for n, usable in sorted(w.keys.items())},
                        "states": {f"G{n}": k.state for n, k in sorted(w.states.items())
                                   if k.state != "idle"},
                    } for window, w in self.windows.items()},
                "dark": [f"G{n}" for n in sorted(self._touched)
                         if not self._usable(n) and self._state(n).state == "idle"],
            }

    def flash(self, key, state: str) -> None:
        try:
            n = parse_key(key)
        except ValueError:
            return
        self.set_state(n, state)
        t = threading.Timer(1.5, self.set_state, (n, "idle"))
        t.daemon = True
        t.start()

    def clear(self) -> None:
        now = time.monotonic()
        with self.lock:
            for n in self.keys:
                self.keys[n] = KeyState("idle", now)
            for w in self.windows.values():
                w.states.clear()

    def snapshot(self) -> dict:
        with self.lock:
            return {f"G{n}": k.state for n, k in sorted(self.keys.items())}

    # ---- rendering -------------------------------------------------------

    def _front(self) -> Window | None:
        """The report of the window in front, if it has made one."""
        return self.windows.get(self.bound.get(self._hwnd))

    def _usable(self, n: int) -> bool:
        """Whether pressing the key would do something right now, as far as we know."""
        front = self._front()
        if front and n in front.keys:
            return front.keys[n]
        if n in self.needs_report:
            return False
        apps = self.app_only.get(n)
        return apps is None or self.foreground in apps

    def _state(self, n: int) -> KeyState:
        """What the key shows: the front window's state, else the one for all windows."""
        front = self._front()
        if front:
            mine = front.states.get(n)
            if mine and mine.state != "idle":  # a faded success stays behind as idle
                return mine
        return self.keys.get(n) or KeyState()

    def _front_window(self) -> tuple[int, str]:
        """Handle and program of the window in front; (0, "") while windows switch."""
        hwnd = arranger.user32.GetForegroundWindow()
        if not hwnd:
            return 0, ""
        hwnd = _get_ancestor(hwnd, GA_ROOTOWNER) or hwnd
        if hwnd == self._hwnd:
            return hwnd, self.foreground
        return hwnd, arranger.process_name(hwnd).lower()

    def _watch_foreground(self) -> None:
        hwnd, program = self._front_window()
        if hwnd:
            with self.lock:
                self._hwnd, self.foreground = hwnd, program

    def _color_for(self, n: int, ks: KeyState, now: float):
        """Return (r, g, b, a) for a key. a=0 hands the key back to iCUE."""
        if preview := self.previews.get(n):
            if now < preview[1]:
                return (*preview[0], 255)
            del self.previews[n]
        # a key with nothing to do is switched off; status states still show on it
        rest = self.base.get(n) if self._usable(n) else (0, 0, 0)
        resting = (*rest, 255) if rest is not None else (0, 0, 0, 0)
        c = self.cfg
        if ks.since is None:
            ks.since = now
        elapsed = now - ks.since
        base = ks.color or tuple(c["colors"].get(ks.state, (0, 0, 0)))

        if ks.state == "idle":
            return resting

        if ks.state == "running":
            lo = c["breathing_min"]
            phase = 0.5 + 0.5 * math.sin(elapsed * 2 * math.pi / c["breathing_period_s"])
            k = lo + (1 - lo) * phase
            return (*(int(v * k) for v in base), 255)

        hold = {"success": c["success_hold_s"], "failed": c["failed_hold_s"]}.get(ks.state, 0)
        if hold and elapsed > hold:
            t = (elapsed - hold) / max(c["fade_s"], 1e-3)
            if t >= 1:
                ks.state = "idle"  # fade finished; caller holds the lock
                return resting
            if rest is not None:
                return (*(int(b + (q - b) * t) for b, q in zip(base, rest)), 255)
            return (*base, int(255 * (1 - t)))

        return (*base, 255)

    def _render_loop(self) -> None:
        while not self._stop.is_set():
            frame = 1 / float(self.cfg.get("fps", 30))
            start = self._beat = time.monotonic()
            try:
                self._frame(start)
            except Exception:  # noqa: BLE001 - the loop must outlive any one frame
                log.exception("Render frame failed")
                frame = 1.0  # don't flood the log if it keeps failing
            self._stop.wait(max(0.0, frame - (time.monotonic() - start)))

    def _frame(self, start: float) -> None:
        if self._retry_at is not None and start >= self._retry_at:
            self._retry_at = None
            self._needs_init.set()
        if self._needs_init.is_set():
            self._needs_init.clear()
            try:
                self._init_device()
            except Exception:  # noqa: BLE001
                log.exception("Device init failed")
            self._needs_apply.set()
        if self.device_id and self._needs_apply.is_set():
            self._needs_apply.clear()
            try:
                self._apply_settings()
            except Exception:  # noqa: BLE001
                log.exception("Applying settings failed")

        device_id = self.device_id  # the SDK thread may clear it meanwhile
        if not device_id:
            return
        try:
            self._watch_foreground()
        except OSError:
            log.debug("foreground window unreadable", exc_info=True)
        with self.lock:
            leds = []
            self._touched |= self.keys.keys()
            for n in sorted(self._touched):
                if self.available and n not in self.available:
                    continue
                r, g, b, a = self._color_for(n, self._state(n), start)
                leds.append(CorsairLedColor(id=gkey_luid(n), r=r, g=g, b=b, a=a))
        if leds:
            err = self.sdk.set_led_colors(device_id, leds)
            if err != CorsairError.CE_Success:
                log.debug("set_led_colors: %s", err)


# ---- window arranging ----------------------------------------------------


class Arrange:
    """Runs arranger.arrange() one at a time and flashes the configured G-key.
    The lock is shared with everything else that moves windows (display restore)."""

    def __init__(self, cfg: dict, lights: Lights, memory=None):
        self.cfg, self.lights, self.memory = cfg, lights, memory
        self.lock = threading.Lock()
        self.preset: str | None = None  # of the last tidy: new windows follow its slots

    def __call__(self, dry_run: bool = False, preset: str | None = None,
                 cycle: bool = False, keep_active: bool = False) -> dict:
        if not self.lock.acquire(blocking=False):
            return {"error": "already arranging"}
        try:
            result = arranger.arrange(self.cfg, dry_run, preset=preset, cycle=cycle,
                                      memory=self.memory, keep_active=keep_active)
            if not dry_run:
                self.preset = preset
        except Exception as e:  # noqa: BLE001 - e.g. FancyZones files missing
            log.exception("arrange failed")
            result = {"error": str(e)}
        finally:
            self.lock.release()
        led = self.cfg.get("led_key")
        if led and not dry_run:
            self.lights.flash(led, "failed" if "error" in result else "success")
        return result

    def _preset(self) -> str | None:
        try:
            arranger.resolve_config(self.cfg, self.preset)
            return self.preset
        except ValueError:  # renamed or removed since
            return None

    def place_new(self, hwnd: int) -> dict:
        """A window just opened: give it a zone, unless a tidy is running (it does that)."""
        if not self.lock.acquire(blocking=False):
            return {"placed": False}
        try:
            return arranger.place_new(self.cfg, hwnd, self._preset(), self.memory)
        except Exception:  # noqa: BLE001
            log.exception("placing a new window failed")
            return {"placed": False}
        finally:
            self.lock.release()

    def place_of(self, hwnd: int):
        """(window, place) for learning where the user put it; None if not ours to manage."""
        return arranger.window_place(self.cfg, hwnd, self._preset())


# ---- macros and config ---------------------------------------------------


CYCLE_WINDOW_S = 15.0


def arrange_cycle_window(cfg: dict) -> float:
    """Seconds after an arrange press during which the same key rotates instead."""
    v = (cfg.get("arrange") or {}).get("cycle_window_s", CYCLE_WINDOW_S)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else CYCLE_WINDOW_S


class App:
    """Ties config, lights, arranger and macros together."""

    def __init__(self, path: Path, cfg: dict):
        self.path, self.cfg = path, cfg
        self.lights = Lights(cfg)
        # what windows did between presses; kept next to the config, like its backup
        self.memory = window_memory.WindowMemory(path.with_name("window-memory.json"))
        self.arrange = Arrange(cfg.get("arrange", {}), self.lights, self.memory)
        self.displays = display_restore.DisplayRestore(
            path.with_name("displays.json"), user_moved=self.memory.user_moved,
            lock=self.arrange.lock)
        self.events = window_events.WindowEvents(
            on_focus=self._on_focus, on_moved=self._on_moved, on_new=self._on_new,
            on_closed=self.memory.forget)
        self._apply_window_settings(cfg)
        self.hotkeys = macros.Hotkeys(self.on_hotkey)
        self.wheel = volume.VolumeWheel()
        self._reload_lock = threading.Lock()
        self._arrange_cycle_lock = threading.Lock()
        # (key, preset) of the last arrange press and when it finished, for repeat presses
        self._last_arrange: tuple[tuple[str, str | None], float] | None = None
        # How to start this daemon again (see successor_command); None = can't restart.
        self.successor: list[str] | None = None
        self.successor_cwd: str | None = None
        self.restart_requested = False
        self.server = None  # set by main(); the tray stops it
        self.tray: tray.Tray | None = None
        self.lights.on_wedged = self.restart_after_stall

    def check_successor(self) -> None:
        """Run the successor's --check, so a broken edit never replaces a working daemon."""
        if not self.successor:
            raise RuntimeError("this daemon can't restart itself")
        cmd = [*self.successor, "--check"]
        exe = Path(cmd[0])
        if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists():
            cmd[0] = str(exe.with_name("python.exe"))  # pythonw would lose the traceback
        try:
            r = subprocess.run(cmd, cwd=self.successor_cwd,
                               capture_output=True, text=True, timeout=60,
                               creationflags=subprocess.CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError("the new code's check did not finish") from e
        if r.returncode:
            out = (r.stderr or r.stdout or "").strip().splitlines()
            raise RuntimeError("the new code fails its check (exit code %d)%s" % (
                r.returncode, ":\n" + "\n".join(out[-15:]) if out else ""))

    def start(self) -> None:
        self.lights.start()
        self.hotkeys.start()
        self.apply_hotkeys()
        self.wheel.start(self.cfg.get("volume_wheel"))
        self.events.start()
        self.displays.start()
        threading.Thread(target=self._press_loop, name="presses", daemon=True).start()

    def _press_loop(self) -> None:
        while True:
            n = self.lights.presses.get()
            log.info("G%d pressed", n)
            # Only keys we took over: iCUE runs its own action for the rest.
            if n in self.lights._intercepted:
                threading.Thread(target=self.on_hotkey, args=(f"G{n}",), daemon=True).start()

    # ---- the notification area icon ----------------------------------------

    def start_tray(self) -> None:
        self.tray = tray.Tray(app_paths.asset_path("gkeys.ico"), on_open=self.open_editor,
                              on_restart=self.restart_from_tray, on_quit=self.quit,
                              status=self.tray_status)
        if not self.tray.start():
            log.warning("No notification area icon")

    def open_editor(self) -> None:
        launcher.open_editor(self.path)

    def quit(self) -> None:
        log.info("Quit from the notification area")
        if self.server:
            self.server.shutdown()  # main() then stops everything

    def restart_from_tray(self) -> None:
        log.info("Restart from the notification area")
        try:
            self.check_successor()
        except RuntimeError as e:
            log.error("Restart refused: %s", e)
            _message_box("Restart daemon", f"The daemon keeps running.\n\n{e}")
            return
        self.restart_requested = True
        self.quit()

    def restart_after_stall(self) -> None:
        """The iCUE SDK is stuck for good in this process (Lights.on_wedged, on the
        watchdog thread): hand over to a fresh daemon, unless that already happened
        too often lately (then iCUE itself is the problem; hotkeys keep working)."""
        now = time.time()
        recent = [t for t in stall_restarts() if now - t < 3600]
        if len(recent) >= STALL_RESTARTS_MAX:
            log.error("Restarted %d times within an hour for a stuck iCUE SDK; staying up "
                      "without lighting. Restarting iCUE may help", len(recent))
            return
        self.check_successor()  # a broken successor: raises, and this one stays up
        os.environ[STALL_RESTARTS_ENV] = ",".join(f"{t:.0f}" for t in [*recent, now])
        log.warning("Restarting the daemon to get a working iCUE SDK")
        self.restart_requested = True
        if self.server:
            self.server.shutdown()  # main() then starts the successor

    def tray_status(self) -> str:
        lights = self.lights
        if lights.device_id is None:
            text = "Waiting for iCUE and the keyboard"
        else:
            text = f"{lights.device_model or 'Keyboard'} connected"
            if not lights.macro_keys:
                text += ", G-key presses via hotkeys only"
        return text + (" (admin)" if is_elevated() else "")

    def stop(self) -> None:
        if self.tray:
            self.tray.stop()
        self.events.stop()
        self.displays.stop()
        self.memory.save(force=True)
        self.wheel.stop()
        self.hotkeys.stop()
        self.lights.stop()

    # ---- window events (window_events thread) ----------------------------

    def _apply_window_settings(self, cfg: dict) -> None:
        self.displays.enabled = (cfg.get("arrange") or {}).get("restore_displays", True) is not False

    def _on_focus(self, hwnd: int) -> None:
        self.memory.focused(hwnd, arranger.process_name(hwnd) if hwnd else "")
        self.memory.save()

    def _on_moved(self, hwnd: int) -> None:
        """Learn where the user puts windows: only the window in front, moved by someone
        other than us, while the monitors aren't changing (Windows moves windows then)."""
        if (self.cfg.get("arrange") or {}).get("learn", True) is False:
            return
        if arranger.moved_by_us(hwnd):
            return
        fg = arranger.user32.GetForegroundWindow()
        if not fg or (_get_ancestor(fg, GA_ROOTOWNER) or fg) != hwnd:
            return
        if not self.displays.stable():
            return
        found = self.arrange.place_of(hwnd)
        if found is None:
            return
        w, place = found
        self.memory.user_placed(hwnd, w.process, place)
        self.memory.save()

    def _on_new(self, hwnd: int) -> None:
        if (self.cfg.get("arrange") or {}).get("place_new", True) is False:
            return
        if not self.displays.stable():
            return  # windows reappearing with a monitor: the restore puts them back
        self.arrange.place_new(hwnd)

    def apply_hotkeys(self) -> list[str]:
        combos = {n: k["trigger"] for n, k in self.cfg.get("keys", {}).items()
                  if k.get("trigger") and macros.has_action(k)}
        if legacy := self.cfg.get("arrange", {}).get("hotkey"):
            combos["arrange"] = legacy
        return self.hotkeys.set(combos)

    def reload(self) -> dict:
        with self._reload_lock:
            cfg = load_config(self.path)
            warnings = []
            for name in ("host", "port"):
                if cfg.get(name) != self.cfg.get(name):
                    warnings.append(f"{name} changes need a daemon restart")
            old, self.cfg = self.cfg, cfg
            self.lights.reconfigure(cfg)
            # reopening the port forgets GLM's level, so only do it for a real change
            if cfg.get("volume_wheel") != old.get("volume_wheel"):
                self.wheel.configure(cfg.get("volume_wheel"))
            self.arrange.cfg = cfg.get("arrange", {})
            self._apply_window_settings(cfg)
            self.clear_arrange_cycle()
            warnings += self.apply_hotkeys()
            log.info("Config reloaded")
            return {"ok": True, "warnings": warnings}

    def clear_arrange_cycle(self) -> None:
        with self._arrange_cycle_lock:
            self._last_arrange = None

    def _run_arrange_key(self, key_name: str, preset: str | None,
                         keep_active: bool = False) -> None:
        """The first press tidies; pressing the same key again soon after (within
        arrange.cycle_window_s of the last press) rotates windows of the same program
        (keep_active: except the active window, which stays on top)."""
        token = (key_name, preset or None)
        window = arrange_cycle_window(self.cfg)
        with self._arrange_cycle_lock:
            last = self._last_arrange
            cycle = (last is not None and last[0] == token
                     and time.monotonic() - last[1] <= window)
        result = self.arrange(preset=preset, cycle=cycle, keep_active=keep_active)
        if "error" in result:
            self.clear_arrange_cycle()
            raise RuntimeError(result["error"])
        with self._arrange_cycle_lock:
            self._last_arrange = (token, time.monotonic())

    def run_macro(self, name: str, app: str | None) -> bool:
        action = macros.action_for(self.cfg.get("keys", {}).get(name, {}), app)
        t = action.get("type", "none")
        if t == "none":
            return False
        log.info("%s: running %s (app: %s)", name, t, app)
        if t == "arrange":
            preset = action.get("preset")
            self._run_arrange_key(name, preset if preset else None,
                                  action.get("keep_active_on_top") is True)
            return True
        self.clear_arrange_cycle()
        if t == "snap" and action.get("direction") == "up":
            arranger.snap_up(self.cfg.get("arrange", {}), self.arrange._preset())
            return True
        macros.run_action(action, self.arrange)
        return True

    def on_hotkey(self, name: str) -> None:
        try:
            if name == "arrange":
                self._run_arrange_key("arrange", None)
            else:
                self.run_macro(name, arranger.foreground_process())
        except Exception as e:  # noqa: BLE001 - a bad macro must not kill the daemon
            log.error("%s: macro failed: %s", name, e)
            self.lights.flash(name, "failed")


def load_config(path: Path) -> dict:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    problems = macros.validate_config(cfg)
    if problems:
        raise ValueError("; ".join(problems))
    return cfg


# ---- HTTP API ------------------------------------------------------------


def make_handler(app: App):
    lights, arrange = app.lights, app.arrange

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # route through logging
            log.debug("http: " + fmt, *args)

        def _send(self, code: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/state":
                return self._send(200, lights.snapshot())
            if self.path == "/context":
                return self._send(200, lights.context_snapshot())
            if self.path == "/memory":
                return self._send(200, {**app.memory.describe(),
                                        "monitor_setups": app.displays.snapshot_info(),
                                        "monitor_setup": app.displays.current})
            if self.path == "/health":
                return self._send(200, {
                    "session": int(lights.session_state),
                    "connected": lights.device_id is not None,
                    "device": lights.device_model,
                    "gkeys": sorted(lights.available),
                    "macro_keys": lights.macro_keys,
                    "volume_wheel": app.wheel.active,
                    "monitor_setup": app.displays.current,
                    "elevated": is_elevated(),
                    "pid": os.getpid(),
                })
            self._send(404, {"error": "not found"})

        def do_POST(self):
            try:
                # A web page could POST here; browsers always add Origin, our clients don't.
                guarded = ("/macro", "/reload", "/arrange", "/quit", "/restart",
                           "/displays/restore")
                if self.path in guarded and self.headers.get("origin"):
                    return self._send(403, {"error": "not allowed from a browser"})
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/quit":
                    log.info("Quit requested")
                    self._send(200, {"ok": True})
                    self.server.shutdown()  # fine here: not the serve_forever thread
                    return None
                if self.path == "/restart":
                    log.info("Restart requested")
                    app.check_successor()  # raises, and this daemon keeps running
                    app.restart_requested = True
                    self._send(200, {"ok": True, "pid": os.getpid()})
                    self.server.shutdown()  # main() starts the successor once stopped
                    return None
                if self.path == "/led":
                    n = parse_key(body["key"])
                    if "preview" in body:
                        color = body["preview"]
                        if color is not None and not macros.is_color(color):
                            raise ValueError("preview must be [r, g, b] or null")
                        lights.set_preview(n, color)
                    else:
                        window = body.get("window")
                        if window is not None and not (isinstance(window, str) and window):
                            raise ValueError("window must be text")
                        lights.set_state(n, body["state"], body.get("color"), window)
                    return self._send(200, {"ok": True})
                if self.path == "/context":
                    window, keys = body["id"], body["keys"]
                    if not isinstance(window, str) or not window:
                        raise ValueError("id must be text")
                    if keys is None:
                        lights.drop_window(window)
                    else:
                        if not isinstance(body["app"], str) or not body["app"]:
                            raise ValueError("app must be a program file name")
                        if not (isinstance(keys, dict)
                                and all(isinstance(v, bool) for v in keys.values())):
                            raise ValueError("keys must map G-keys to true or false, or be null")
                        lights.report(window, body["app"],
                                      {parse_key(n): v for n, v in keys.items()},
                                      body.get("focused") is True, body.get("gained") is True)
                    return self._send(200, {"ok": True})
                if self.path == "/reload":
                    return self._send(200, app.reload())
                if self.path == "/macro":
                    name = f"G{parse_key(body['key'])}"
                    if not app.run_macro(name, body.get("app")):
                        raise ValueError(f"{name} has no action here")
                    return self._send(200, {"ok": True})
                if self.path == "/arrange":
                    preset = body.get("preset")
                    if preset is not None and not isinstance(preset, str):
                        raise ValueError("preset must be text")
                    dry_run = bool(body.get("dry_run"))
                    keep = body.get("keep_active_on_top") is True
                    if body.get("cycle"):
                        result = arrange(dry_run, preset=preset or None, cycle=True,
                                         keep_active=keep)
                    else:
                        result = arrange(dry_run, preset=preset or None)
                    if not dry_run and "error" not in result:
                        app.clear_arrange_cycle()
                    return self._send(500 if "error" in result else 200, result)
                if self.path == "/displays/restore":
                    actions = app.displays.restore(dry_run=bool(body.get("dry_run")))
                    return self._send(200, {"actions": actions})
                if self.path == "/clear":
                    lights.clear()
                    return self._send(200, {"ok": True})
                self._send(404, {"error": "not found"})
            except (KeyError, ValueError, json.JSONDecodeError) as e:
                self._send(400, {"error": str(e)})
            except (OSError, RuntimeError) as e:  # a macro or file that didn't work
                log.error("%s failed: %s", self.path, e)
                self._send(500, {"error": str(e)})

    return Handler


class Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR would let a second daemon share the port; refuse instead.
    allow_reuse_address = False


def _address(config: Path) -> tuple[str, int]:
    host, port = "127.0.0.1", 47800
    try:
        cfg = json.loads(config.read_text(encoding="utf-8"))
        host, port = cfg.get("host", host), int(cfg.get("port", port))
    except (OSError, ValueError, AttributeError, TypeError):
        pass  # an unreadable config must not keep the daemon from being stopped
    return ("127.0.0.1" if host == "0.0.0.0" else host), port


def stop_running(config: Path) -> bool:
    """Ask the daemon on the configured port to quit and wait for it. True if none
    is left listening."""
    host, port = _address(config)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(f"http://{host}:{port}/quit", data=b"{}", method="POST")
    try:
        opener.open(request, timeout=5).close()
    except urllib.error.HTTPError as e:
        e.close()
        log.error("Whatever listens on port %d refused to quit (HTTP %d)", port, e.code)
        return False
    except OSError:
        return True  # nothing is listening
    for _ in range(50):
        try:
            socket.create_connection((host, port), 0.2).close()
        except OSError:
            return True
        time.sleep(0.1)
    log.error("The daemon on port %d did not stop", port)
    return False


def restart_running(config: Path, wait_s: float = 20) -> bool:
    """Have the running daemon restart itself on the code and config on disk, and wait
    until its successor answers. The successor inherits its admin rights: no UAC prompt."""
    host, port = _address(config)
    url = f"http://{host}:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(f"{url}/restart", data=b"{}", method="POST"),
                         timeout=90) as reply:
            old = json.loads(reply.read()).get("pid")
    except urllib.error.HTTPError as e:
        with e:
            try:
                reason = json.loads(e.read()).get("error")
            except ValueError:
                reason = None
        log.error("The daemon did not restart (HTTP %d): %s", e.code, reason or "no reason given")
        return False
    except OSError:
        log.error("No daemon answers on port %d. Start it with scripts\\run-daemon.cmd", port)
        return False
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        time.sleep(0.25)
        try:
            with opener.open(f"{url}/health", timeout=2) as reply:
                health = json.loads(reply.read())
        except (OSError, ValueError):
            continue
        if health.get("pid") != old:
            log.info("Restarted (pid %s → %s)%s", old, health.get("pid"),
                     "" if health.get("elevated") else ", without admin rights")
            return True
    log.error("The restarted daemon did not answer within %g s. See its log", wait_s)
    return False


def stall_restarts() -> list[float]:
    """When earlier daemons restarted for a stuck SDK (passed down in the environment)."""
    out = []
    for part in os.environ.get(STALL_RESTARTS_ENV, "").split(","):
        try:
            out.append(float(part))
        except ValueError:
            pass
    return out


def successor_command(argv: list[str]) -> list[str]:
    """The command line that starts this daemon again with the same arguments. It
    already has (or was refused) admin rights, so the copy doesn't ask for them again."""
    args = [a for a in argv if a not in ("--replace", "--no-elevate")]
    args += ["--replace", "--no-elevate"]  # --replace waits until the port is free
    if not app_paths.FROZEN:
        args = [str(Path(__file__).resolve()), *args]
    return [sys.executable, *args]


def run_demo(lights: Lights) -> None:
    """Walk every state across G1..G18 so you can eyeball the effects."""
    seq = ["running", "success", "failed", "active", "idle"]
    for step, state in enumerate(seq):
        for n in range(1, 19):
            lights.set_state(n, seq[(step + n // 6) % len(seq)])
        log.info("demo step %d/%d", step + 1, len(seq))
        time.sleep(4)
    lights.clear()


def _message_box(title: str, text: str) -> None:
    MB_ICONERROR, MB_SETFOREGROUND, MB_TOPMOST = 0x10, 0x10000, 0x40000
    ctypes.windll.user32.MessageBoxW(None, text, f"G-Key Lights: {title}",
                                     MB_ICONERROR | MB_SETFOREGROUND | MB_TOPMOST)


def daemon_answers(config: Path) -> bool:
    host, port = _address(config)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        opener.open(f"http://{host}:{port}/health", timeout=2).close()
        return True
    except OSError:
        return False


def open_app(config: Path) -> int:
    """What the Start menu and desktop shortcuts do: start the daemon unless it is running,
    then open the editor (or bring it to the front)."""
    if not daemon_answers(config):
        exe, args = app_paths.daemon_launch_parts()
        log.info("Starting the daemon")
        launcher.start_detached([exe, *args, "--config", str(config)], str(Path(exe).parent))
    launcher.open_editor(config)
    return 0


def is_elevated() -> bool:
    """True when running with an elevated (Administrator) token."""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def _relaunch_as_admin(argv: list[str], show_console: bool) -> bool:
    """Start an elevated copy of the daemon with UAC; True if the launch succeeded."""
    args = [*argv, "--no-elevate"]
    if not app_paths.FROZEN:
        args = [str(Path(__file__).resolve()), *args]
    res = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", sys.executable, subprocess.list2cmdline(args), None,
        1 if show_console else 0,
    )
    return res > 32


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", help="default: config.json next to this file; "
                                     "installed: in %%APPDATA%%\\G-Key Lights")
    ap.add_argument("--demo", action="store_true", help="cycle all states on G1..G18 and exit")
    ap.add_argument("--check", action="store_true",
                    help="load the config and the iCUE SDK, then exit without connecting")
    ap.add_argument("--stop", action="store_true", help="stop the running daemon, then exit")
    ap.add_argument("--restart", action="store_true",
                    help="have the running daemon restart on the current code and config "
                         "(keeps its admin rights), wait for it, then exit")
    ap.add_argument("--replace", action="store_true",
                    help="stop the running daemon first, then run")
    ap.add_argument("--open-editor", action="store_true",
                    help="start the daemon unless it is running, open the editor, then exit "
                         "(what the Start menu entry does)")
    ap.add_argument("--no-tray", action="store_true", help="no notification area icon")
    ap.add_argument("--autostart", choices=("on", "off"),
                    help="turn 'Start with Windows' on or off, then exit")
    ap.add_argument("--no-elevate", action="store_true",
                    help="do not prompt for elevation even if run_as_admin is set")
    ap.add_argument("--log-file", help="also log to this file (the installed exe always logs)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    launch_dir = os.getcwd()  # for a successor: relative paths in the arguments

    log_file = args.log_file or (app_paths.log_path() if app_paths.FROZEN else None)
    handlers: list[logging.Handler] = []
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=1,
                                            encoding="utf-8"))
    if sys.stderr:  # None under pythonw and in the windowed exe
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        handlers=handlers or [logging.NullHandler()],
    )
    # Windowed builds have no stderr: send uncaught thread errors to the log instead.
    threading.excepthook = lambda a: log.error(
        "Thread %s died", a.thread.name if a.thread else "?",
        exc_info=(a.exc_type, a.exc_value, a.exc_traceback))

    if args.autostart:
        try:
            autostart.Autostart().set(args.autostart == "on")
        except OSError as e:
            log.error("Start with Windows: %s", e)
            raise SystemExit(1) from e
        log.info("Start with Windows: %s", args.autostart)
        return

    try:
        path = Path(args.config) if args.config else app_paths.config_path()
        if args.stop:
            raise SystemExit(0 if stop_running(path) else 1)
        if args.restart:
            raise SystemExit(0 if restart_running(path) else 1)
        if args.open_editor:
            raise SystemExit(open_app(path))
        cfg = load_config(path)
    except (OSError, ValueError) as e:
        log.error("%s: %s", args.config or "config.json", e)
        raise SystemExit(1) from e

    if args.check:
        CueSdk()  # loads the SDK DLL; no connection is made
        log.info("Check passed: %s and the iCUE SDK load", path)
        return

    if args.demo:
        lights = Lights(cfg)
        lights.start()
        time.sleep(2)  # let the session connect
        run_demo(lights)
        lights.stop()
        return

    if cfg.get("run_as_admin") and not args.no_elevate and not is_elevated():
        if _relaunch_as_admin(sys.argv[1:], bool(args.verbose or sys.stderr)):
            return
        log.warning("Elevation was not granted; continuing without admin rights")

    if args.replace:
        stop_running(path)

    app = App(path, cfg)
    app.successor, app.successor_cwd = successor_command(sys.argv[1:]), launch_dir
    addr =(cfg.get("host", "127.0.0.1"), int(cfg.get("port", 47800)))
    try:
        server = Server(addr, make_handler(app))
    except OSError as e:
        log.error("Can't listen on %s:%d (%s). Is the daemon already running?", *addr, e)
        raise SystemExit(1) from e
    if app_paths.FROZEN:
        # Programs started by macros must not inherit the exe's DLL folder, and
        # must not keep the install folder busy as their working directory.
        ctypes.windll.kernel32.SetDllDirectoryW(None)
        os.chdir(Path.home())
    app.server = server
    app.start()
    if not args.no_tray:
        app.start_tray()
    log.info("Listening on http://%s:%d", *addr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.stop()
    if app.restart_requested:
        # A child gets this process's token: still elevated, no UAC prompt.
        log.info("Starting the successor: %s", subprocess.list2cmdline(app.successor))
        try:
            subprocess.Popen(app.successor, cwd=app.successor_cwd, close_fds=True,
                             creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        except OSError as e:
            log.error("Could not start the successor: %s", e)
            raise SystemExit(1) from e
    if app.lights.wedged:
        # A thread is still inside the SDK DLL: skip interpreter shutdown, which
        # would unload what that call is using.
        logging.shutdown()
        os._exit(0)


if __name__ == "__main__":
    main()
