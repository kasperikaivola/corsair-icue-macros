"""What the arranger remembers between presses.

- usage: how long each window has been in front lately (seconds, halving every
  `usage_half_life_s`). The planner places busier windows first and lets a much
  busier window cover an idle one of the same priority.
- homes: the zone block each window was last put in, by the user or by the arranger.
  A window that has to move goes back there if it can.
- learned: where the user puts each program's windows themselves (a drag or snap
  into a zone block), per monitor and FancyZones layout. Scores halve every
  `learn_half_life_s`; a place counts once its score reaches `min_score`.

Window handles survive a daemon restart, so homes and usage are saved too, with
the program name to catch a handle Windows has given to another window since.
The planner only reads Win fields that `annotate` fills in; nothing here knows
about Win32.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from pathlib import Path

log = logging.getLogger("gkeys.memory")

USAGE_HALF_LIFE_S = 15 * 60
LEARN_HALF_LIFE_S = 7 * 24 * 3600
LEARN_MIN_SCORE = 1.5  # one placement is a whim, two recent ones a habit
MAX_PLACES = 6  # learned places kept per program
SAVE_EVERY_S = 30.0

Place = tuple[str, str, tuple[int, ...]]  # monitor name, layout id, zones


def _decay(value: float, dt: float, half_life: float) -> float:
    return value * math.pow(0.5, max(0.0, dt) / half_life) if half_life > 0 else value


class WindowMemory:
    def __init__(self, path: Path | None = None, *, clock=time.time,
                 usage_half_life_s: float = USAGE_HALF_LIFE_S,
                 learn_half_life_s: float = LEARN_HALF_LIFE_S,
                 min_score: float = LEARN_MIN_SCORE):
        self.path, self.clock = path, clock
        self.usage_half_life_s = usage_half_life_s
        self.learn_half_life_s = learn_half_life_s
        self.min_score = min_score
        self.lock = threading.Lock()
        self._usage: dict[int, list] = {}  # hwnd -> [process, score, as of]
        self._front: tuple[int, float] | None = None  # window in front, since
        self._homes: dict[int, tuple[str, Place]] = {}  # hwnd -> (process, place)
        self._moved: dict[int, float] = {}  # hwnd -> when the user last moved it
        self._learned: dict[str, list[dict]] = {}  # program -> places with score and time
        self._dirty = False
        self._saved_at = 0.0
        self.load()

    # ---- events ----------------------------------------------------------------

    def focused(self, hwnd: int, process: str) -> None:
        """hwnd came to the front (0: nothing is)."""
        now = self.clock()
        with self.lock:
            self._close_front(now)
            if hwnd:
                entry = self._usage.get(hwnd)
                if entry is None or entry[0] != process.lower():
                    self._usage[hwnd] = [process.lower(), 0.0, now]
                self._front = (hwnd, now)
            self._dirty = True

    def _close_front(self, now: float) -> None:
        if self._front is None:
            return
        hwnd, since = self._front
        if entry := self._usage.get(hwnd):
            entry[1] = _decay(entry[1], now - entry[2], self.usage_half_life_s) + max(0.0, now - since)
            entry[2] = now
        self._front = None

    def forget(self, hwnd: int) -> None:
        """The window is gone."""
        with self.lock:
            if self._front and self._front[0] == hwnd:
                self._front = None
            for d in (self._usage, self._homes, self._moved):
                d.pop(hwnd, None)
            self._dirty = True

    def user_placed(self, hwnd: int, process: str, place: Place | None) -> None:
        """The user moved hwnd; place = the zone block it fills now, or None (floating)."""
        now = self.clock()
        program = process.lower()
        with self.lock:
            self._moved[hwnd] = now
            if place is None:
                self._homes.pop(hwnd, None)
            else:
                self._homes[hwnd] = (program, place)
                self._learn(program, place, now)
            self._dirty = True

    def placed(self, entries) -> None:
        """The arranger put windows somewhere: [(hwnd, process, place)]. Homes only:
        our own moves teach nothing about the user's habits."""
        with self.lock:
            for hwnd, process, place in entries:
                self._homes[hwnd] = (process.lower(), place)
            self._dirty = True

    def _learn(self, program: str, place: Place, now: float) -> None:
        places = self._learned.setdefault(program, [])
        mon, layout, zones = place
        for p in places:
            p["score"] = _decay(p["score"], now - p["time"], self.learn_half_life_s)
            p["time"] = now
        hit = next((p for p in places if (p["monitor"], p["layout"], tuple(p["zones"])) == place), None)
        if hit is None:
            hit = {"monitor": mon, "layout": layout, "zones": list(zones), "score": 0.0, "time": now}
            places.append(hit)
        hit["score"] += 1.0
        places.sort(key=lambda p: -p["score"])
        del places[MAX_PLACES:]
        log.info("learned: %s -> %s zone %s (score %.1f)", program, mon,
                 "+".join(str(z + 1) for z in zones), hit["score"])

    # ---- queries ---------------------------------------------------------------

    def usage(self, hwnd: int, now: float | None = None) -> float:
        now = self.clock() if now is None else now
        with self.lock:
            entry = self._usage.get(hwnd)
            score = _decay(entry[1], now - entry[2], self.usage_half_life_s) if entry else 0.0
            if self._front and self._front[0] == hwnd:
                score += max(0.0, now - self._front[1])
            return score

    def user_moved(self, hwnd: int) -> float | None:
        with self.lock:
            return self._moved.get(hwnd)

    def learned(self, process: str) -> list[Place]:
        """The program's learned places, strongest first."""
        now = self.clock()
        with self.lock:
            out = []
            for p in self._learned.get(process.lower(), []):
                if _decay(p["score"], now - p["time"], self.learn_half_life_s) >= self.min_score:
                    out.append((p["monitor"], p["layout"], tuple(p["zones"])))
            return out

    def annotate(self, wins, monitors) -> None:
        """Fill in usage, home and learned on the planner's windows. Places on monitors that
        aren't managed now, or with another FancyZones layout, don't count."""
        now = self.clock()
        mons = {}
        for m in monitors:
            if m.managed:
                mons[m.name] = mons.get(m.name) or m

        def resolve(place: Place):
            m = mons.get(place[0])
            if m is None or m.layout_id != place[1] or not place[2]:
                return None
            if any(z >= len(m.zones) or z < 0 for z in place[2]):
                return None
            return m, tuple(place[2])

        for w in wins:
            program = w.process.lower()
            entry = self._usage.get(w.hwnd)
            w.usage = self.usage(w.hwnd, now) if entry and entry[0] == program else 0.0
            home = self._homes.get(w.hwnd)
            w.home = resolve(home[1]) if home and home[0] == program else None
            w.learned = [r for p in self.learned(program) if (r := resolve(p))]

    def describe(self) -> dict:
        """For GET /memory."""
        now = self.clock()
        with self.lock:
            learned = {prog: [{"monitor": p["monitor"], "layout": p["layout"], "zones": p["zones"],
                               "score": round(_decay(p["score"], now - p["time"],
                                                     self.learn_half_life_s), 2)}
                              for p in places]
                       for prog, places in self._learned.items()}
            homes = len(self._homes)
        usage = sorted(((self.usage(h, now), e[0], h) for h, e in list(self._usage.items())),
                       reverse=True)
        return {"learned": learned, "homes": homes,
                "usage": [{"hwnd": h, "process": p, "seconds": round(s)} for s, p, h in usage[:15]]}

    # ---- persistence -----------------------------------------------------------

    def load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            learned = {str(k): [dict(p, zones=[int(z) for z in p["zones"]],
                                     score=float(p["score"]), time=float(p["time"]))
                                for p in v] for k, v in data.get("learned", {}).items()}
            homes = {int(h): (str(e["process"]), (str(e["monitor"]), str(e["layout"]),
                                                  tuple(int(z) for z in e["zones"])))
                     for h, e in data.get("homes", {}).items()}
            usage = {int(h): [str(e[0]), float(e[1]), float(e[2])]
                     for h, e in data.get("usage", {}).items()}
            moved = {int(h): float(t) for h, t in data.get("moved", {}).items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
            log.warning("%s: can't read window memory (%s); starting empty", self.path, e)
            return
        with self.lock:
            self._learned, self._homes, self._usage, self._moved = learned, homes, usage, moved

    def save(self, force: bool = False) -> None:
        """Write if something changed (at most every SAVE_EVERY_S unless forced)."""
        if not self.path:
            return
        now = self.clock()
        with self.lock:
            if not self._dirty or (not force and now - self._saved_at < SAVE_EVERY_S):
                return
            if self._front:  # bank the time in front so far
                hwnd, _ = self._front
                self._close_front(now)
                self._front = (hwnd, now)
            data = {
                "learned": self._learned,
                "homes": {str(h): {"process": p, "monitor": pl[0], "layout": pl[1],
                                   "zones": list(pl[2])} for h, (p, pl) in self._homes.items()},
                "usage": {str(h): e for h, e in self._usage.items()},
                "moved": {str(h): t for h, t in self._moved.items()},
            }
            self._dirty, self._saved_at = False, now
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("%s: can't save window memory (%s)", self.path, e)
