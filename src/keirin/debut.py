"""Riders who have just made their debut (デビューしたばかりの新人). See docs/prediction.md.

Before their first ordinary race the new riders of a year race one another only (the rookie
series of May and June). The card then shows what they did against riders as strong as
themselves, and the ratings cannot tell how the whole class of the year stands against
everybody else: both put a new man too low when he joins the others in July. Nobody of his
kind is in the 120 days the model learns from either, so the correction is a number set from
the class of the year before: his rating is raised by RISE at first, and by nothing from his
SPAN-th ordinary race on.
"""

from __future__ import annotations

import csv
from bisect import bisect_left
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

SPAN = 12  # ordinary races until the rating of a new rider is left alone
RISE = 2.0  # of the log strength before the first one; fitted on the class of 2025


def is_own(terms: list[Any]) -> bool:
    """Everybody in the race is of the same class of the school (期別)."""
    return len(terms) >= 3 and bool(terms[0]) and len(set(terms)) == 1


def by_race(path: Path, names: tuple[str, ...]) -> dict[tuple[str, str], list[tuple[str, ...]]]:
    """The columns `names` of the riders of every race, (venue_code, race_no), of a day."""
    races: dict[tuple[str, str], list[tuple[str, ...]]] = defaultdict(list)
    with path.open(encoding="utf-8", newline="") as f:
        rows = csv.reader(f)
        at = {name: i for i, name in enumerate(next(rows, []))}
        venue, race, *read = (at[n] for n in ("venue_code", "race_no", *names))
        for row in rows:
            races[row[venue], row[race]].append(tuple(row[i] for i in read))
    return races


class Debuts:
    """The first ordinary races of every rider known from a race among their own class."""

    def __init__(self, own: dict[str, date], ordinary: dict[str, list[date]]) -> None:
        self._own = own  # racer_id -> the first such race
        self._ordinary = {r: sorted(ordinary.get(r, []))[:SPAN] for r in own}

    @classmethod
    def from_tables(cls, data_dir: Path) -> Debuts:
        own: dict[str, date] = {}
        ordinary: dict[str, list[date]] = defaultdict(list)
        for path in sorted((data_dir / "tables" / "entries").glob("*/*.csv")):
            day = date.fromisoformat(path.stem)
            races = by_race(path, ("racer_id", "term", "finish_pos"))
            for riders in races.values():
                among_themselves = is_own([term for _, term, _ in riders])
                for rider, _, place in riders:
                    if among_themselves:
                        own.setdefault(rider, day)
                    elif place and len(ordinary[rider]) < SPAN:  # the days come in order
                        ordinary[rider].append(day)
        return cls(own, ordinary)

    def ordinary(self, racer_id: str | None, day: date | None = None) -> int:
        """Ordinary races finished before `day` (None: all collected), SPAN at most; SPAN as
        well for a rider not known to be new."""
        first = self._own.get(racer_id or "")
        if first is None or (day is not None and first >= day):
            return SPAN
        days = self._ordinary[racer_id]
        return len(days) if day is None else bisect_left(days, day)

    def rise(self, racer_id: str | None, day: date | None = None) -> float:
        """What to add to the rating of the rider in an ordinary race of `day`."""
        return RISE * (1 - self.ordinary(racer_id, day) / SPAN)

    def rises(self, riders: list[dict[str, Any]], day: date | None = None) -> list[float]:
        """`rise` of every rider of a race; nothing in a race among their own class. There
        somebody in his very first race is not known to be new yet, and would be left behind
        the rest of the class, who are."""
        if is_own([r.get("term") for r in riders]):
            return [0.0] * len(riders)
        return [self.rise(r.get("racer_id"), day) for r in riders]
