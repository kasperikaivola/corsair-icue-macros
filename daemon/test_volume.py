"""Unit tests for daemon/volume.py (no WinMM devices or keyboard hooks opened)."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest

import macros
import volume


class FakeMidiOut:
    def __init__(self, port: str, open_ok: bool = True):
        self.port = port
        self.open_ok = open_ok
        self.opened = False
        self.sent: list[tuple[int, int, int]] = []
        self.send_ok = True

    def open(self) -> bool:
        self.opened = self.open_ok
        return self.opened

    def close(self) -> None:
        self.opened = False

    def control_change(self, channel: int, cc: int, value: int) -> bool:
        if not self.send_ok:
            return False
        self.sent.append((channel, cc, value))
        return True


class FakeMidiIn:
    def __init__(self, port: str, on_cc):
        self.port = port
        self.on_cc = on_cc
        self.opened = False

    def open(self) -> bool:
        self.opened = True
        return True

    def close(self) -> None:
        self.opened = False


def _drain(wheel: volume.VolumeWheel) -> None:
    """Process all queued worker commands synchronously."""
    while not wheel._queue.empty():
        kind, arg = wheel._queue.get_nowait()
        if kind == "configure":
            wheel._apply(arg)
        elif kind == "retry":
            wheel._open()
        elif kind == "step":
            wheel._step(arg)
        elif kind == "feedback":
            wheel._feedback(arg)


class ValidateTests(unittest.TestCase):
    def test_valid_absolute(self):
        cfg = {
            "enabled": True,
            "port": "GLM Dynamic EQ",
            "channel": 1,
            "mode": "absolute",
            "cc": 20,
            "min": 27,
            "max": 127,
            "step": 1,
        }
        self.assertEqual(volume.validate(cfg), [])

    def test_invalid_bounds(self):
        cfg = {"port": "GLM Dynamic EQ", "mode": "absolute", "cc": 20, "min": 127, "max": 27}
        errs = volume.validate(cfg)
        self.assertTrue(any("min must be below max" in e for e in errs))

    def test_invalid_cc_and_channel(self):
        cfg = {"port": "GLM Dynamic EQ", "mode": "absolute", "channel": 17, "cc": 128}
        errs = volume.validate(cfg)
        self.assertEqual(len(errs), 2)

    def test_none_is_ok(self):
        self.assertEqual(volume.validate(None), [])


class HookTests(unittest.TestCase):
    def test_swallows_volume_keys_when_active(self):
        w = volume.VolumeWheel(make_midi=FakeMidiOut, make_midi_in=FakeMidiIn, read_level=lambda: -60.0)
        w.configure({"enabled": True, "port": "P", "mode": "absolute", "cc": 20, "min": 27, "max": 127})
        _drain(w)
        self.assertTrue(w.active)
        self.assertTrue(w.on_key(volume.VK_VOLUME_UP, True, 0))
        self.assertTrue(w.on_key(volume.VK_VOLUME_UP, False, 0))
        # Own macro keys pass through
        self.assertFalse(w.on_key(volume.VK_VOLUME_UP, True, macros.OWN_KEYS))
        # Unrelated keys pass through
        self.assertFalse(w.on_key(0x41, True, 0))

    def test_passes_through_when_port_missing(self):
        w = volume.VolumeWheel(
            make_midi=lambda p: FakeMidiOut(p, open_ok=False),
            make_midi_in=FakeMidiIn,
        )
        with self.assertLogs("gkeys.volume", "WARNING") as logs:  # expected: keep it out of the output
            w.configure({"enabled": True, "port": "Missing", "mode": "absolute"})
            _drain(w)
        self.assertIn("not available", logs.output[0])
        self.assertFalse(w.active)
        self.assertFalse(w.on_key(volume.VK_VOLUME_DOWN, True, 0))


class AbsoluteModeTests(unittest.TestCase):
    def _make_wheel(self, level_db=None, **overrides):
        midi_out = FakeMidiOut("GLM Dynamic EQ")
        midi_in_holder = []

        def make_in(port, on_cc):
            mi = FakeMidiIn(port, on_cc)
            midi_in_holder.append(mi)
            return mi

        w = volume.VolumeWheel(
            make_midi=lambda _p: midi_out,
            make_midi_in=make_in,
            read_level=lambda: level_db,
        )
        cfg = {
            "enabled": True,
            "port": "GLM Dynamic EQ",
            "channel": 1,
            "mode": "absolute",
            "cc": 20,
            "min": 27,
            "max": 127,
            "step": 1,
        }
        cfg.update(overrides)
        w.configure(cfg)
        _drain(w)
        return w, midi_out, midi_in_holder[0]

    def test_steps_from_known_db_and_clamps(self):
        w, out, _ = self._make_wheel(level_db=-60.0)  # CC 67
        w.on_key(volume.VK_VOLUME_UP, True, 0)
        w.on_key(volume.VK_VOLUME_UP, True, 0)
        w.on_key(volume.VK_VOLUME_DOWN, True, 0)
        _drain(w)
        self.assertEqual(out.sent, [(1, 20, 68), (1, 20, 69), (1, 20, 68)])

    def test_half_db_rounds_in_step_direction(self):
        w, out, _ = self._make_wheel(level_db=-60.5)  # CC 66.5
        w.on_key(volume.VK_VOLUME_UP, True, 0)
        _drain(w)
        self.assertEqual(out.sent, [(1, 20, 67)])

        w2, out2, _ = self._make_wheel(level_db=-60.5)
        w2.on_key(volume.VK_VOLUME_DOWN, True, 0)
        _drain(w2)
        self.assertEqual(out2.sent, [(1, 20, 66)])

    def test_unknown_level_starts_at_min(self):
        w, out, _ = self._make_wheel(level_db=None)
        w.on_key(volume.VK_VOLUME_DOWN, True, 0)
        w.on_key(volume.VK_VOLUME_UP, True, 0)
        _drain(w)
        self.assertEqual(out.sent, [(1, 20, 27), (1, 20, 28)])

    def test_clamps_to_27_127(self):
        w, out, _ = self._make_wheel(level_db=0.0)  # CC 127
        w.on_key(volume.VK_VOLUME_UP, True, 0)
        _drain(w)
        self.assertEqual(out.sent, [(1, 20, 127)])

        w2, out2, _ = self._make_wheel(level_db=-100.0)  # CC 27
        w2.on_key(volume.VK_VOLUME_DOWN, True, 0)
        _drain(w2)
        self.assertEqual(out2.sent, [(1, 20, 27)])

    def test_feedback_ignores_own_echo_and_accepts_external(self):
        w, out, mi = self._make_wheel(level_db=-60.0)
        w.on_key(volume.VK_VOLUME_UP, True, 0)  # sends 68
        _drain(w)
        # Looped-back echo of our own 68 should not disturb state
        mi.on_cc(1, 20, 68)
        _drain(w)
        self.assertEqual(w._level, 68.0)
        # External change to 50 updates internal level
        mi.on_cc(1, 20, 50)
        _drain(w)
        self.assertEqual(w._level, 50.0)
        # Next step continues from 50
        w._last_step = time.monotonic()  # within IDLE_S
        w.on_key(volume.VK_VOLUME_UP, True, 0)
        _drain(w)
        self.assertEqual(out.sent[-1], (1, 20, 51))


class LevelLogTests(unittest.TestCase):
    def test_reads_last_volume_observed(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "events.jsonl")
            with open(p, "w", encoding="utf-8") as f:
                f.write(json.dumps({"event": "ready", "state": {"masterVolumeDb": -70}}) + "\n")
                f.write(json.dumps({"event": "other", "masterVolumeDb": -10}) + "\n")
                f.write(json.dumps({"event": "volume-observed", "masterVolumeDb": -55.5}) + "\n")
            self.assertEqual(volume.level_from_log(os.path.join(d, "*.jsonl")), -55.5)

    def test_idle_does_not_reset_when_log_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "events.jsonl")
            with open(p, "w", encoding="utf-8") as f:
                f.write(json.dumps({"event": "volume-observed", "masterVolumeDb": -60}) + "\n")
            orig_running = volume.process_running
            volume.process_running = lambda _name: True
            try:
                out = FakeMidiOut("GLM Dynamic EQ")
                w = volume.VolumeWheel(make_midi=lambda _p: out, make_midi_in=FakeMidiIn)
                w.configure({
                    "enabled": True, "port": "GLM Dynamic EQ", "channel": 1,
                    "mode": "absolute", "cc": 20, "min": 27, "max": 127, "step": 1,
                    "level_log": os.path.join(d, "*.jsonl"),
                })
                _drain(w)
                # First scroll reads -60 dB (67) -> sends 68, 69
                w.on_key(volume.VK_VOLUME_UP, True, 0)
                w.on_key(volume.VK_VOLUME_UP, True, 0)
                _drain(w)
                # Simulate idle > IDLE_S with unchanged log file: must continue from 69 -> 70
                w._last_step = 0.0
                w.on_key(volume.VK_VOLUME_UP, True, 0)
                _drain(w)
                self.assertEqual(out.sent, [(1, 20, 68), (1, 20, 69), (1, 20, 70)])
                # Now GLM-Control logs a new volume (-50 dB = 77): next idle scroll picks it up -> 78
                with open(p, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"event": "volume-observed", "masterVolumeDb": -50}) + "\n")
                w._last_step = 0.0
                w.on_key(volume.VK_VOLUME_UP, True, 0)
                _drain(w)
                self.assertEqual(out.sent[-1], (1, 20, 78))
            finally:
                volume.process_running = orig_running


if __name__ == "__main__":
    unittest.main()
