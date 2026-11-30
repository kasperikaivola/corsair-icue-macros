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


if __name__ == "__main__":
    unittest.main()
