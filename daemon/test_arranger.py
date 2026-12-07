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

    def test_renamed_default_layout_and_reused_default_preset_name(self):
        cfg = {
            **self.BASE,
            "default_name": "Main",
            "presets": {**self.BASE["presets"], "Default": {"slots": {"SAM0BC9": {"{a}": {"0": "alt.exe"}}}}},
        }
        self.assertIs(arranger.resolve_config(cfg), cfg)
        self.assertIs(arranger.resolve_config(cfg, "Main"), cfg)
        reused = arranger.resolve_config(cfg, "Default")
        self.assertEqual(reused["slots"], {"SAM0BC9": {"{a}": {"0": "alt.exe"}}})
        self.assertNotIn("default_name", reused)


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

    def test_active_window_on_fully_pinned_monitor_covers_nearest_slot(self):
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
        self.assertIsNone(host)  # never behind another window
        self.assertEqual((p.mon, p.zones), (self.m2, (1,)))
        self.assertIs(arranger.resolve(w2)[1], active)

    def test_active_window_is_never_covered_by_higher_priority_window(self):
        full = [make_win(10 + i, f"f{i}.exe", m, m.zones[z], z=2 + i, current=(z,))
                for i, (m, z) in enumerate([(self.m1, 0), (self.m1, 1), (self.m2, 0)])]
        active = make_win(1, "fg.exe", self.m2, (-1000, 0, 0, 1000), z=0, current=(1,),
                          active=True, priority=10)
        vip = make_win(2, "vip.exe", self.m2, (-900, 100, -100, 900), z=1, priority=99,
                       minimized=True, visible=False)
        arranger.plan([self.m1, self.m2], [active, vip, *full], self.cfg)
        self.assertIsNone(arranger.resolve(active)[1])
        self.assertIsNotNone(active.target)
        self.assertIsNotNone(arranger.resolve(vip)[0])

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


class LowSlotTests(unittest.TestCase):
    def setUp(self):
        self.m1 = make_monitor("SAM0BC9", (0, 0, 2000, 1000),
                               [(0, 0, 1000, 1000), (1000, 0, 2000, 1000)])

    def test_slot_entry_accepts_both_forms(self):
        self.assertEqual(arranger.slot_entry("a.exe"), ("a.exe", False))
        self.assertEqual(arranger.slot_entry({"program": "a.exe", "priority": "low"}), ("a.exe", True))
        self.assertEqual(arranger.slot_entry({"program": "a.exe", "priority": "normal"}), ("a.exe", False))

    def _plan(self, priority: str):
        tidal = make_win(1, "tidal.exe", self.m1, (100, 100, 800, 800), z=2)
        code = make_win(2, "code.exe", self.m1, (1100, 100, 1800, 800), z=3)
        extra = make_win(3, "notes.exe", self.m1, (300, 300, 900, 900), z=4,
                         minimized=True, visible=False, priority=10)
        slot = {"program": "tidal.exe", "priority": priority} if priority else "tidal.exe"
        cfg = {"fill_order": ["SAM0BC9"],
               "slots": {"SAM0BC9": {"{a}": {"0": slot, "1": "code.exe"}}}}
        arranger.plan([self.m1], [tidal, code, extra], cfg)
        return tidal, code, extra

    def test_low_slot_still_gets_its_program(self):
        tidal, code, _extra = self._plan("low")
        self.assertEqual(arranger.resolve(code)[0].zones, (1,))
        self.assertEqual(arranger.resolve(tidal)[0].zones, (0,))

    def test_overflow_window_covers_low_slot(self):
        tidal, _code, extra = self._plan("low")
        p, host = arranger.resolve(extra)
        self.assertIsNone(host)
        self.assertEqual(p.zones, (0,))
        self.assertIs(arranger.resolve(tidal)[1], extra)

    def test_overflow_window_goes_behind_normal_slot(self):
        tidal, code, extra = self._plan("")
        self.assertIsNone(arranger.resolve(tidal)[1])
        self.assertIsNone(arranger.resolve(code)[1])
        self.assertIsNotNone(arranger.resolve(extra)[1])

    def test_overflow_fills_low_slot_before_covering_any_tile_window(self):
        # zones: 0 low slot (glm), 1 Any tile held by telegram; three windows that don't fit
        m = make_monitor("SAM0BC9", (0, 0, 3000, 1000),
                         [(0, 0, 1000, 1000), (1000, 0, 2000, 1000), (2000, 0, 3000, 1000)])
        cfg = {"fill_order": ["SAM0BC9"], "slots": {"SAM0BC9": {"{a}": {
            "0": {"program": "glm.exe", "priority": "low"}, "2": "notes.exe"}}}}
        glm = make_win(1, "glm.exe", m, m.zones[0], z=5, current=(0,))
        tg = make_win(2, "telegram.exe", m, m.zones[1], z=6, current=(1,))
        notes = make_win(3, "notes.exe", m, m.zones[2], z=7, current=(2,))
        extra = [make_win(10 + i, f"x{i}.exe", m, (100, 100, 500, 500), z=i,
                          minimized=True, visible=False) for i in range(3)]
        arranger.plan([m], [glm, tg, notes, *extra], cfg)
        self.assertIsNone(arranger.resolve(tg)[1])  # nothing covers telegram
        self.assertIs(arranger.resolve(glm)[1], extra[0])  # the first one covers glm
        self.assertIsNone(arranger.resolve(extra[0])[1])
        hosts = sorted(arranger.resolve(w)[1].hwnd for w in extra[1:])
        self.assertEqual(hosts, [2, 10])  # the rest spread behind the front windows

    def test_normal_slots_get_the_first_windows(self):
        one = make_win(1, "tidal.exe", self.m1, (100, 100, 800, 800), z=2, minimized=True, visible=False)
        cfg = {"fill_order": ["SAM0BC9"], "slots": {"SAM0BC9": {"{a}": {
            "0": {"program": "tidal.exe", "priority": "low"}, "1": "tidal.exe"}}}}
        arranger.plan([self.m1], [one], cfg)
        self.assertEqual(one.target.zones, (1,))
        self.assertFalse(one.low)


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


class AnyTileDistributionAndCycleTests(unittest.TestCase):
    def setUp(self):
        self.m1 = make_monitor("SAM0BC9", (0, 0, 2000, 1000),
                               [(0, 0, 1000, 1000), (1000, 0, 2000, 1000)])
        self.m2 = make_monitor("DEL4080", (-2000, 0, 0, 1000),
                               [(-2000, 0, -1000, 1000), (-1000, 0, 0, 1000)])

    @staticmethod
    def _buckets(wins: list[arranger.Win]) -> dict[tuple[str, tuple[int, ...]], list[arranger.Win]]:
        """Group windows by resolved (monitor name, zones), ordered front-to-back."""
        groups: dict[tuple[str, tuple[int, ...]], list[arranger.Win]] = {}
        holders = [w for w in wins if w.target is not None]
        for h in holders:
            key = (h.target.mon.name, h.target.zones)
            chain = [h]
            cur = h
            while True:
                nxt = next((w for w in wins if w.under is cur), None)
                if nxt is None:
                    break
                chain.append(nxt)
                cur = nxt
            groups[key] = chain
        return groups

    def test_overflow_distributes_evenly_across_any_tiles_only(self):
        # m1 has 1 marked slot (zone 0: code.exe) + 1 Any tile (zone 1).
        # m2 has 1 marked slot (zone 0: term.exe) + 1 Any tile (zone 1).
        cfg = {
            "fill_order": ["SAM0BC9", "DEL4080"],
            "slots": {
                "SAM0BC9": {"{a}": {"0": "code.exe"}},
                "DEL4080": {"{a}": {"0": "term.exe"}},
            },
        }
        code = make_win(1, "code.exe", self.m1, self.m1.zones[0], z=0, current=(0,))
        term = make_win(2, "term.exe", self.m2, self.m2.zones[0], z=1, current=(0,))
        # 5 unslotted windows (3 share the same process name to ensure they still balance across Any tiles)
        extras = [
            make_win(10, "chrome.exe", self.m1, self.m1.zones[1], z=2, current=(1,)),
            make_win(11, "chrome.exe", self.m2, self.m2.zones[1], z=3, current=(1,)),
            make_win(12, "chrome.exe", self.m1, (100, 100, 500, 500), z=4, minimized=True, visible=False),
            make_win(13, "slack.exe", self.m1, (100, 100, 500, 500), z=5, minimized=True, visible=False),
            make_win(14, "discord.exe", self.m1, (100, 100, 500, 500), z=6, minimized=True, visible=False),
        ]
        wins = [code, term, *extras]
        arranger.plan([self.m1, self.m2], wins, cfg)
        buckets = self._buckets(wins)
        # Marked slots keep only their pinned window
        self.assertEqual(buckets[("SAM0BC9", (0,))], [code])
        self.assertEqual(buckets[("DEL4080", (0,))], [term])
        # The 5 unslotted windows distribute 3 and 2 across the 2 Any tiles
        sizes = sorted(len(buckets[k]) for k in (("SAM0BC9", (1,)), ("DEL4080", (1,))))
        self.assertEqual(sizes, [2, 3])

    def test_rebalances_existing_uneven_stack_across_any_tiles(self):
        cfg = {
            "fill_order": ["SAM0BC9", "DEL4080"],
            "slots": {"SAM0BC9": {"{a}": {"0": "code.exe"}}, "DEL4080": {"{a}": {"0": "term.exe"}}},
        }
        code = make_win(1, "code.exe", self.m1, self.m1.zones[0], z=0, current=(0,))
        term = make_win(2, "term.exe", self.m2, self.m2.zones[0], z=1, current=(0,))
        # All 3 hidden windows are currently stacked behind m1 zone 1 while m2 zone 1 has 0 behind it
        a = make_win(10, "a.exe", self.m1, self.m1.zones[1], z=2, current=(1,))
        b = make_win(11, "b.exe", self.m2, self.m2.zones[1], z=3, current=(1,))
        c = make_win(12, "c.exe", self.m1, self.m1.zones[1], z=4, current=(1,), visible=False)
        d = make_win(13, "d.exe", self.m1, self.m1.zones[1], z=5, current=(1,), visible=False)
        e = make_win(14, "e.exe", self.m1, self.m1.zones[1], z=6, current=(1,), visible=False)
        wins = [code, term, a, b, c, d, e]
        arranger.plan([self.m1, self.m2], wins, cfg)
        buckets = self._buckets(wins)
        sizes = sorted(len(buckets[k]) for k in (("SAM0BC9", (1,)), ("DEL4080", (1,))))
        self.assertEqual(sizes, [2, 3])

    def test_extra_instance_of_slotted_program_uses_any_tile_not_marked_slot(self):
        cfg = {
            "fill_order": ["SAM0BC9"],
            "slots": {"SAM0BC9": {"{a}": {"0": "code.exe"}}},
        }
        c1 = make_win(1, "code.exe", self.m1, self.m1.zones[0], z=0, current=(0,))
        a1 = make_win(2, "notes.exe", self.m1, self.m1.zones[1], z=1, current=(1,))
        c2 = make_win(3, "code.exe", self.m1, (100, 100, 500, 500), z=2, minimized=True, visible=False)
        arranger.plan([self.m1], [c1, a1, c2], cfg)
        self.assertIsNone(arranger.resolve(c1)[1])
        self.assertEqual(arranger.resolve(c2), (a1.target, a1))

    def test_empty_marked_slot_not_chosen_for_overflow_when_any_tile_exists(self):
        # zone 0 is marked for missing app code.exe; zone 1 is Any.
        cfg = {
            "fill_order": ["SAM0BC9"],
            "slots": {"SAM0BC9": {"{a}": {"0": "code.exe"}}},
        }
        w1 = make_win(1, "a.exe", self.m1, self.m1.zones[0], z=0, current=(0,))
        w2 = make_win(2, "b.exe", self.m1, self.m1.zones[1], z=1, current=(1,))
        w3 = make_win(3, "c.exe", self.m1, (100, 100, 500, 500), z=2, minimized=True, visible=False)
        arranger.plan([self.m1], [w1, w2, w3], cfg)
        self.assertEqual(arranger.resolve(w3), (w2.target, w2))

    def _press(self, layout: dict, cfg: dict, cycle: bool, procs: dict[int, str],
               mons: dict[str, arranger.Monitor]) -> dict:
        """One arrange press on a desktop given as {(monitor, zones): [hwnd front-to-back]};
        returns the planned desktop in the same form."""
        wins, z = [], 0
        for (mon, zones), stack in layout.items():
            m = mons[mon]
            for i, h in enumerate(stack):
                wins.append(make_win(h, procs[h], m, m.placement_rect(zones), z=z,
                                     current=zones, visible=(i == 0)))
                z += 1
        arranger.plan(list(mons.values()), wins, cfg, cycle=cycle)
        return {k: [w.hwnd for w in v] for k, v in self._buckets(wins).items()}

    def test_cycle_rotates_windows_of_the_same_program_only(self):
        # zone 0 is explorer's slot, zone 1 an Any tile with notes in front and
        # two more explorer windows behind it
        cfg = {"fill_order": ["SAM0BC9"], "slots": {"SAM0BC9": {"{a}": {"0": "explorer.exe"}}}}
        procs = {1: "explorer.exe", 2: "notes.exe", 3: "explorer.exe", 4: "explorer.exe"}
        mons = {"SAM0BC9": self.m1}
        desk = {("SAM0BC9", (0,)): [1], ("SAM0BC9", (1,)): [2, 3, 4]}
        first = self._press(desk, cfg, False, procs, mons)
        self.assertEqual(first, desk)  # the first press only tidies
        seen = []
        for _ in range(3):
            desk = self._press(desk, cfg, True, procs, mons)
            self.assertEqual(desk[("SAM0BC9", (1,))][0], 2)  # notes stays in front
            seen.append(desk[("SAM0BC9", (0,))][0])
        self.assertEqual(seen, [4, 3, 1])  # each explorer window comes forward in turn

    def test_cycle_leaves_a_stack_of_different_programs_alone(self):
        cfg = {"fill_order": ["SAM0BC9"], "slots": {"SAM0BC9": {"{a}": {"0": "pinned.exe"}}}}
        procs = {1: "pinned.exe", 10: "a.exe", 11: "b.exe", 12: "c.exe"}
        desk = {("SAM0BC9", (0,)): [1], ("SAM0BC9", (1,)): [10, 11, 12]}
        self.assertEqual(self._press(desk, cfg, True, procs, {"SAM0BC9": self.m1}), desk)

    def test_cycle_swaps_one_programs_windows_across_monitors(self):
        cfg = {"fill_order": ["SAM0BC9", "DEL4080"],
               "slots": {"SAM0BC9": {"{a}": {"0": "code.exe", "1": "code.exe"}},
                         "DEL4080": {"{a}": {"0": "code.exe"}}}}
        procs = {1: "code.exe", 2: "code.exe", 3: "code.exe", 4: "notes.exe"}
        mons = {"SAM0BC9": self.m1, "DEL4080": self.m2}
        desk = {("SAM0BC9", (0,)): [1], ("SAM0BC9", (1,)): [2], ("DEL4080", (0,)): [3],
                ("DEL4080", (1,)): [4]}
        after = self._press(desk, cfg, True, procs, mons)
        # places in monitor order (DEL4080 is on the left): DEL 0, SAM 0, SAM 1
        self.assertEqual(after, {("DEL4080", (0,)): [2], ("SAM0BC9", (0,)): [3],
                                 ("SAM0BC9", (1,)): [1], ("DEL4080", (1,)): [4]})

    def test_cycle_focuses_the_window_that_takes_the_active_ones_place(self):
        cfg = {"fill_order": ["SAM0BC9"], "slots": {"SAM0BC9": {"{a}": {"0": "explorer.exe"}}}}
        e1 = make_win(10, "explorer.exe", self.m1, self.m1.zones[0], z=0, current=(0,), active=True)
        n = make_win(11, "notes.exe", self.m1, self.m1.zones[1], z=1, current=(1,))
        e2 = make_win(12, "explorer.exe", self.m1, self.m1.zones[1], z=2, current=(1,), visible=False)
        with mock.patch.object(arranger, "load_monitors", return_value=[self.m1]),              mock.patch.object(arranger, "load_windows", return_value=[e1, n, e2]),              mock.patch.object(arranger, "move_window", return_value=True) as move,              mock.patch.object(arranger.user32, "GetForegroundWindow", side_effect=[10, 10]),              mock.patch.object(arranger.user32, "IsIconic", return_value=0),              mock.patch.object(arranger.user32, "SetWindowPos", return_value=1) as swp,              mock.patch.object(arranger.user32, "SetForegroundWindow") as set_fg:
            arranger.arrange(cfg, dry_run=False, cycle=True)
        self.assertEqual(sorted(c.args[0].hwnd for c in move.call_args_list), [10, 12])
        self.assertEqual([(c.args[0], c.args[1]) for c in swp.call_args_list], [(10, 11)])
        set_fg.assert_called_once_with(12)

    def test_cycle_keeps_the_active_window_on_top_when_asked(self):
        cfg = {"fill_order": ["SAM0BC9"], "slots": {"SAM0BC9": {"{a}": {"0": "explorer.exe"}}}}

        def wins():
            e1 = make_win(10, "explorer.exe", self.m1, self.m1.zones[0], z=0, current=(0,),
                          active=True)
            n = make_win(11, "notes.exe", self.m1, self.m1.zones[1], z=1, current=(1,))
            e2 = make_win(12, "explorer.exe", self.m1, self.m1.zones[1], z=2, current=(1,),
                          visible=False)
            e3 = make_win(13, "explorer.exe", self.m1, self.m1.zones[1], z=3, current=(1,),
                          visible=False)
            return e1, n, e2, e3

        e1, n, e2, e3 = wins()
        arranger.plan([self.m1], [e1, n, e2, e3], cfg, cycle=True)
        self.assertIsNotNone(arranger.resolve(e1)[1])  # by default the active one rotates too
        e1, n, e2, e3 = wins()
        arranger.plan([self.m1], [e1, n, e2, e3], cfg, cycle=True, keep_active=True)
        self.assertEqual((e1.target.mon, e1.target.zones), (self.m1, (0,)))
        self.assertIsNone(arranger.resolve(e1)[1])  # still in its tile, in front
        # the other explorer windows trade places among themselves, behind notes
        self.assertIsNone(n.under)
        self.assertEqual((e3.under, e2.under), (n, e3))

    def test_cycle_does_not_bury_newly_snapped_active_floating_window(self):
        cfg = {"fill_order": ["SAM0BC9"]}
        active = make_win(10, "new.exe", self.m1, (100, 100, 600, 600),
                          z=0, current=None, visible=True, active=True)
        a = make_win(11, "a.exe", self.m1, self.m1.zones[0], z=1, current=(0,))
        b = make_win(12, "b.exe", self.m1, self.m1.zones[1], z=2, current=(1,))
        wins = [active, a, b]
        arranger.plan([self.m1], wins, cfg, cycle=True)
        # Active window stays on top of the tile it just snapped into
        self.assertIsNone(arranger.resolve(active)[1])
        self.assertIs(active.target.mon, self.m1)



class MemoryPlanTests(unittest.TestCase):
    """Usage, homes and learned places from window_memory, as the planner sees them."""

    def setUp(self):
        self.a = make_monitor("A", (0, 0, 3000, 1000),
                              [(0, 0, 1000, 1000), (1000, 0, 2000, 1000), (2000, 0, 3000, 1000)])
        self.b = make_monitor("B", (3000, 0, 5000, 1000),
                              [(3000, 0, 4000, 1000), (4000, 0, 5000, 1000)])
        self.cfg = {"fill_order": ["A", "B"]}

    def minimized(self, hwnd, proc="x.exe", **kw):
        return make_win(hwnd, proc, self.a, (10, 10, 500, 500), visible=False, minimized=True, **kw)

    def test_window_goes_home(self):
        w = self.minimized(1)
        w.home = (self.b, (1,))
        arranger.plan([self.a, self.b], [w], self.cfg)
        self.assertEqual((w.target.mon, w.target.zones), (self.b, (1,)))

    def test_learned_block_taken_whole_when_free(self):
        w = self.minimized(1)
        w.learned = [(self.a, (1, 2))]
        arranger.plan([self.a, self.b], [w], self.cfg)
        self.assertEqual((w.target.mon, w.target.zones), (self.a, (1, 2)))

    def test_learned_block_partly_taken_gives_one_free_zone_of_it(self):
        other = make_win(2, "o.exe", self.a, (1000, 0, 2000, 1000), current=(1,))
        w = self.minimized(1)
        w.learned = [(self.a, (1, 2))]
        arranger.plan([self.a, self.b], [other, w], self.cfg)
        self.assertEqual((w.target.mon, w.target.zones), (self.a, (2,)))

    def test_home_beats_rule_beats_learned(self):
        w = self.minimized(1, prefer=["A"])
        w.prefer_zones = [2]
        w.learned = [(self.a, (0,))]
        arranger.plan([self.a, self.b], [w], self.cfg)
        self.assertEqual(w.target.zones, (2,))
        w2 = self.minimized(1, prefer=["A"])
        w2.prefer_zones = [2]
        w2.home = (self.a, (1,))
        arranger.plan([self.a, self.b], [w2], self.cfg)
        self.assertEqual(w2.target.zones, (1,))

    def test_busier_window_is_placed_first(self):
        mon = make_monitor("M", (0, 0, 1000, 1000), [(0, 0, 1000, 1000)])
        idle = make_win(1, "idle.exe", mon, (0, 0, 10, 10), z=0, visible=False, minimized=True)
        busy = make_win(2, "busy.exe", mon, (0, 0, 10, 10), z=1, visible=False, minimized=True)
        busy.usage = 300
        arranger.plan([mon], [idle, busy], {"fill_order": ["M"]})
        self.assertIsNotNone(busy.target)
        self.assertIs(arranger.resolve(idle)[1], busy)

    def test_much_busier_window_covers_idle_one_of_same_priority(self):
        mon = make_monitor("M", (0, 0, 1000, 1000), [(0, 0, 1000, 1000)])
        settled = make_win(1, "idle.exe", mon, (0, 0, 1000, 1000), z=0, current=(0,))
        busy = make_win(2, "busy.exe", mon, (0, 0, 10, 10), z=1, visible=False, minimized=True)
        busy.usage = 300
        arranger.plan([mon], [settled, busy], {"fill_order": ["M"]})
        self.assertIsNotNone(busy.target)
        self.assertIs(arranger.resolve(settled)[1], busy)  # stays put, behind
        # slightly busier is not enough: it goes behind instead
        settled.usage, busy.usage = 200, 300
        settled.target = busy.target = settled.under = busy.under = None
        arranger.plan([mon], [settled, busy], {"fill_order": ["M"]})
        self.assertIs(arranger.resolve(busy)[1], settled)

    def test_busier_window_of_a_program_gets_its_slot(self):
        cfg = {"fill_order": ["A"], "slots": {"A": {"{a}": {"0": "code.exe"}}}}
        top = self.minimized(1, "code.exe", z=0)
        busy = self.minimized(2, "code.exe", z=1)
        busy.usage = 120
        arranger.plan([self.a], [top, busy], cfg)
        self.assertEqual(busy.target.zones, (0,))
        self.assertTrue(busy.pinned)
        self.assertFalse(top.pinned)

    def test_homes_lists_final_places(self):
        w = self.minimized(1)
        arranger.plan([self.a, self.b], [w], self.cfg)
        self.assertEqual(arranger.homes([w]), [(1, "x.exe", ("A", "{a}", w.target.zones))])


class PlanNewTests(unittest.TestCase):
    def setUp(self):
        self.a = make_monitor("A", (0, 0, 3000, 1000),
                              [(0, 0, 1000, 1000), (1000, 0, 2000, 1000), (2000, 0, 3000, 1000)])
        self.b = make_monitor("B", (3000, 0, 4000, 1000), [(3000, 0, 4000, 1000)],
                              spans={"1": "max"})
        self.mons = [self.a, self.b]
        self.cfg = {"fill_order": ["A", "B"]}

    def new(self, proc="new.exe", frame=(100, 100, 600, 600), mon=None, **kw):
        return make_win(99, proc, mon or self.a, frame, active=True, **kw)

    def zone(self, hwnd, z, proc="o.exe"):
        r = self.a.zones[z]
        return make_win(hwnd, proc, self.a, r, current=(z,))

    def place(self, w, others, cfg=None):
        return arranger.plan_new(self.mons, [w, *others], cfg or self.cfg, w)

    def test_free_zone_nearest_on_own_monitor(self):
        p = self.place(self.new(frame=(1900, 100, 2900, 900)), [self.zone(1, 0)])
        self.assertEqual((p.mon, p.zones), (self.a, (2,)))

    def test_leaves_a_window_alone_in_a_zone(self):
        w = self.new(frame=self.a.zones[1], current=(1,))
        self.assertIsNone(self.place(w, [self.zone(1, 0)]))

    def test_leaves_maximized_window(self):
        self.assertIsNone(self.place(self.new(maximized=True), []))

    def test_moves_out_of_a_taken_zone(self):
        w = self.new(frame=self.a.zones[0], current=(0,))
        p = self.place(w, [self.zone(1, 0)])
        self.assertEqual(p.zones, (1,))

    def test_own_slot_first_even_on_another_monitor(self):
        cfg = {**self.cfg, "slots": {"B": {"{a}": {"0": "new.exe"}}}}
        p = self.place(self.new(), [], cfg)
        self.assertEqual((p.mon, p.zones, p.maximize), (self.b, (0,), False))

    def test_avoids_another_programs_empty_slot(self):
        cfg = {**self.cfg, "slots": {"A": {"{a}": {"0": "code.exe"}}}}
        p = self.place(self.new(frame=(10, 10, 500, 500)), [], cfg)
        self.assertEqual(p.zones, (1,))

    def test_learned_block(self):
        w = self.new()
        w.learned = [(self.a, (1, 2))]
        p = self.place(w, [self.zone(1, 0)])
        self.assertEqual(p.zones, (1, 2))

    def test_empty_monitor_with_spans(self):
        others = [self.zone(i, i) for i in range(3)]
        p = self.place(self.new(), others)
        self.assertEqual((p.mon, p.maximize), (self.b, True))

    def test_nothing_free_covers_low_slot_on_own_monitor(self):
        cfg = {**self.cfg, "slots": {"A": {"{a}": {"0": "o.exe", "2": {"program": "glm.exe",
                                                                      "priority": "low"}}}}}
        others = [self.zone(1, 0), self.zone(2, 1, "p.exe"), self.zone(3, 2, "glm.exe"),
                  make_win(4, "q.exe", self.b, (3000, 0, 4000, 1000), current=(0,))]
        p = self.place(self.new(frame=(10, 10, 900, 900)), others, cfg)
        self.assertEqual((p.mon, p.zones), (self.a, (2,)))


class SnapUpTests(unittest.TestCase):
    """The snap-up key: zone above -> Win+Up, top zone -> maximize, maximized -> bottom."""

    ROWS = [(0, 0, 1440, 800), (0, 800, 1440, 1600), (0, 1600, 1440, 2520)]  # Vertical 3
    HALVES = [(0, 0, 1280, 1400), (1280, 0, 2560, 1400)]

    def test_zone_above_lets_fancyzones_move_it(self):
        self.assertEqual(arranger.snap_up_step(self.ROWS, self.ROWS[2], False), ("keys", None))
        self.assertEqual(arranger.snap_up_step(self.ROWS, self.ROWS[1], False), ("keys", None))

    def test_top_zone_maximizes(self):
        self.assertEqual(arranger.snap_up_step(self.ROWS, self.ROWS[0], False), ("maximize", None))
        self.assertEqual(arranger.snap_up_step(self.HALVES, self.HALVES[1], False),
                         ("maximize", None))

    def test_maximized_goes_to_bottom_zone_below_it(self):
        full = (0, 0, 1440, 2520)
        self.assertEqual(arranger.snap_up_step(self.ROWS, full, True, self.ROWS[0]),
                         ("move", self.ROWS[2]))
        self.assertEqual(arranger.snap_up_step(self.HALVES, (0, 0, 2560, 1400), True,
                                               self.HALVES[1]), ("move", self.HALVES[1]))

    def test_no_zones_keeps_windows_behaviour(self):
        self.assertEqual(arranger.snap_up_step([], (0, 0, 10, 10), False), ("keys", None))


if __name__ == "__main__":
    unittest.main()
