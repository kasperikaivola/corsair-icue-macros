"""Tests for the daemon's preview, reload and snap behaviour (no keyboard connection).

Run from this folder:  .venv\\Scripts\\python -m unittest test_daemon
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import gkeys_daemon as daemon
import macros

CONFIG = {
    "colors": {"running": [0, 120, 255], "success": [0, 255, 60], "failed": [255, 0, 0],
               "active": [0, 220, 200]},
    "fps": 30, "breathing_period_s": 1.6, "breathing_min": 0.15, "success_hold_s": 10,
    "failed_hold_s": 0, "fade_s": 1.5,
    "keys": {"G1": {"color": [10, 20, 30]}},
    "volume_wheel": {"enabled": False, "port": "none", "mode": "absolute"},
}


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.lights = daemon.Lights(CONFIG)

    def color(self, n, now):
        return self.lights._color_for(n, self.lights.keys.get(n, daemon.KeyState()), now)

    def test_preview_covers_the_state_then_gives_it_back(self):
        self.lights.set_state(1, "failed")
        self.lights.set_preview(1, [1, 2, 3])
        now = daemon.time.monotonic()
        self.assertEqual(self.color(1, now), (1, 2, 3, 255))
        self.lights.set_preview(1, None)
        self.assertEqual(self.color(1, now), (255, 0, 0, 255))

    def test_preview_ends_by_itself(self):
        self.lights.set_preview(1, [1, 2, 3])
        later = daemon.time.monotonic() + daemon.PREVIEW_S + 1
        self.assertEqual(self.color(1, later), (10, 20, 30, 255))
        self.assertEqual(self.lights.previews, {})

    def test_a_key_without_a_color_is_handed_back(self):
        self.lights.set_preview(2, [1, 2, 3])
        self.lights.set_preview(2, None)
        self.assertIn(2, self.lights._touched)  # still sent once more, with alpha 0
        self.assertEqual(self.color(2, daemon.time.monotonic()), (0, 0, 0, 0))

    def test_zero_color_is_rgb_off_not_handed_back(self):
        cfg = dict(CONFIG, keys={"G1": {"color": [0, 0, 0]}})
        lights = daemon.Lights(cfg)
        self.assertIn(1, lights._touched)
        self.assertEqual(lights._color_for(1, daemon.KeyState(), daemon.time.monotonic()),
                         (0, 0, 0, 255))

    def test_over_http(self):
        app = mock.Mock()
        app.lights = self.lights
        server = daemon.Server(("127.0.0.1", 0), daemon.make_handler(app))
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def post(body) -> int:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/led",
                data=json.dumps(body).encode(), method="POST")
            try:
                with opener.open(request, timeout=5) as reply:
                    return reply.status
            except urllib.error.HTTPError as e:
                e.close()
                return e.code

        self.assertEqual(post({"key": "G4", "preview": [9, 8, 7]}), 200)
        self.assertEqual(self.lights.previews[4][0], (9, 8, 7))
        self.assertEqual(self.lights.snapshot(), {})  # a preview is not a state
        for bad in ([1, 2], [1, 2, 300], "red"):
            self.assertEqual(post({"key": "G4", "preview": bad}), 400, bad)
        self.assertEqual(post({"key": "G4", "preview": None}), 200)
        self.assertEqual(self.lights.previews, {})


class WindowTests(unittest.TestCase):
    """What the keys show follows the window in front."""

    A, B, BROWSER = 100, 200, 300  # window handles

    def setUp(self):
        keys = {
            "G10": {"color": [9, 9, 9], "apps": {"Code.exe": {"type": "keys", "keys": "f5"}}},
            "G16": {"color": [7, 7, 7], "action": {"type": "snap", "direction": "left"},
                    "apps": {"Code.exe": {"type": "keys", "keys": "f1"}}},
        }
        self.lights = daemon.Lights(dict(CONFIG, keys=keys))
        self.front = (0, "")
        self.lights._front_window = lambda: self.front

    def focus(self, hwnd, program="code.exe"):
        self.front = (hwnd, program)
        self.lights._watch_foreground()

    def color(self, n, later=0.0):
        return self.lights._color_for(n, self.lights._state(n), daemon.time.monotonic() + later)

    def two_windows(self):
        self.focus(self.A)
        self.lights.report("a", "Code.exe", {10: True}, focused=True, gained=True)
        self.focus(self.B)
        self.lights.report("b", "Code.exe", {10: False}, focused=True, gained=True)

    def test_a_key_for_one_program_is_dark_in_others(self):
        self.focus(self.A)
        self.assertEqual(self.color(10), (9, 9, 9, 255))  # no report yet
        self.focus(self.BROWSER, "firefox.exe")
        self.assertEqual(self.color(10), (0, 0, 0, 255))
        self.assertEqual(self.color(16), (7, 7, 7, 255))  # works anywhere

    def test_a_key_that_needs_a_report_is_off_in_a_silent_window(self):
        keys = {"G10": {"color": [9, 9, 9], "needs_report": True,
                        "apps": {"Code.exe": {"type": "keys", "keys": "f5"}}}}
        self.lights.reconfigure(dict(CONFIG, keys=keys))
        self.focus(self.A)
        self.assertEqual(self.color(10), (0, 0, 0, 255))  # e.g. not reloaded yet
        self.lights.report("a", "Code.exe", {}, focused=True, gained=True)
        self.assertEqual(self.color(10), (0, 0, 0, 255))  # reported, not this key
        self.lights.report("a", "Code.exe", {10: True}, focused=True)
        self.assertEqual(self.color(10), (9, 9, 9, 255))
        self.focus(self.B)
        self.assertEqual(self.color(10), (0, 0, 0, 255))
        self.lights.set_state(10, "failed")  # states still show
        self.assertEqual(self.color(10), (255, 0, 0, 255))

    def test_needs_report_must_be_true_or_false(self):
        bad = dict(CONFIG, keys={"G10": {"needs_report": "yes"}})
        self.assertIn("G10: needs_report must be true or false", macros.validate_config(bad))

    def test_usable_keys_follow_the_focused_window_at_once(self):
        self.two_windows()
        self.assertEqual(self.color(10), (0, 0, 0, 255))
        self.focus(self.A)  # no new report needed
        self.assertEqual(self.color(10), (9, 9, 9, 255))
        self.focus(self.B)
        self.assertEqual(self.color(10), (0, 0, 0, 255))

    def test_a_window_that_never_reported_borrows_nothing(self):
        self.two_windows()
        self.lights.set_state(10, "failed", window="b")
        self.focus(400)
        self.assertEqual(self.color(10), (9, 9, 9, 255))

    def test_states_belong_to_their_window(self):
        self.two_windows()
        self.lights.set_state(10, "failed", window="a")
        self.assertEqual(self.color(10), (0, 0, 0, 255))  # B is in front
        self.focus(self.A)
        self.assertEqual(self.color(10), (255, 0, 0, 255))
        self.lights.set_state(10, "active", window="b")
        self.assertEqual(self.color(10), (255, 0, 0, 255))
        self.focus(self.B)
        self.assertEqual(self.color(10), (0, 220, 200, 255))
        self.focus(self.BROWSER, "firefox.exe")
        self.assertEqual(self.color(10), (0, 0, 0, 255))
        self.lights.set_state(10, "idle", window="b")
        self.focus(self.B)
        self.assertEqual(self.color(10), (0, 0, 0, 255))

    def test_a_success_waits_to_be_seen_before_fading(self):
        self.two_windows()
        self.lights.set_state(10, "success", window="a")
        self.focus(self.A)
        self.assertEqual(self.color(10, later=60), (0, 255, 60, 255))
        self.assertEqual(self.color(10, later=80), (9, 9, 9, 255))
        self.assertEqual(self.color(10, later=81), (9, 9, 9, 255))

    def test_a_state_without_a_window_shows_everywhere(self):
        self.two_windows()
        self.lights.set_state(16, "failed")
        for hwnd in (self.A, self.B):
            self.focus(hwnd)
            self.assertEqual(self.color(16), (255, 0, 0, 255))
        self.lights.set_state(16, "active", window="b")
        self.assertEqual(self.color(16), (0, 220, 200, 255))  # its own comes first
        self.lights.clear()
        self.assertEqual(self.color(16), (7, 7, 7, 255))

    def test_a_late_repeat_cannot_take_over_another_window(self):
        self.two_windows()
        # window a's report arrives after the user has switched to b
        self.lights.report("a", "Code.exe", {10: True}, focused=True)
        self.assertEqual(self.lights.bound, {self.A: "a", self.B: "b"})

    def test_getting_focus_corrects_a_wrong_match(self):
        self.focus(self.B)
        self.lights.report("a", "Code.exe", {10: True}, focused=True)  # claimed unknown B
        self.lights.report("b", "Code.exe", {10: False}, focused=True, gained=True)
        self.assertEqual(self.lights.bound, {self.B: "b"})

    def test_only_the_right_program_and_a_focused_window_are_matched(self):
        self.focus(self.BROWSER, "firefox.exe")
        self.lights.report("a", "Code.exe", {10: True}, focused=True, gained=True)
        self.focus(self.A)
        self.lights.report("b", "Code.exe", {10: True})
        self.assertEqual(self.lights.bound, {})

    def test_a_closed_window_is_forgotten(self):
        self.two_windows()
        self.lights.set_state(10, "failed", window="b")
        self.lights.drop_window("b")
        self.assertEqual(self.lights.bound, {self.A: "a"})
        self.assertEqual(self.color(10), (9, 9, 9, 255))

    def test_preview_covers_a_window_state(self):
        self.two_windows()
        self.lights.set_state(10, "failed", window="b")
        self.lights.set_preview(10, [1, 2, 3])
        self.assertEqual(self.color(10), (1, 2, 3, 255))

    def test_over_http(self):
        app = mock.Mock()
        app.lights = self.lights
        server = daemon.Server(("127.0.0.1", 0), daemon.make_handler(app))
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        url = f"http://127.0.0.1:{server.server_address[1]}"

        def post(path, body) -> int:
            request = urllib.request.Request(url + path, data=json.dumps(body).encode(),
                                             method="POST")
            try:
                with opener.open(request, timeout=5) as reply:
                    return reply.status
            except urllib.error.HTTPError as e:
                e.close()
                return e.code

        self.focus(self.A)
        good = {"id": "a", "app": "Code.exe", "keys": {"G10": False}}
        self.assertEqual(post("/context", dict(good, focused=True, gained=True)), 200)
        self.assertEqual(post("/led", {"key": "G16", "state": "active", "window": "a"}), 200)
        with opener.open(url + "/context", timeout=5) as reply:
            got = json.load(reply)
        self.assertEqual(got["front"], "a")
        self.assertEqual(got["windows"]["a"], {"app": "code.exe", "keys": {"G10": False},
                                               "states": {"G16": "active"}})
        self.assertEqual(got["dark"], ["G10"])
        self.assertEqual(self.lights.snapshot(), {})  # not a state for all windows
        for bad in ({"id": ""}, {"app": 3}, {"keys": [1]}, {"keys": {"G10": 1}},
                    {"keys": {"G99": True}}):
            self.assertEqual(post("/context", dict(good, **bad)), 400, bad)
        for bad in ("", 3):
            body = {"key": "G1", "state": "idle", "window": bad}
            self.assertEqual(post("/led", body), 400, bad)
        self.assertEqual(post("/context", {"id": "a", "keys": None}), 200)
        self.assertEqual(self.lights.windows, {})


class ReloadTests(unittest.TestCase):
    """The editor saves often, so a reload must not disturb what didn't change."""

    def setUp(self):
        folder = Path(tempfile.mkdtemp(prefix="gk reload "))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.path = folder / "config.json"
        self.write(CONFIG)
        self.app = daemon.App(self.path, daemon.load_config(self.path))
        self.app.wheel = mock.Mock()
        self.app.hotkeys = mock.Mock()
        self.app.hotkeys.set.return_value = []

    def write(self, config):
        self.path.write_text(json.dumps(config), encoding="utf-8")

    def test_volume_wheel_is_only_reset_when_its_settings_change(self):
        self.write(dict(CONFIG, fps=60))
        self.app.reload()
        self.app.wheel.configure.assert_not_called()
        wheel = dict(CONFIG["volume_wheel"], port="other")
        self.write(dict(CONFIG, volume_wheel=wheel))
        self.app.reload()
        self.app.wheel.configure.assert_called_once_with(wheel)


class WindowEventTests(unittest.TestCase):
    """Window events: what is learned, what is placed (no hooks, no real windows)."""

    def setUp(self):
        folder = Path(tempfile.mkdtemp(prefix="gk events "))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.path = folder / "config.json"
        self.path.write_text(json.dumps(CONFIG), encoding="utf-8")
        self.app = daemon.App(self.path, daemon.load_config(self.path))
        self.app.displays.stable = mock.Mock(return_value=True)
        self.win = mock.Mock(process="code.exe")
        self.app.arrange.place_of = mock.Mock(return_value=(self.win, ("A", "{a}", (0,))))
        self.app.arrange.place_new = mock.Mock()
        self.addCleanup(daemon.arranger.OWN_MOVES.clear)

    def moved(self, hwnd=5, front=5):
        with mock.patch.object(daemon.arranger.user32, "GetForegroundWindow", return_value=front), \
             mock.patch.object(daemon, "_get_ancestor", return_value=front):
            self.app._on_moved(hwnd)

    def test_learns_the_users_move_of_the_front_window(self):
        self.moved()
        self.assertIsNotNone(self.app.memory.user_moved(5))
        self.assertEqual(self.app.memory._homes[5], ("code.exe", ("A", "{a}", (0,))))
        self.assertTrue(self.path.with_name("window-memory.json").exists())

    def test_ignores_background_windows_our_moves_and_monitor_changes(self):
        self.moved(hwnd=5, front=6)
        daemon.arranger.OWN_MOVES[5] = daemon.time.monotonic()
        self.moved()
        daemon.arranger.OWN_MOVES.clear()
        self.app.displays.stable.return_value = False
        self.moved()
        self.app.cfg = dict(CONFIG, arrange={"learn": False})
        self.app.displays.stable.return_value = True
        self.moved()
        self.assertIsNone(self.app.memory.user_moved(5))

    def test_new_windows_are_placed_unless_switched_off(self):
        self.app._on_new(7)
        self.app.arrange.place_new.assert_called_once_with(7)
        self.app.cfg = dict(CONFIG, arrange={"place_new": False})
        self.app._on_new(8)
        self.app.arrange.place_new.assert_called_once()

    def test_restore_follows_config(self):
        self.assertTrue(self.app.displays.enabled)
        self.path.write_text(json.dumps(dict(CONFIG, arrange={"restore_displays": False})),
                             encoding="utf-8")
        self.app.wheel, self.app.hotkeys = mock.Mock(), mock.Mock()
        self.app.hotkeys.set.return_value = []
        self.app.reload()
        self.assertFalse(self.app.displays.enabled)

    def test_switches_must_be_booleans(self):
        problems = macros.validate_config(dict(CONFIG, arrange={
            "learn": 1, "place_new": "no", "restore_displays": None,
            "rules": [{"process": "x.exe", "place_new": 0}]}))
        self.assertEqual(len(problems), 4, problems)


class TrayTests(unittest.TestCase):
    """The notification area icon's commands (no icon is shown)."""

    def setUp(self):
        folder = Path(tempfile.mkdtemp(prefix="gk tray "))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.path = folder / "config.json"
        self.path.write_text(json.dumps(CONFIG), encoding="utf-8")
        self.app = daemon.App(self.path, daemon.load_config(self.path))
        self.app.server = mock.Mock()

    def test_click_opens_and_menu_commands_run(self):
        import tray
        done = threading.Event()
        calls = []
        t = tray.Tray(None, on_open=lambda: (calls.append("open"), done.set()),
                      on_restart=None, on_quit=None)
        t._wndproc(None, tray.WM_TRAY, 0, tray.NIN_SELECT | (1 << 16))
        self.assertTrue(done.wait(2))
        self.assertEqual(calls, ["open"])
        t._run_command(99)  # unknown: nothing

    def test_quit_stops_the_server(self):
        self.app.quit()
        self.app.server.shutdown.assert_called_once()
        self.assertFalse(self.app.restart_requested)

    def test_restart_only_when_the_new_code_passes_its_check(self):
        with mock.patch.object(self.app, "check_successor", side_effect=RuntimeError("broken")), \
             mock.patch.object(daemon, "_message_box") as box:
            self.app.restart_from_tray()
        box.assert_called_once()
        self.app.server.shutdown.assert_not_called()
        with mock.patch.object(self.app, "check_successor"):
            self.app.restart_from_tray()
        self.assertTrue(self.app.restart_requested)
        self.app.server.shutdown.assert_called_once()

    def test_status_text(self):
        self.assertIn("Waiting for iCUE", self.app.tray_status())
        self.app.lights.device_id, self.app.lights.device_model = "x", "K95 RGB"
        self.app.lights.macro_keys = True
        self.assertTrue(self.app.tray_status().startswith("K95 RGB connected"))

    def test_open_app_starts_the_daemon_only_when_none_answers(self):
        with mock.patch.object(daemon, "daemon_answers", return_value=False), \
             mock.patch.object(daemon.launcher, "start_detached") as start, \
             mock.patch.object(daemon.launcher, "open_editor") as editor:
            daemon.open_app(self.path)
        self.assertIn(str(self.path), start.call_args[0][0])
        editor.assert_called_once_with(self.path)
        with mock.patch.object(daemon, "daemon_answers", return_value=True), \
             mock.patch.object(daemon.launcher, "start_detached") as start, \
             mock.patch.object(daemon.launcher, "open_editor"):
            daemon.open_app(self.path)
        start.assert_not_called()

    def test_open_editor_focuses_an_open_one(self):
        import launcher
        with mock.patch.object(launcher, "editor_windows", return_value=[42]), \
             mock.patch.object(launcher, "focus") as focus, \
             mock.patch.object(launcher, "start_detached") as start:
            self.assertEqual(launcher.open_editor(self.path), "focused")
        focus.assert_called_once_with(42)
        start.assert_not_called()


class SnapTests(unittest.TestCase):
    def test_types_the_windows_snap_shortcut(self):
        for direction in macros.SNAP_DIRECTIONS:
            with mock.patch.object(macros, "send_combo") as send:
                macros.run_action({"type": "snap", "direction": direction}, None)
            send.assert_called_once_with(f"win+{direction}")
            pressed = [vk for vk, up in macros.combo_events(f"win+{direction}") if not up]
            self.assertEqual(pressed[0], 0x5B)  # Win goes down first

    def test_a_key_cannot_snap_with_its_own_trigger(self):
        config = dict(CONFIG, keys={"G2": {"trigger": "win+up",
                                           "action": {"type": "snap", "direction": "up"}}})
        self.assertIn("G2: would send its own trigger", macros.validate_config(config))

    def test_combo_events_use_left_modifier_vks_for_hooks(self):
        pressed = [vk for vk, up in macros.combo_events("ctrl+alt+shift+win+c") if not up]
        self.assertEqual(pressed, [0xA2, 0xA4, 0xA0, 0x5B, 0x43])


class PowerToysTests(unittest.TestCase):
    def test_event_tool_opens_sets_and_closes_handle(self):
        with mock.patch.object(macros._kernel32, "OpenEventW", return_value=42) as open_ev, \
             mock.patch.object(macros._kernel32, "SetEvent", return_value=1) as set_ev, \
             mock.patch.object(macros._kernel32, "CloseHandle", return_value=1) as close_ev:
            macros.run_action({"type": "powertoys", "tool": "color_picker"}, None)
        open_ev.assert_called_once()
        set_ev.assert_called_once_with(42)
        close_ev.assert_called_once_with(42)

    def test_missing_event_raises_readable_error(self):
        with mock.patch.object(macros._kernel32, "OpenEventW", return_value=0):
            with self.assertRaises(RuntimeError) as cm:
                macros.run_action({"type": "powertoys", "tool": "color_picker"}, None)
        self.assertIn("Color Picker", str(cm.exception))

    def test_uri_tool_opens_protocol(self):
        with mock.patch.object(macros.os, "startfile") as start:
            macros.run_action({"type": "powertoys", "tool": "command_palette"}, None)
        start.assert_called_once_with("x-cmdpal://")


class RestartTests(unittest.TestCase):
    def serve(self, app):
        server = daemon.Server(("127.0.0.1", 0), daemon.make_handler(app))
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        return server, thread

    def post(self, server, headers=None) -> tuple[int, dict]:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}/restart", data=b"{}",
            method="POST", headers=headers or {})
        try:
            with opener.open(request, timeout=5) as reply:
                return reply.status, json.loads(reply.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_failed_check_keeps_the_daemon_running(self):
        app = mock.Mock(restart_requested=False)
        app.check_successor.side_effect = RuntimeError("the new code fails its check")
        server, thread = self.serve(app)
        self.addCleanup(server.shutdown)
        with self.assertLogs("gkeys", "ERROR"):  # expected: keep it out of the output
            code, body = self.post(server)
        self.assertEqual(code, 500)
        self.assertIn("fails its check", body["error"])
        self.assertFalse(app.restart_requested)
        self.assertTrue(thread.is_alive())

    def test_passed_check_stops_the_server_for_the_successor(self):
        app = mock.Mock(restart_requested=False)
        server, thread = self.serve(app)
        code, body = self.post(server)
        self.assertEqual((code, body["pid"]), (200, daemon.os.getpid()))
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(app.restart_requested)

    def test_browsers_may_not_restart(self):
        app = mock.Mock(restart_requested=False)
        server, _ = self.serve(app)
        self.addCleanup(server.shutdown)
        self.assertEqual(self.post(server, {"Origin": "http://evil.example"})[0], 403)
        app.check_successor.assert_not_called()

    def test_successor_command(self):
        cmd = daemon.successor_command(["--log-file", "x.log", "--replace", "--no-elevate", "-v"])
        self.assertEqual(cmd[0], daemon.sys.executable)
        self.assertTrue(cmd[1].endswith("gkeys_daemon.py"))
        self.assertEqual(cmd[2:], ["--log-file", "x.log", "-v", "--replace", "--no-elevate"])

    def test_check_runs_the_code_on_disk(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        broken = tmp / "broken.py"
        broken.write_text("def oops(:\n", encoding="utf-8")
        app = daemon.App.__new__(daemon.App)
        app.successor, app.successor_cwd = [daemon.sys.executable, str(broken)], str(tmp)
        with self.assertRaisesRegex(RuntimeError, "SyntaxError"):
            app.check_successor()
        broken.write_text("import sys\nassert sys.argv[1:] == ['--check']\n", encoding="utf-8")
        app.check_successor()


class ArrangePresetTests(unittest.TestCase):
    def test_run_action_passes_preset(self):
        arrange = mock.Mock(return_value={"windows": 1, "moves": 0})
        macros.run_action({"type": "arrange"}, arrange)
        arrange.assert_called_once_with()
        arrange.reset_mock()
        macros.run_action({"type": "arrange", "preset": "Layout 2"}, arrange)
        arrange.assert_called_once_with(preset="Layout 2")

    def test_validate_presets_and_action_references(self):
        cfg = dict(CONFIG,
                   keys={"G2": {"action": {"type": "arrange", "preset": "Focus"}}},
                   arrange={"presets": {"Focus": {"slots": {"DEL4080": {"{a}": {"0": "a.exe"}}}}}})
        self.assertEqual(macros.validate_config(cfg), [])

        bad_ref = dict(CONFIG, keys={"G2": {"action": {"type": "arrange", "preset": "Nope"}}})
        self.assertTrue(any("unknown layout preset" in p for p in macros.validate_config(bad_ref)))

        bad_reserved = dict(CONFIG, arrange={"presets": {"default": {}}})
        self.assertTrue(any("reserved" in p for p in macros.validate_config(bad_reserved)))

        bad_slot = dict(CONFIG, arrange={"presets": {"Focus": {"slots": {"DEL4080": {"{a}": {"x": "a.exe"}}}}}})
        self.assertTrue(any("arrange.presets.Focus.slots" in p for p in macros.validate_config(bad_slot)))

        renamed = dict(CONFIG,
                       keys={"G2": {"action": {"type": "arrange", "preset": "Main"}}},
                       arrange={"default_name": "Main",
                                "presets": {"Default": {"slots": {"DEL4080": {"{a}": {"0": "a.exe"}}}}}})
        self.assertEqual(macros.validate_config(renamed), [])

        bad_dup = dict(CONFIG, arrange={"default_name": "Main", "presets": {"main": {}}})
        self.assertTrue(any("reserved" in p for p in macros.validate_config(bad_dup)))

        bad_dn = dict(CONFIG, arrange={"default_name": "  "})
        self.assertTrue(any("default_name" in p for p in macros.validate_config(bad_dn)))

    def test_http_arrange_forwards_preset(self):
        app = mock.Mock()
        app.lights = daemon.Lights(CONFIG)
        app.arrange = mock.Mock(return_value={"windows": 2, "moves": 1, "overlapping": 0})
        server = daemon.Server(("127.0.0.1", 0), daemon.make_handler(app))
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}/arrange",
            data=json.dumps({"dry_run": True, "preset": "Focus"}).encode(),
            method="POST",
        )
        with opener.open(req, timeout=5) as reply:
            self.assertEqual(reply.status, 200)
        app.arrange.assert_called_once_with(True, preset="Focus")

    def test_repeat_arrange_gkey_cycles_until_another_key_or_reload(self):
        folder = Path(tempfile.mkdtemp(prefix="gk cycle "))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        path = folder / "config.json"
        cfg = dict(
            CONFIG,
            keys={
                "G1": {"action": {"type": "arrange", "preset": "Vibecoding"}},
                "G2": {"action": {"type": "arrange", "preset": "Web"}},
                "G16": {"action": {"type": "snap", "direction": "left"}},
            },
            arrange={
                "presets": {
                    "Vibecoding": {"slots": {}},
                    "Web": {"slots": {}},
                }
            },
        )
        path.write_text(json.dumps(cfg), encoding="utf-8")
        app = daemon.App(path, cfg)
        app.wheel = mock.Mock()
        app.hotkeys = mock.Mock()
        app.hotkeys.set.return_value = []
        calls = []
        app.arrange = mock.Mock(
            side_effect=lambda dry_run=False, preset=None, cycle=False, keep_active=False: (
                calls.append((preset, cycle)) or {"windows": 2, "moves": 0}
            )
        )

        # Same key: first press tidies, subsequent presses cycle
        app.run_macro("G1", None)
        app.run_macro("G1", None)
        app.run_macro("G1", None)
        # Switching to G2 starts fresh on Web, then cycles on repeat
        app.run_macro("G2", None)
        app.run_macro("G2", None)
        # Any other G-key resets the cycle streak
        with mock.patch.object(macros, "send_combo"):
            app.run_macro("G16", None)
        app.run_macro("G2", None)
        # Reload also resets the cycle streak
        app.reload()
        app.run_macro("G2", None)

        self.assertEqual(
            calls,
            [
                ("Vibecoding", False),
                ("Vibecoding", True),
                ("Vibecoding", True),
                ("Web", False),
                ("Web", True),
                ("Web", False),
                ("Web", False),
            ],
        )

    def test_repeat_arrange_press_cycles_only_soon_after_the_last(self):
        cfg = dict(CONFIG, keys={"G1": {"action": {"type": "arrange"}}},
                   arrange={"cycle_window_s": 10})
        app = daemon.App(Path("unused.json"), cfg)
        calls = []
        app.arrange = mock.Mock(side_effect=lambda dry_run=False, preset=None, cycle=False, keep_active=False: (
            calls.append(cycle) or {"windows": 2, "moves": 0}))
        now = [1000.0]
        with mock.patch.object(daemon.time, "monotonic", side_effect=lambda: now[0]):
            for gap in (0, 5, 9, 11, 3):  # seconds since the previous press
                now[0] += gap
                app.run_macro("G1", None)
        self.assertEqual(calls, [False, True, True, False, True])
        self.assertEqual(daemon.arrange_cycle_window({}), daemon.CYCLE_WINDOW_S)

    def test_arrange_key_passes_keep_active_on_top(self):
        cfg = dict(CONFIG, keys={"G1": {"action": {"type": "arrange", "keep_active_on_top": True}},
                                 "G2": {"action": {"type": "arrange"}}})
        app = daemon.App(Path("unused.json"), cfg)
        calls = []
        app.arrange = mock.Mock(side_effect=lambda dry_run=False, preset=None, cycle=False,
                                keep_active=False: calls.append(keep_active) or {"windows": 0})
        app.run_macro("G1", None)
        app.run_macro("G2", None)
        self.assertEqual(calls, [True, False])
        self.assertIsNone(macros._action_problem({"type": "arrange", "keep_active_on_top": False}))
        self.assertIsNotNone(macros._action_problem({"type": "arrange", "keep_active_on_top": 1}))


class FakeSdk:
    """Just enough of CueSdk for the session and render loop. `get_devices` can be
    made to block until the session ends, as the real one does after sleep."""

    OK = daemon.CorsairError.CE_Success

    def __init__(self, keyboards_after=0, hang_once=False, hang_always=False):
        self.keyboards_after = keyboards_after  # calls that return no devices first
        self.hang = threading.Event() if hang_once else None
        self.hang_always = hang_always  # every session's get_devices hangs (2026-12-08)
        self.connects = self.disconnects = 0
        self.cb = None
        self.session_state_changed_event_handler = None

    def _fire(self, state):
        evt = mock.Mock()
        evt.state.value = state
        self.cb(evt)

    def connect(self, cb):
        self.cb, self.connects = cb, self.connects + 1
        self.session_state_changed_event_handler = object()
        if self.hang_always:
            self.hang = threading.Event()
        self._fire(daemon.CorsairSessionState.CSS_Connected)
        return self.OK

    def disconnect(self):
        self.disconnects += 1
        self.session_state_changed_event_handler = None
        if self.hang:
            self.hang.set()  # ending the session releases the stuck call
        self._fire(daemon.CorsairSessionState.CSS_Closed)
        return self.OK

    def get_devices(self, _filter):
        hang = self.hang
        if hang and not hang.is_set():
            hang.wait(10)
            if not self.hang_always:
                self.hang = None
            return None, daemon.CorsairError.CE_NotConnected
        if self.keyboards_after:
            self.keyboards_after -= 1
            return [], self.OK
        return [mock.Mock(device_id="kb", model="K95 RGB")], self.OK

    def get_led_positions(self, _id):
        return [mock.Mock(id=daemon.gkey_luid(n)) for n in range(1, 19)], self.OK

    def request_control(self, *_):
        return self.OK

    def subscribe_for_events(self, _cb):
        self.event_handler = object()
        return self.OK

    def unsubscribe_from_events(self):
        self.event_handler = None
        return self.OK

    def set_layer_priority(self, _p):
        return self.OK

    def configure_key_event(self, *_):
        return self.OK

    def set_led_colors(self, *_):
        return self.OK


class SessionTests(unittest.TestCase):
    """The keyboard comes back by itself after iCUE restarts or the PC sleeps."""

    def start(self, sdk, watchdog=False, on_wedged=None):
        lights = daemon.Lights(CONFIG)
        lights.sdk = sdk
        lights._front_window = lambda: (0, "")
        lights.on_wedged = on_wedged
        self.addCleanup(lights._stop.set)
        if sdk.hang_always:
            self.addCleanup(lambda: sdk.hang and sdk.hang.set())  # let the render thread go
        lights.sdk.connect(lights._on_session_state)
        threading.Thread(target=lights._render_loop, daemon=True).start()
        if watchdog:
            threading.Thread(target=lights._watchdog, args=(0.05, 0.3, 5.0),
                             daemon=True).start()
        return lights

    def wait_connected(self, lights, timeout=5.0):
        end = daemon.time.monotonic() + timeout
        while daemon.time.monotonic() < end:
            if lights.device_id:
                return True
            daemon.time.sleep(0.02)
        return False

    def test_keeps_looking_for_the_keyboard_while_icue_starts(self):
        with mock.patch.object(daemon, "INIT_RETRY_S", 0.05):
            with self.assertLogs("gkeys", "WARNING"):  # "No keyboard found": expected here
                lights = self.start(FakeSdk(keyboards_after=3))
                self.assertTrue(self.wait_connected(lights))

    def test_a_stuck_sdk_call_gets_a_new_session(self):
        sdk = FakeSdk(hang_once=True)
        with self.assertLogs("gkeys", "INFO") as logs:
            lights = self.start(sdk, watchdog=True)
            self.assertTrue(self.wait_connected(lights))
        self.assertEqual(sdk.connects, 2)
        self.assertTrue(any("stuck" in m and "get_devices" in m for m in logs.output))
        self.assertFalse(lights.wedged)

    def test_stuck_again_in_the_new_session_hands_over_instead_of_disconnecting(self):
        # 2026-12-08: every new session hung, and a disconnect every 20 s racing the
        # stuck call corrupted the heap on the 13th try.
        sdk, wedged = FakeSdk(hang_always=True), threading.Event()
        with self.assertLogs("gkeys", "INFO") as logs:
            lights = self.start(sdk, watchdog=True, on_wedged=wedged.set)
            self.assertTrue(wedged.wait(5))
            daemon.time.sleep(0.5)  # more stalled polls: still no more disconnects
        self.assertTrue(lights.wedged)
        self.assertEqual((sdk.connects, sdk.disconnects), (2, 1))
        self.assertTrue(any("needs a new process" in m for m in logs.output))
        lights.stop()
        self.assertEqual(sdk.disconnects, 1)  # stopping doesn't race the stuck call either

    def test_a_failing_frame_does_not_stop_the_loop(self):
        lights = self.start(FakeSdk())
        self.assertTrue(self.wait_connected(lights))
        with self.assertLogs("gkeys", "ERROR"):
            with mock.patch.object(lights, "_watch_foreground", side_effect=ValueError("boom")):
                daemon.time.sleep(0.1)
        beat = lights._beat
        daemon.time.sleep(1.2)  # failing frames slow to 1 s, then it is back to normal
        self.assertGreater(lights._beat, beat)


class StallRestartTests(unittest.TestCase):
    """A daemon whose SDK is stuck for good starts a fresh one, but not endlessly."""

    def setUp(self):
        self.app = daemon.App(Path("unused.json"), dict(CONFIG))
        self.app.server = mock.Mock()
        self.app.check_successor = mock.Mock()
        env = mock.patch.dict(daemon.os.environ, {daemon.STALL_RESTARTS_ENV: ""})
        env.start()
        self.addCleanup(env.stop)

    def test_restarts_and_counts_for_the_successor(self):
        with self.assertLogs("gkeys", "WARNING"):
            self.app.restart_after_stall()
        self.assertTrue(self.app.restart_requested)
        self.app.server.shutdown.assert_called_once()
        self.assertEqual(len(daemon.stall_restarts()), 1)

    def test_gives_up_after_too_many_within_an_hour(self):
        now = daemon.time.time()
        old = [now - 4000] * 5  # over an hour ago: don't count
        recent = [now - 60] * daemon.STALL_RESTARTS_MAX
        daemon.os.environ[daemon.STALL_RESTARTS_ENV] = ",".join(
            f"{t:.0f}" for t in old + recent)
        with self.assertLogs("gkeys", "ERROR"):
            self.app.restart_after_stall()
        self.assertFalse(self.app.restart_requested)
        self.app.server.shutdown.assert_not_called()

    def test_broken_successor_keeps_this_one_up(self):
        self.app.check_successor.side_effect = RuntimeError("broken")
        with self.assertRaises(RuntimeError):  # the watchdog logs it
            self.app.restart_after_stall()
        self.assertFalse(self.app.restart_requested)
        self.assertEqual(daemon.stall_restarts(), [])


if __name__ == "__main__":
    unittest.main()
