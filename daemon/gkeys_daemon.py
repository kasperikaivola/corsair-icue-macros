"""G-key status lighting daemon.

Owns the lighting state of the keyboard's G-keys and renders it through the
iCUE SDK (v4) in *shared* mode, so every key we don't touch keeps the active
iCUE profile's lighting.

Clients (the VS Code extension, scripts, CI pollers, ...) drive it over a tiny
localhost HTTP API:

    POST /led    {"key": "G10", "state": "running"}            -> set one key
                 {"key": 10, "state": "failed", "color": [255, 0, 128]}
                 {"key": 10, "preview": [255, 0, 128]}    -> show a color for a few
                 {"key": 10, "preview": null}                seconds / stop showing it
    POST /clear                                                -> all keys idle
    POST /arrange {"dry_run": false}                           -> tidy windows (arranger.py)
    POST /reload                                               -> re-read config.json
    POST /macro {"key": "G1"}                                  -> run a key's action
    POST /quit                                                 -> shut the daemon down
    GET  /state                                                -> current states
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
import urllib.error
import urllib.request
from dataclasses import dataclass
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
import macros
import volume

log = logging.getLogger("gkeys")

STATES = ("idle", "running", "success", "failed", "active")
MAX_GKEY = 20  # SDK defines G1..G20; the original K95 RGB has 18
PREVIEW_S = 10.0  # a color preview ends by itself unless it is sent again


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
    since: float = 0.0
    color: tuple[int, int, int] | None = None  # per-request override


class Lights:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.sdk = CueSdk()
        self.lock = threading.Lock()
        self.keys: dict[int, KeyState] = {}
        self.base: dict[int, tuple[int, int, int]] = {}  # resting colors
        self.previews: dict[int, tuple[tuple[int, ...], float]] = {}  # color, expiry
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

    # ---- SDK session -----------------------------------------------------

    def start(self) -> None:
        err = self.sdk.connect(self._on_session_state)
        if err != CorsairError.CE_Success:
            log.error("CorsairConnect failed: %s", err)
        threading.Thread(target=self._render_loop, name="render", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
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
            self._needs_init.set()
        else:
            self.device_id = None
            self.macro_keys = False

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
            log.warning("No keyboard found (err=%s)", err)
            return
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
        self._touched |= self.base.keys()

    def reconfigure(self, cfg: dict) -> None:
        with self.lock:
            self.cfg = cfg
            self._apply_base(cfg)
        self._needs_apply.set()

    def set_state(self, n: int, state: str, color=None) -> None:
        if state not in STATES:
            raise ValueError(f"unknown state {state!r}; expected one of {STATES}")
        with self.lock:
            self.keys[n] = KeyState(
                state, time.monotonic(), tuple(color) if color else None
            )
        log.info("G%d -> %s", n, state)

    def set_preview(self, n: int, color) -> None:
        """Show `color` on a key over whatever it is doing; None ends it. The key's
        state carries on underneath."""
        with self.lock:
            if color is None:
                self.previews.pop(n, None)
            else:
                self.previews[n] = (tuple(color), time.monotonic() + PREVIEW_S)
            self._touched.add(n)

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

    def snapshot(self) -> dict:
        with self.lock:
            return {f"G{n}": k.state for n, k in sorted(self.keys.items())}

    # ---- rendering -------------------------------------------------------

    def _color_for(self, n: int, ks: KeyState, now: float):
        """Return (r, g, b, a) for a key. a=0 hands the key back to iCUE."""
        if preview := self.previews.get(n):
            if now < preview[1]:
                return (*preview[0], 255)
            del self.previews[n]
        rest = self.base.get(n)
        resting = (*rest, 255) if rest is not None else (0, 0, 0, 0)
        c = self.cfg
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
        idle = KeyState()
        while not self._stop.is_set():
            frame = 1 / float(self.cfg.get("fps", 30))
            start = time.monotonic()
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

            if self.device_id:
                with self.lock:
                    leds = []
                    self._touched |= self.keys.keys()
                    for n in sorted(self._touched):
                        if self.available and n not in self.available:
                            continue
                        r, g, b, a = self._color_for(n, self.keys.get(n, idle), start)
                        leds.append(CorsairLedColor(id=gkey_luid(n), r=r, g=g, b=b, a=a))
                if leds:
                    err = self.sdk.set_led_colors(self.device_id, leds)
                    if err != CorsairError.CE_Success:
                        log.debug("set_led_colors: %s", err)

            self._stop.wait(max(0.0, frame - (time.monotonic() - start)))


# ---- window arranging ----------------------------------------------------


class Arrange:
    """Runs arranger.arrange() one at a time and flashes the configured G-key."""

    def __init__(self, cfg: dict, lights: Lights):
        self.cfg, self.lights = cfg, lights
        self.lock = threading.Lock()

    def __call__(self, dry_run: bool = False, preset: str | None = None) -> dict:
        if not self.lock.acquire(blocking=False):
            return {"error": "already arranging"}
        try:
            result = arranger.arrange(self.cfg, dry_run, preset=preset)
        except Exception as e:  # noqa: BLE001 - e.g. FancyZones files missing
            log.exception("arrange failed")
            result = {"error": str(e)}
        finally:
            self.lock.release()
        led = self.cfg.get("led_key")
        if led and not dry_run:
            self.lights.flash(led, "failed" if "error" in result else "success")
        return result


# ---- macros and config ---------------------------------------------------


class App:
    """Ties config, lights, arranger and macros together."""

    def __init__(self, path: Path, cfg: dict):
        self.path, self.cfg = path, cfg
        self.lights = Lights(cfg)
        self.arrange = Arrange(cfg.get("arrange", {}), self.lights)
        self.hotkeys = macros.Hotkeys(self.on_hotkey)
        self.wheel = volume.VolumeWheel()
        self._reload_lock = threading.Lock()

    def start(self) -> None:
        self.lights.start()
        self.hotkeys.start()
        self.apply_hotkeys()
        self.wheel.start(self.cfg.get("volume_wheel"))
        threading.Thread(target=self._press_loop, name="presses", daemon=True).start()

    def _press_loop(self) -> None:
        while True:
            n = self.lights.presses.get()
            log.info("G%d pressed", n)
            # Only keys we took over: iCUE runs its own action for the rest.
            if n in self.lights._intercepted:
                threading.Thread(target=self.on_hotkey, args=(f"G{n}",), daemon=True).start()

    def stop(self) -> None:
        self.wheel.stop()
        self.hotkeys.stop()
        self.lights.stop()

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
            warnings += self.apply_hotkeys()
            log.info("Config reloaded")
            return {"ok": True, "warnings": warnings}

    def run_macro(self, name: str, app: str | None) -> bool:
        action = macros.action_for(self.cfg.get("keys", {}).get(name, {}), app)
        if action.get("type", "none") == "none":
            return False
        log.info("%s: running %s (app: %s)", name, action["type"], app)
        macros.run_action(action, self.arrange)
        return True

    def on_hotkey(self, name: str) -> None:
        try:
            if name == "arrange":
                self.arrange()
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
            if self.path == "/health":
                return self._send(200, {
                    "session": int(lights.session_state),
                    "connected": lights.device_id is not None,
                    "device": lights.device_model,
                    "gkeys": sorted(lights.available),
                    "macro_keys": lights.macro_keys,
                    "volume_wheel": app.wheel.active,
                    "elevated": is_elevated(),
                })
            self._send(404, {"error": "not found"})

        def do_POST(self):
            try:
                # A web page could POST here; browsers always add Origin, our clients don't.
                guarded = ("/macro", "/reload", "/arrange", "/quit")
                if self.path in guarded and self.headers.get("origin"):
                    return self._send(403, {"error": "not allowed from a browser"})
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/quit":
                    log.info("Quit requested")
                    self._send(200, {"ok": True})
                    self.server.shutdown()  # fine here: not the serve_forever thread
                    return None
                if self.path == "/led":
                    n = parse_key(body["key"])
                    if "preview" in body:
                        color = body["preview"]
                        if color is not None and not macros.is_color(color):
                            raise ValueError("preview must be [r, g, b] or null")
                        lights.set_preview(n, color)
                    else:
                        lights.set_state(n, body["state"], body.get("color"))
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
                    result = arrange(bool(body.get("dry_run")), preset=preset or None)
                    return self._send(500 if "error" in result else 200, result)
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


def stop_running(config: Path) -> bool:
    """Ask the daemon on the configured port to quit and wait for it. True if none
    is left listening."""
    host, port = "127.0.0.1", 47800
    try:
        cfg = json.loads(config.read_text(encoding="utf-8"))
        host, port = cfg.get("host", host), int(cfg.get("port", port))
    except (OSError, ValueError, AttributeError, TypeError):
        pass  # an unreadable config must not keep the daemon from being stopped
    if host == "0.0.0.0":
        host = "127.0.0.1"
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


def run_demo(lights: Lights) -> None:
    """Walk every state across G1..G18 so you can eyeball the effects."""
    seq = ["running", "success", "failed", "active", "idle"]
    for step, state in enumerate(seq):
        for n in range(1, 19):
            lights.set_state(n, seq[(step + n // 6) % len(seq)])
        log.info("demo step %d/%d", step + 1, len(seq))
        time.sleep(4)
    lights.clear()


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
    ap.add_argument("--replace", action="store_true",
                    help="stop the running daemon first, then run")
    ap.add_argument("--autostart", choices=("on", "off"),
                    help="turn 'Start with Windows' on or off, then exit")
    ap.add_argument("--no-elevate", action="store_true",
                    help="do not prompt for elevation even if run_as_admin is set")
    ap.add_argument("--log-file", help="also log to this file (the installed exe always logs)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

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
    addr = (cfg.get("host", "127.0.0.1"), int(cfg.get("port", 47800)))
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
    app.start()
    log.info("Listening on http://%s:%d", *addr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.stop()


if __name__ == "__main__":
    main()
