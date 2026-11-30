"""G-key status lighting daemon.

Owns the lighting state of the keyboard's G-keys and renders it through the
iCUE SDK (v4) in *shared* mode, so every key we don't touch keeps the active
iCUE profile's lighting.

Clients (the VS Code extension, scripts, CI pollers, ...) drive it over a tiny
localhost HTTP API:

    POST /led    {"key": "G10", "state": "running"}            -> set one key
                 {"key": 10, "state": "failed", "color": [255, 0, 128]}
    POST /clear                                                -> all keys idle
    POST /arrange {"dry_run": false}                           -> tidy windows (arranger.py)
    POST /reload                                               -> re-read config.json
    POST /macro {"key": "G1"}                                  -> run a key's action
    GET  /state                                                -> current states
    GET  /health                                               -> session info

States: idle | running | success | failed | active  (see README.md)
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import queue
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

import arranger
import macros

log = logging.getLogger("gkeys")

HERE = Path(__file__).resolve().parent
STATES = ("idle", "running", "success", "failed", "active")
MAX_GKEY = 20  # SDK defines G1..G20; the original K95 RGB has 18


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
                     for n, k in cfg.get("keys", {}).items() if k.get("color")}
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
        rest = self.base.get(n)
        resting = (*rest, 255) if rest else (0, 0, 0, 0)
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
            if rest:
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

    def __call__(self, dry_run: bool = False) -> dict:
        if not self.lock.acquire(blocking=False):
            return {"error": "already arranging"}
        try:
            result = arranger.arrange(self.cfg, dry_run)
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
        self._reload_lock = threading.Lock()

    def start(self) -> None:
        self.lights.start()
        self.hotkeys.start()
        self.apply_hotkeys()
        threading.Thread(target=self._press_loop, name="presses", daemon=True).start()

    def _press_loop(self) -> None:
        while True:
            n = self.lights.presses.get()
            log.info("G%d pressed", n)
            # Only keys we took over: iCUE runs its own action for the rest.
            if n in self.lights._intercepted:
                threading.Thread(target=self.on_hotkey, args=(f"G{n}",), daemon=True).start()

    def stop(self) -> None:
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
            self.cfg = cfg
            self.lights.reconfigure(cfg)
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
                })
            self._send(404, {"error": "not found"})

        def do_POST(self):
            try:
                # A web page could POST here; browsers always add Origin, our clients don't.
                if self.path in ("/macro", "/reload", "/arrange") and self.headers.get("origin"):
                    return self._send(403, {"error": "not allowed from a browser"})
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/led":
                    lights.set_state(parse_key(body["key"]), body["state"], body.get("color"))
                    return self._send(200, {"ok": True})
                if self.path == "/reload":
                    return self._send(200, app.reload())
                if self.path == "/macro":
                    name = f"G{parse_key(body['key'])}"
                    if not app.run_macro(name, body.get("app")):
                        raise ValueError(f"{name} has no action here")
                    return self._send(200, {"ok": True})
                if self.path == "/arrange":
                    result = arrange(bool(body.get("dry_run")))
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


def run_demo(lights: Lights) -> None:
    """Walk every state across G1..G18 so you can eyeball the effects."""
    seq = ["running", "success", "failed", "active", "idle"]
    for step, state in enumerate(seq):
        for n in range(1, 19):
            lights.set_state(n, seq[(step + n // 6) % len(seq)])
        log.info("demo step %d/%d", step + 1, len(seq))
        time.sleep(4)
    lights.clear()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--demo", action="store_true", help="cycle all states on G1..G18 and exit")
    ap.add_argument("--log-file", help="also log to this file (useful with pythonw)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    handlers: list[logging.Handler] = []
    if args.log_file:
        handlers.append(logging.FileHandler(args.log_file, encoding="utf-8"))
    try:
        import sys
        if sys.stderr:  # None under pythonw
            handlers.append(logging.StreamHandler())
    except Exception:  # noqa: BLE001
        pass
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        handlers=handlers or [logging.NullHandler()],
    )

    path = Path(args.config)
    try:
        cfg = load_config(path)
    except (OSError, ValueError) as e:
        log.error("%s: %s", path, e)
        raise SystemExit(1) from e

    if args.demo:
        lights = Lights(cfg)
        lights.start()
        time.sleep(2)  # let the session connect
        run_demo(lights)
        lights.stop()
        return

    app = App(path, cfg)
    addr = (cfg.get("host", "127.0.0.1"), int(cfg.get("port", 47800)))
    server = ThreadingHTTPServer(addr, make_handler(app))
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
