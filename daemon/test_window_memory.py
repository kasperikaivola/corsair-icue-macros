"""Tests for window_memory.py and window_events.py (no hooks, no real windows).

Run from this folder:  .venv\\Scripts\\python -m unittest test_window_memory
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import window_events as we
import window_memory as wm
from test_arranger import make_monitor, make_win


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class UsageTests(unittest.TestCase):
    def test_time_in_front_counts_and_halves(self):
        clock = Clock()
        m = wm.WindowMemory(clock=clock, usage_half_life_s=100)
        m.focused(1, "a.exe")
        clock.t += 50
        self.assertAlmostEqual(m.usage(1), 50)  # still in front
        m.focused(2, "b.exe")
        clock.t += 100
        self.assertAlmostEqual(m.usage(1), 25)  # one half-life later
        self.assertAlmostEqual(m.usage(2), 100)
        self.assertEqual(m.usage(3), 0)

    def test_forget_drops_everything(self):
        m = wm.WindowMemory(clock=Clock())
        m.focused(1, "a.exe")
        m.user_placed(1, "a.exe", ("MON", "{a}", (0,)))
        m.forget(1)
        self.assertEqual(m.usage(1), 0)
        self.assertIsNone(m.user_moved(1))

    def test_reused_handle_starts_from_zero(self):
        clock = Clock()
        m = wm.WindowMemory(clock=clock)
        m.focused(1, "a.exe")
        clock.t += 100
        m.focused(1, "b.exe")  # handle now belongs to another program
        clock.t += 1
        self.assertAlmostEqual(m.usage(1), 1, places=3)


class LearningTests(unittest.TestCase):
    PLACE = ("MON", "{a}", (1,))

    def test_one_placement_is_not_a_habit_two_are(self):
        m = wm.WindowMemory(clock=Clock())
        m.user_placed(1, "Code.exe", self.PLACE)
        self.assertEqual(m.learned("code.exe"), [])
        m.user_placed(2, "code.exe", self.PLACE)
        self.assertEqual(m.learned("CODE.EXE"), [self.PLACE])

    def test_old_habits_fade(self):
        clock = Clock()
        m = wm.WindowMemory(clock=clock, learn_half_life_s=100)
        m.user_placed(1, "a.exe", self.PLACE)
        m.user_placed(1, "a.exe", self.PLACE)
        clock.t += 100  # score 2 -> 1
        self.assertEqual(m.learned("a.exe"), [])

    def test_strongest_first(self):
        m = wm.WindowMemory(clock=Clock())
        other = ("MON", "{a}", (0, 1))
        for place in (self.PLACE, other, other, self.PLACE, other):
            m.user_placed(1, "a.exe", place)
        self.assertEqual(m.learned("a.exe"), [other, self.PLACE])

    def test_floating_clears_home_but_records_the_move(self):
        clock = Clock()
        m = wm.WindowMemory(clock=clock)
        m.placed([(1, "a.exe", self.PLACE)])
        self.assertIsNone(m.user_moved(1))
        m.user_placed(1, "a.exe", None)
        self.assertEqual(m.user_moved(1), clock.t)
        self.assertNotIn(1, m._homes)

    def test_arranger_placements_are_homes_not_habits(self):
        m = wm.WindowMemory(clock=Clock())
        for _ in range(3):
            m.placed([(1, "a.exe", self.PLACE)])
        self.assertEqual(m.learned("a.exe"), [])


class AnnotateTests(unittest.TestCase):
    def setUp(self):
        self.mon = make_monitor("MON", (0, 0, 200, 100), [(0, 0, 100, 100), (100, 0, 200, 100)])
        self.off = make_monitor("OFF", (200, 0, 300, 100), [(200, 0, 300, 100)], managed=False)
        self.m = wm.WindowMemory(clock=Clock())

    def test_home_and_learned_resolve_to_monitors(self):
        w = make_win(1, "a.exe", self.mon, (0, 0, 100, 100))
        self.m.placed([(1, "a.exe", ("MON", "{a}", (1,)))])
        for _ in range(2):
            self.m.user_placed(9, "a.exe", ("MON", "{a}", (0, 1)))
        self.m.annotate([w], [self.mon, self.off])
        # the user's drag made zones 0+1 window 9's home, not window 1's
        self.assertEqual(w.home, (self.mon, (1,)))
        self.assertEqual(w.learned, [(self.mon, (0, 1))])

    def test_other_layout_unmanaged_monitor_or_bad_zone_are_ignored(self):
        w = make_win(1, "a.exe", self.mon, (0, 0, 100, 100))
        for place in (("MON", "{other}", (0,)), ("OFF", "{a}", (0,)), ("MON", "{a}", (5,))):
            self.m.placed([(1, "a.exe", place)])
            self.m.annotate([w], [self.mon, self.off])
            self.assertIsNone(w.home, place)

    def test_handle_now_owned_by_another_program(self):
        w = make_win(1, "b.exe", self.mon, (0, 0, 100, 100))
        self.m.placed([(1, "a.exe", ("MON", "{a}", (0,)))])
        self.m.focused(1, "a.exe")
        self.m.annotate([w], [self.mon])
        self.assertIsNone(w.home)
        self.assertEqual(w.usage, 0)


class PersistenceTests(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "mem.json"
            clock = Clock()
            m = wm.WindowMemory(path, clock=clock)
            m.focused(1, "a.exe")
            clock.t += 30
            m.user_placed(1, "a.exe", ("MON", "{a}", (0, 1)))
            m.user_placed(1, "a.exe", ("MON", "{a}", (0, 1)))
            m.save(force=True)
            n = wm.WindowMemory(path, clock=clock)
            self.assertEqual(n.learned("a.exe"), [("MON", "{a}", (0, 1))])
            self.assertEqual(n._homes[1], ("a.exe", ("MON", "{a}", (0, 1))))
            self.assertAlmostEqual(n.usage(1), 30)
            self.assertEqual(n.user_moved(1), clock.t)

    def test_save_is_throttled_unless_forced(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "mem.json"
            clock = Clock()
            m = wm.WindowMemory(path, clock=clock)
            m.focused(1, "a.exe")
            m.save()
            self.assertTrue(path.exists())
            first = path.read_text()
            m.focused(2, "b.exe")
            m.save()  # within SAVE_EVERY_S
            self.assertEqual(path.read_text(), first)
            m.save(force=True)
            self.assertNotEqual(path.read_text(), first)

    def test_corrupt_file_starts_empty(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "mem.json"
            for text in ("{not json", json.dumps({"learned": {"a": [{"zones": "x"}]}})):
                path.write_text(text)
                with self.assertLogs("gkeys.memory", "WARNING"):
                    m = wm.WindowMemory(path)
                self.assertEqual(m.learned("a"), [])


class EventTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock(0.0)
        self.calls: list[tuple[str, int]] = []
        self.ev = we.WindowEvents(
            on_focus=lambda h: self.calls.append(("focus", h)),
            on_moved=lambda h: self.calls.append(("moved", h)),
            on_new=lambda h: self.calls.append(("new", h)),
            on_closed=lambda h: self.calls.append(("closed", h)),
            settle_s=1.0, new_delay_s=1.0, fresh_s=3.0, clock=self.clock,
            is_top_level=lambda h: h < 100, known={1, 2})
        self.ev._known = {1, 2}

    def at(self, t: float, *events):
        self.clock.t = t
        for e in events:
            self.ev.handle(*e)
        self.ev.due()

    def test_moves_settle_once(self):
        self.at(0, (we.EVENT_OBJECT_LOCATIONCHANGE, 1))
        self.at(0.5, (we.EVENT_OBJECT_LOCATIONCHANGE, 1))  # still being dragged
        self.at(1.2)
        self.assertEqual(self.calls, [])
        self.at(1.6)
        self.assertEqual(self.calls, [("moved", 1)])
        self.at(5)
        self.assertEqual(self.calls, [("moved", 1)])

    def test_child_windows_are_ignored(self):
        self.at(0, (we.EVENT_OBJECT_LOCATIONCHANGE, 500), (we.EVENT_OBJECT_SHOW, 501))
        self.at(5)
        self.assertEqual(self.calls, [])

    def test_new_window_once_and_its_opening_moves_are_not_the_users(self):
        self.at(0, (we.EVENT_OBJECT_SHOW, 7), (we.EVENT_OBJECT_LOCATIONCHANGE, 7))
        self.at(1.0)
        self.assertEqual(self.calls, [("new", 7)])
        self.at(1.5, (we.EVENT_OBJECT_LOCATIONCHANGE, 7))  # we placed it
        self.at(2.6)
        self.at(3.0, (we.EVENT_OBJECT_SHOW, 7))  # shown again: not new
        self.assertEqual(self.calls, [("new", 7)])
        self.at(5, (we.EVENT_OBJECT_LOCATIONCHANGE, 7))  # later: the user's
        self.at(6.1)
        self.assertEqual(self.calls, [("new", 7), ("moved", 7)])

    def test_windows_that_existed_are_not_new(self):
        self.at(0, (we.EVENT_OBJECT_SHOW, 1))
        self.at(5)
        self.assertEqual(self.calls, [])

    def test_closed_window_is_forgotten_and_its_handle_may_be_new_again(self):
        self.at(0, (we.EVENT_OBJECT_LOCATIONCHANGE, 1), (we.EVENT_OBJECT_DESTROY, 1))
        self.at(5)
        self.assertEqual(self.calls, [("closed", 1)])
        self.at(6, (we.EVENT_OBJECT_SHOW, 1))
        self.at(7)
        self.assertEqual(self.calls, [("closed", 1), ("new", 1)])

    def test_focus_reports_root_owner(self):
        with mock.patch.object(we.user32, "GetAncestor", return_value=2):
            self.at(0, (we.EVENT_SYSTEM_FOREGROUND, 55))
        self.assertEqual(self.calls, [("focus", 2)])

    def test_a_failing_handler_does_not_stop_the_rest(self):
        self.ev.on_new = mock.Mock(side_effect=RuntimeError("boom"))
        self.at(0, (we.EVENT_OBJECT_SHOW, 7), (we.EVENT_OBJECT_SHOW, 8))
        with self.assertLogs("gkeys.events", "ERROR"):
            self.at(1)
        self.assertEqual(self.ev.on_new.call_count, 2)


if __name__ == "__main__":
    unittest.main()
