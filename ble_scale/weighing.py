"""Decide what counts as a new weighing during one connection.

Seen on a real scale: results queue up inside it and are all sent on the next
connection. They are dated, except when the weighing ended before the scale
got the time from us. As stepping on is what wakes the scale, the last undated
result of a connection is the current weighing; earlier ones have an unknown
date. If no result comes at all, the settled live weight is used.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List, Optional

AGREE_KG = 0.5
STABLE_COUNT = 3
STABLE_KG = 0.1
# The live weight streams several times a second while someone is on the scale.
GAP_SECONDS = 3.0
# After it stops, wait this long for a dated result before using the live weight.
RESULT_SECONDS = 12.0


@dataclass
class Weighing:
    identity: str
    time: float
    weight: float
    resistance: Optional[float]
    trusted: bool
    note: str = ""


class Collector:
    """Feed it one connection's reports; call poll() regularly and finish() at the end."""

    def __init__(self, is_known: Callable[[str], bool]):
        self._is_known = is_known
        self._live: List[float] = []
        self._live_at = 0.0
        self._results: List[float] = []  # trusted weights since the live weight began
        self._undated: Optional[Weighing] = None
        self._undated_at = 0.0

    def add(self, values: dict, timestamp, serial, now: float) -> List[Weighing]:
        found: List[Weighing] = []
        if "live_weight_kg" in values:
            if self._live and now - self._live_at > GAP_SECONDS:
                found += self.finish()
            self._live.append(values["live_weight_kg"])
            self._live_at = now
        weight = values.get("weight_kg")
        if not weight:
            return found
        resistance = values.get("BR", values.get("body_r")) or None
        when = f"t{timestamp:.0f}" if timestamp else f"s{serial}"
        identity = f"{when}:{weight}:{resistance}"
        if self._is_known(identity) or (self._undated and self._undated.identity == identity):
            return found
        if self._undated:  # not the last one after all
            old, self._undated = self._undated, None
            old.trusted, old.note = False, "Stored by the scale without a date"
            found.append(old)
        result = Weighing(identity, timestamp or now, weight, resistance, True)
        if timestamp:
            self._results.append(weight)
            found.append(result)
        else:
            self._undated, self._undated_at = result, now
        return found

    def poll(self, now: float) -> List[Weighing]:
        found = []
        if self._undated and now - self._undated_at > GAP_SECONDS:
            found += self._take_undated()
        if self._live and now - self._live_at > RESULT_SECONDS:
            found += self.finish()
        return found

    def finish(self) -> List[Weighing]:
        """Close the current weighing, using its settled live weight if needed."""
        found, settled = self._take_undated(), self._settled()
        if settled and not any(abs(w - settled) <= AGREE_KG for w in self._results):
            found.append(Weighing(f"l{self._live_at:.0f}:{settled}", self._live_at, settled, None, True))
        self._live, self._results = [], []
        return found

    def _take_undated(self) -> List[Weighing]:
        result, self._undated = self._undated, None
        if not result:
            return []
        settled = self._settled()
        if settled and abs(result.weight - settled) > AGREE_KG:
            result.trusted, result.note = False, "Does not match the live weight, so it may be an old result"
        else:
            self._results.append(result.weight)
        return [result]

    def _settled(self) -> Optional[float]:
        last = self._live[-STABLE_COUNT:]
        if len(last) < STABLE_COUNT or max(last) - min(last) > STABLE_KG + 1e-9 or last[-1] <= 0:
            return None
        return last[-1]
