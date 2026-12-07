"""Tests for display_restore.py: fakes only, no real windows are moved.

Run from this folder:  .venv\\Scripts\\python -m unittest test_display_restore
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import display_restore as dr
from display_restore import DisplayRestore, WinState, fingerprint, plan_restore

LEFT = ("DEL4080", "i1", (0, 0, 2560, 1440))
MAIN = ("SAM0BC9", "i2", (2560, 0, 5120, 1440))
TV = ("PHL01EA", "i3", (5120, 0, 8960, 2160))


def ws(hwnd: int, rect=(100, 100, 900, 700), *, process="a.exe", cls="C", title="t",
       maximized=False, minimized=False, resizable=True, normal=None) -> WinState:
    return WinState(hwnd, process, cls, title, normal or rect, rect, maximized, minimized, resizable)


class Fake:
    """A scripted desktop: current monitors, windows, and a clock."""

    def __init__(self, displays, windows=()):
        self.displays_now = list(displays)
        self.windows = list(windows)
        self.t = 1000.0
        self.captures = 0
        self.applied: list[list] = []
        self.on_capture = None

    def displays(self):
        return list(self.displays_now)

    def capture(self):
        self.captures += 1
        if self.on_capture:
            self.on_capture()
        return list(self.windows)

    def make(self, **kw) -> DisplayRestore:
        kw.setdefault("settle_s", 3)
        kw.setdefault("stable_s", 10)
        kw.setdefault("capture_every_s", 5)
        return DisplayRestore(displays=self.displays, capture=self.capture,
                              apply=lambda pairs: self.applied.append(pairs),
                              clock=lambda: self.t, **kw)

    def run(self, dr_: DisplayRestore, seconds: float, step: float = 1.0):
        for _ in range(int(seconds / step)):
            self.t += step
            dr_.tick()


class FingerprintTests(unittest.TestCase):
    def test_order_independent_and_distinct(self):
        self.assertEqual(fingerprint([LEFT, MAIN]), fingerprint([MAIN, LEFT]))
        self.assertNotEqual(fingerprint([LEFT, MAIN]), fingerprint([LEFT, MAIN, TV]))
        self.assertEqual(fingerprint([LEFT]), "DEL4080/i1@0,0,2560,1440")
        self.assertEqual(fingerprint([]), "")

    def test_resolution_change_is_a_new_setup(self):
        self.assertNotEqual(fingerprint([("A", "i", (0, 0, 10, 10))]), fingerprint([("A", "i", (0, 0, 20, 10))]))


class PlanTests(unittest.TestCase):
    def plan(self, saved, live, t=100.0, user_moved=None):
        return plan_restore(saved, {w.hwnd: w for w in live}, t, user_moved)

    def test_unchanged_skipped_and_moved_restored(self):
        a, b = ws(1), ws(2)
        moved = ws(2, (3000, 0, 3800, 600))
        out = self.plan([a, b], [ws(1), moved])
        self.assertEqual(out, [(b, moved)])

    def test_tolerance(self):
        saved = ws(1, (100, 100, 900, 700))
        self.assertEqual(self.plan([saved], [ws(1, (104, 96, 904, 704))]), [])
        self.assertEqual(len(self.plan([saved], [ws(1, (105, 100, 900, 700))])), 1)

    def test_gone_window_skipped(self):
        self.assertEqual(self.plan([ws(1)], []), [])

    def test_user_moved_skipped(self):
        saved, live = ws(1), ws(1, (0, 0, 10, 10))
        self.assertEqual(self.plan([saved], [live], 100.0, lambda h: 150.0), [])
        self.assertEqual(len(self.plan([saved], [live], 100.0, lambda h: 50.0)), 1)
        self.assertEqual(len(self.plan([saved], [live], 100.0, lambda h: None)), 1)

    def test_reused_handle_skipped(self):
        live = ws(1, (0, 0, 10, 10), process="other.exe")
        self.assertEqual(self.plan([ws(1)], [live]), [])
        self.assertEqual(self.plan([ws(1)], [ws(1, (0, 0, 10, 10), cls="Other")]), [])
        self.assertEqual(len(self.plan([ws(1)], [ws(1, (0, 0, 10, 10), process="A.EXE")])), 1)

    def test_maximized_flag_change(self):
        big = (0, 0, 2560, 1400)
        saved = ws(1, big, maximized=True, normal=(100, 100, 900, 700))
        self.assertEqual(len(self.plan([saved], [ws(1, big, maximized=False)])), 1)
        self.assertEqual(self.plan([saved], [ws(1, big, maximized=True)]), [])
        # maximized on the wrong monitor
        self.assertEqual(len(self.plan([saved], [ws(1, (2560, 0, 5120, 1400), maximized=True)])), 1)
        # saved restored, now maximized
        self.assertEqual(len(self.plan([ws(1)], [ws(1, big, maximized=True)])), 1)

    def test_minimized_now_compares_normal_rect(self):
        saved = ws(1, (100, 100, 900, 700))
        same = ws(1, (100, 100, 900, 700), minimized=True)
        off = ws(1, (3000, 0, 3800, 600), minimized=True)
        self.assertEqual(self.plan([saved], [same]), [])
        self.assertEqual(self.plan([saved], [off]), [(saved, off)])

    def test_minimized_in_snapshot_skipped(self):
        self.assertEqual(self.plan([ws(1, minimized=True)], [ws(1, (0, 0, 10, 10))]), [])

    def test_non_resizable_only_position_matters(self):
        saved = ws(1, (100, 100, 900, 700), resizable=False)
        self.assertEqual(self.plan([saved], [ws(1, (100, 100, 500, 400), resizable=False)]), [])
        self.assertEqual(len(self.plan([saved], [ws(1, (2000, 100, 2800, 700), resizable=False)])), 1)


class WatcherTests(unittest.TestCase):
    def test_first_tick_does_not_restore(self):
        f = Fake([LEFT, MAIN], [ws(1)])
        d = f.make()
        d._snapshots[fingerprint(f.displays_now)] = {"time": 0, "used": 0, "windows": [ws(1, (0, 0, 5, 5))]}
        f.run(d, 20)
        self.assertEqual(f.applied, [])

    def test_change_settle_restore_once(self):
        both = [LEFT, MAIN]
        f = Fake(both, [ws(1)])
        d = f.make()
        f.run(d, 30)  # steady: captured
        self.assertIn(fingerprint(both), d.snapshot_info())
        f.displays_now = [LEFT]
        f.windows = [ws(1, (50, 50, 400, 400))]
        f.run(d, 30)  # unknown setup: nothing to restore
        self.assertEqual(f.applied, [])
        f.displays_now = both
        f.windows = [ws(1, (50, 50, 400, 400))]  # piled
        f.run(d, 2)
        self.assertEqual(f.applied, [])  # still settling
        f.run(d, 3)
        self.assertEqual(len(f.applied), 1)
        self.assertEqual(f.applied[0][0][0].frame, (100, 100, 900, 700))
        f.run(d, 30)
        self.assertEqual(len(f.applied), 1)  # exactly once

    def _known(self, f, setups):
        d = f.make()
        for fp in setups:
            d._snapshots[fp] = {"time": 0, "used": 0, "windows": [ws(1)]}
        f.run(d, 1)  # first tick
        return d

    def test_flicker_restores_once_for_final_setup(self):
        A, B = [LEFT, MAIN], [LEFT]
        f = Fake(A, [ws(1, (0, 0, 5, 5))])
        d = self._known(f, [fingerprint(A), fingerprint(B)])
        for disp in (B, A, B, A, B):
            f.displays_now = disp
            f.run(d, 2)  # within settle_s each time
        self.assertEqual(f.applied, [])
        f.run(d, 5)
        self.assertEqual(len(f.applied), 1)
        self.assertEqual(d.current, fingerprint(B))

    def test_disabled_never_restores_but_captures(self):
        A, B = [LEFT, MAIN], [LEFT]
        f = Fake(A, [ws(1, (0, 0, 5, 5))])
        d = self._known(f, [fingerprint(A)])
        d.enabled = False
        f.displays_now = B
        f.run(d, 2)
        f.displays_now = A
        f.run(d, 30)
        self.assertEqual(f.applied, [])
        self.assertGreater(f.captures, 0)

    def test_no_capture_while_unstable(self):
        f = Fake([LEFT], [ws(1)])
        d = f.make()
        f.run(d, 9)
        self.assertEqual(f.captures, 0)
        f.run(d, 2)
        self.assertEqual(f.captures, 1)
        f.run(d, 4)
        self.assertEqual(f.captures, 1)  # capture_every_s
        f.run(d, 2)
        self.assertEqual(f.captures, 2)

    def test_capture_discarded_if_setup_changed_meanwhile(self):
        f = Fake([LEFT, MAIN], [ws(1)])
        d = f.make()
        f.on_capture = lambda: setattr(f, "displays_now", [LEFT])
        f.run(d, 11)
        f.on_capture = None
        self.assertEqual(d.snapshot_info(), {})
        self.assertEqual(d.current, fingerprint([LEFT]))

    def test_lru_limit(self):
        f = Fake([("M0", "i", (0, 0, 10, 10))], [ws(1)])
        d = f.make(max_setups=3)
        for n in range(5):
            f.displays_now = [(f"M{n}", "i", (0, 0, 10, 10))]
            f.run(d, 13)
        self.assertEqual(sorted(d.snapshot_info()), [f"M{n}/i@0,0,10,10" for n in (2, 3, 4)])

    def test_stable(self):
        f = Fake([LEFT, MAIN], [ws(1)])
        d = f.make()
        f.run(d, 1)
        self.assertFalse(d.stable())
        f.run(d, 10)
        self.assertTrue(d.stable())
        f.displays_now = [LEFT]  # changed, tick has not seen it yet: the fresh read catches it
        self.assertFalse(d.stable())
        f.run(d, 1)
        self.assertFalse(d.stable())
        f.run(d, 10)
        self.assertTrue(d.stable())

    def test_stable_false_while_restore_pending(self):
        A, B = [LEFT, MAIN], [LEFT]
        f = Fake(A, [ws(1)])
        d = self._known(f, [fingerprint(A), fingerprint(B)])
        f.displays_now = B
        f.run(d, 1)
        f.displays_now = A
        f.run(d, 1)
        self.assertFalse(d.stable())

    def test_restore_dry_run_moves_nothing(self):
        f = Fake([LEFT], [ws(1, (0, 0, 5, 5), title="doc")])
        d = f.make()
        d._snapshots[fingerprint([LEFT])] = {"time": 0, "used": 0, "windows": [ws(1)]}
        f.run(d, 1)
        actions = d.restore(dry_run=True)
        self.assertEqual(len(actions), 1)
        self.assertIn("a.exe 'doc'", actions[0])
        self.assertEqual(f.applied, [])
        self.assertEqual(len(d.restore()), 1)
        self.assertEqual(len(f.applied), 1)

    def test_restore_holds_the_lock(self):
        f = Fake([LEFT], [ws(1, (0, 0, 5, 5))])
        lock = threading.Lock()
        held = []
        d = DisplayRestore(displays=f.displays, capture=f.capture, clock=lambda: f.t, lock=lock,
                           apply=lambda pairs: held.append(lock.locked()))
        d._snapshots[fingerprint([LEFT])] = {"time": 0, "used": 0, "windows": [ws(1)]}
        f.run(d, 1)
        d.restore()
        self.assertEqual(held, [True])
        self.assertFalse(lock.locked())


@mock.patch.object(dr, "_session_id", return_value="0x1")
class PersistenceTests(unittest.TestCase):
    def test_round_trip(self, _s):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "displays.json"
            f = Fake([LEFT, MAIN], [ws(1, maximized=True, normal=(5, 5, 50, 50)), ws(2, title="x")])
            d = f.make(path=path)
            f.run(d, 12)
            self.assertTrue(path.exists())
            self.assertEqual(list(path.parent.glob("*.tmp")), [])
            d2 = DisplayRestore(path, displays=f.displays, capture=f.capture, clock=lambda: f.t)
            self.assertEqual(d2.snapshot_info(), d.snapshot_info())
            self.assertEqual(d2._snapshots[fingerprint([LEFT, MAIN])]["windows"], f.windows)

    def test_corrupt_or_missing_file(self, _s):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.json"
            self.assertEqual(DisplayRestore(path).snapshot_info(), {})
            path.write_text("{not json", "utf-8")
            with self.assertLogs("gkeys.displays", "WARNING"):
                self.assertEqual(DisplayRestore(path).snapshot_info(), {})
            path.write_text(json.dumps({"session": "0x1", "setups": {"x": {"time": 1, "windows": [{"bad": 1}]}}}),
                            "utf-8")
            with self.assertLogs("gkeys.displays", "WARNING"):
                self.assertEqual(DisplayRestore(path).snapshot_info(), {})

    def test_other_session_ignored(self, _s):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.json"
            f = Fake([LEFT], [ws(1)])
            f.run(f.make(path=path), 12)
            with mock.patch.object(dr, "_session_id", return_value="0x2"):
                self.assertEqual(DisplayRestore(path).snapshot_info(), {})


if __name__ == "__main__":
    unittest.main()
