"""Tests for arranger.py: presets and active-window snapping (no real desktop moves).

Run from this folder:  .venv\\Scripts\\python -m unittest test_arranger
"""

from __future__ import annotations

import ctypes
import unittest
from unittest import mock

import arranger


def make_monitor(name: str, rect: tuple[int, int, int, int], zones: list[tuple[int, int, int, int]],
                 *, managed: bool = True, ignored: bool = False, layout_id: str = "{a}",
                 spans: dict | None = None) -> arranger.Monitor:
    m = arranger.Monitor(
        handle=hash(name) & 0xFFFF,
        device=f"\\\\.\\DISPLAY_{name}",
        model=name,
        instance="inst",
        rect=rect,
        work=rect,
        name=name,
        layout=name,
        layout_id=layout_id,
        zones=list(zones),
        managed=managed,
        ignored=ignored,
        spans=spans or {},
    )
    m.compute_blocks()
    return m


def make_win(hwnd: int, proc: str, mon: arranger.Monitor, frame: tuple[int, int, int, int],
             *, z: int = 0, priority: int = 50, prefer: list[str] | None = None,
             current: tuple[int, ...] | None = None, visible: bool = True,
             active: bool = False, minimized: bool = False, maximized: bool = False) -> arranger.Win:
    return arranger.Win(
        hwnd=hwnd,
        title=proc,
        cls="WinCls",
        process=proc,
        z=z,
        frame=frame,
        maximized=maximized,
        monitor=mon,
        priority=priority,
        prefer=prefer or [],
        current=current,
        visible=visible,
        active=active,
        minimized=minimized,
    )


class ResolveConfigTests(unittest.TestCase):
    BASE = {
        "ignore_monitors": ["PHL01EA"],
        "fill_order": ["SAM0BC9", "DEL4080"],
        "slots": {"DEL4080": {"{a}": {"0": "code.exe"}}},
        "presets": {
            "Focus": {
                "slots": {"SAM0BC9": {"{b}": {"0": "firefox.exe"}}},
                "layouts": {"DEL4080": "{other}"},
            },
            "Empty": {},
        },
    }

    def test_default_and_named_presets(self):
        self.assertIs(arranger.resolve_config(self.BASE), self.BASE)
        self.assertIs(arranger.resolve_config(self.BASE, "Default"), self.BASE)
        focus = arranger.resolve_config(self.BASE, "Focus")
        self.assertEqual(focus["slots"], {"SAM0BC9": {"{b}": {"0": "firefox.exe"}}})
        self.assertEqual(focus["layouts"], {"DEL4080": "{other}"})
        self.assertEqual(focus["fill_order"], ["SAM0BC9", "DEL4080"])
        self.assertNotIn("presets", focus)
        empty = arranger.resolve_config(self.BASE, "Empty")
        self.assertEqual(empty["slots"], {})

    def test_unknown_preset_raises(self):
        with self.assertRaises(ValueError):
            arranger.resolve_config(self.BASE, "Missing")


class ActiveWindowSnapTests(unittest.TestCase):
    def setUp(self):
        self.m1 = make_monitor("SAM0BC9", (0, 0, 2000, 1000),
                               [(0, 0, 1000, 1000), (1000, 0, 2000, 1000)])
        self.m2 = make_monitor("DEL4080", (-2000, 0, 0, 1000),
                               [(-2000, 0, -1000, 1000), (-1000, 0, 0, 1000)])
        self.cfg = {"fill_order": ["SAM0BC9", "DEL4080"]}

    def test_floating_active_window_snaps_to_tile_on_current_monitor(self):
        # Floating in the middle of m2; even with visible=True and prefer/fill_order pointing
        # at m1, it must snap to a tile on m2 instead of staying unzoned or moving to m1.
        w = make_win(1, "app.exe", self.m2, (-1700, 200, -1100, 800),
                     prefer=["SAM0BC9"], current=None, visible=True, active=True)
        arranger.plan([self.m1, self.m2], [w], self.cfg)
        self.assertIsNotNone(w.target)
        self.assertIs(w.target.mon, self.m2)
        self.assertFalse(w.target.keep)
        self.assertEqual(w.target.zones, (0,))

    def test_active_window_shrinks_spanner_on_current_monitor(self):
        settled = make_win(2, "bg.exe", self.m2, (-2000, 0, 0, 1000),
                           z=1, current=(0, 1), maximized=True)
        active = make_win(1, "app.exe", self.m2, (-900, 100, -100, 900),
                          z=0, current=None, visible=True, active=True)
        arranger.plan([self.m1, self.m2], [active, settled], self.cfg)
        self.assertIs(active.target.mon, self.m2)
        self.assertEqual(len(active.target.zones), 1)
        self.assertIs(settled.target.mon, self.m2)
        self.assertEqual(len(settled.target.zones), 1)
        self.assertNotEqual(active.target.zones, settled.target.zones)

    def test_active_window_evicts_lower_window_on_full_monitor_instead_of_moving_monitors(self):
        w1 = make_win(2, "a.exe", self.m2, (-2000, 0, -1000, 1000), z=1, current=(0,))
        w2 = make_win(3, "b.exe", self.m2, (-1000, 0, 0, 1000), z=2, current=(1,))
        active = make_win(1, "fg.exe", self.m2, (-1800, 100, -1100, 900),
                          z=0, current=None, visible=True, active=True)
        arranger.plan([self.m1, self.m2], [active, w1, w2], self.cfg)
        self.assertIs(active.target.mon, self.m2)
        p_w2, host_w2 = arranger.resolve(w2)
        self.assertIs(host_w2, active)
        self.assertEqual(p_w2.mon, self.m2)

    def test_active_window_on_fully_pinned_monitor_stacks_on_current_monitor(self):
        w1 = make_win(2, "pin1.exe", self.m2, (-2000, 0, -1000, 1000), z=1, current=(0,))
        w2 = make_win(3, "pin2.exe", self.m2, (-1000, 0, 0, 1000), z=2, current=(1,))
        active = make_win(1, "fg.exe", self.m2, (-900, 100, -100, 900),
                          z=0, current=None, visible=True, active=True)
        cfg = {
            "fill_order": ["SAM0BC9", "DEL4080"],
            "slots": {"DEL4080": {"{a}": {"0": "pin1.exe", "1": "pin2.exe"}}},
        }
        arranger.plan([self.m1, self.m2], [active, w1, w2], cfg)
        p, host = arranger.resolve(active)
        self.assertIs(p.mon, self.m2)
        self.assertIs(host, w2)

    def test_active_window_on_ignored_monitor_moves_to_managed_monitor(self):
        ignored = make_monitor("PHL01EA", (2000, 0, 4000, 1000),
                               [(2000, 0, 4000, 1000)], managed=False, ignored=True)
        active = make_win(1, "fg.exe", ignored, (2100, 100, 3000, 800),
                          z=0, current=None, visible=False, active=True)
        arranger.plan([self.m1, self.m2, ignored], [active], self.cfg)
        self.assertIs(active.target.mon, self.m1)

    def test_active_window_with_spans_maximizes_when_alone(self):
        m_vert = make_monitor("DELD070", (2000, 0, 3440, 2560),
                              [(2000, 0, 3440, 850), (2000, 850, 3440, 1700), (2000, 1700, 3440, 2560)],
                              spans={"1": "max", "2": [[0, 1], [2]]})
        active = make_win(1, "fg.exe", m_vert, (2100, 200, 3200, 1500),
                          z=0, current=None, visible=True, active=True)
        arranger.plan([self.m1, m_vert], [active], {"fill_order": ["SAM0BC9", "DELD070"]})
        self.assertIs(active.target.mon, m_vert)
        self.assertTrue(active.target.maximize)


class MinimizedWindowTests(unittest.TestCase):
    def setUp(self):
        self.m1 = make_monitor("SAM0BC9", (0, 0, 2000, 1000),
                               [(0, 0, 1000, 1000), (1000, 0, 2000, 1000)])
        self.m2 = make_monitor("DEL4080", (-2000, 0, 0, 1000),
                               [(-2000, 0, -1000, 1000), (-1000, 0, 0, 1000)])

    def test_minimized_windows_always_receive_layout_slots(self):
        settled = make_win(1, "code.exe", self.m1, (0, 0, 1000, 1000),
                           z=0, current=(0,), active=True)
        min_free = make_win(2, "notes.exe", self.m1, (1100, 100, 1800, 800),
                            z=1, current=None, visible=False, minimized=True)
        min_slotted = make_win(3, "spotify.exe", self.m1, (100, 100, 800, 800),
                               z=2, current=None, visible=False, minimized=True)
        cfg = {
            "fill_order": ["SAM0BC9", "DEL4080"],
            "slots": {"DEL4080": {"{a}": {"1": "spotify.exe"}}},
        }
        arranger.plan([self.m1, self.m2], [settled, min_free, min_slotted], cfg)
        self.assertEqual((min_slotted.target.mon, min_slotted.target.zones), (self.m2, (1,)))
        self.assertEqual((min_free.target.mon, min_free.target.zones), (self.m1, (1,)))
        self.assertFalse(min_free.target.keep)

    def test_minimized_window_overflow_still_gets_slot_behind_host(self):
        w1 = make_win(1, "a.exe", self.m1, (0, 0, 1000, 1000), z=0, current=(0,))
        w2 = make_win(2, "b.exe", self.m1, (1000, 0, 2000, 1000), z=1, current=(1,))
        w3 = make_win(3, "c.exe", self.m2, (-2000, 0, -1000, 1000), z=2, current=(0,))
        w4 = make_win(4, "d.exe", self.m2, (-1000, 0, 0, 1000), z=3, current=(1,))
        w_min = make_win(5, "min.exe", self.m1, (100, 100, 800, 800),
                         z=4, current=None, visible=False, minimized=True)
        arranger.plan([self.m1, self.m2], [w1, w2, w3, w4, w_min],
                      {"fill_order": ["SAM0BC9", "DEL4080"]})
        p, host = arranger.resolve(w_min)
        self.assertIsNotNone(p)
        self.assertIsNotNone(host)

    def test_arrange_restores_minimized_windows_and_preserves_foreground(self):
        settled = make_win(10, "fg.exe", self.m1, (0, 0, 1000, 1000),
                           z=0, current=(0,), active=True)
        w_min = make_win(20, "min.exe", self.m1, (1100, 100, 1800, 800),
                         z=1, current=None, visible=False, minimized=True)
        with mock.patch.object(arranger, "load_monitors", return_value=[self.m1]), \
             mock.patch.object(arranger, "load_windows", return_value=[settled, w_min]), \
             mock.patch.object(arranger, "move_window", return_value=True) as mv, \
             mock.patch.object(arranger.user32, "GetForegroundWindow", side_effect=[10, 20]), \
             mock.patch.object(arranger.user32, "IsIconic", return_value=0), \
             mock.patch.object(arranger.user32, "SetForegroundWindow") as set_fg:
            res = arranger.arrange({"fill_order": ["SAM0BC9"]}, dry_run=False)
        self.assertEqual(res["moves"], 1)
        mv.assert_called_once_with(w_min, (1000, 0, 2000, 1000), False)
        set_fg.assert_called_once_with(10)

    def test_move_window_restores_iconic_window(self):
        w_min = make_win(20, "min.exe", self.m1, (1100, 100, 1800, 800),
                         z=1, current=None, visible=False, minimized=True)
        with mock.patch.object(arranger.user32, "IsHungAppWindow", return_value=0), \
             mock.patch.object(arranger.user32, "IsIconic", return_value=1), \
             mock.patch.object(arranger.user32, "IsZoomed", return_value=0), \
             mock.patch.object(arranger.user32, "ShowWindow", return_value=1) as show, \
             mock.patch.object(arranger, "window_rect", return_value=(1000, 0, 2000, 1000)), \
             mock.patch.object(arranger, "frame_rect", return_value=(1000, 0, 2000, 1000)), \
             mock.patch.object(arranger.user32, "SetWindowPos", return_value=1):
            ok = arranger.move_window(w_min, (1000, 0, 2000, 1000), False)
        self.assertTrue(ok)
        show.assert_called_once_with(20, arranger.SW_RESTORE)

    def test_load_windows_includes_minimized_via_window_placement(self):
        def enum_windows(cb, _lp):
            cb(10, 0)  # visible window below? no, 10 is top, 20 is minimized
            cb(20, 0)
            return 1

        def get_wp(h, ptr):
            wp = ctypes.cast(ptr, ctypes.POINTER(arranger.WINDOWPLACEMENT)).contents
            wp.rcNormalPosition.left, wp.rcNormalPosition.top = 1100, 100
            wp.rcNormalPosition.right, wp.rcNormalPosition.bottom = 1800, 800
            return 1

        with mock.patch.object(arranger.user32, "EnumWindows", side_effect=enum_windows), \
             mock.patch.object(arranger.user32, "GetForegroundWindow", return_value=10), \
             mock.patch.object(arranger.user32, "IsWindowVisible", return_value=1), \
             mock.patch.object(arranger.user32, "GetWindow", return_value=0), \
             mock.patch.object(arranger.user32, "IsIconic", side_effect=lambda h: int(h == 20)), \
             mock.patch.object(arranger.user32, "IsZoomed", return_value=0), \
             mock.patch.object(arranger.user32, "GetWindowLongW", side_effect=lambda h, idx:
                               arranger.WS_CAPTION | arranger.WS_THICKFRAME if idx == arranger.GWL_STYLE else 0), \
             mock.patch.object(arranger, "is_cloaked", return_value=False), \
             mock.patch.object(arranger, "window_text", side_effect=lambda h: f"Win{h}"), \
             mock.patch.object(arranger, "class_name", return_value="AppCls"), \
             mock.patch.object(arranger, "process_name", side_effect=lambda h: f"app{h}.exe"), \
             mock.patch.object(arranger.user32, "GetWindowThreadProcessId", return_value=1), \
             mock.patch.object(arranger, "frame_rect", side_effect=lambda h:
                               (0, 0, 1000, 1000) if h == 10 else (-32000, -32000, -31840, -31972)), \
             mock.patch.object(arranger.user32, "GetWindowPlacement", side_effect=get_wp), \
             mock.patch.object(arranger.user32, "MonitorFromWindow", return_value=self.m1.handle), \
             mock.patch.object(arranger.user32, "MonitorFromRect", return_value=self.m1.handle):
            wins = arranger.load_windows([self.m1, self.m2], {})
        self.assertEqual(len(wins), 2)
        vis, mini = wins
        self.assertFalse(vis.minimized)
        self.assertTrue(vis.active)
        self.assertTrue(mini.minimized)
        self.assertFalse(mini.active)
        self.assertFalse(mini.visible)
        self.assertIsNone(mini.current)
        self.assertEqual(mini.frame, (1100, 100, 1800, 800))


if __name__ == "__main__":
    unittest.main()
