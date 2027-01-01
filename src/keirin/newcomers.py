"""Races with a man whose race score does not show his strength yet. See docs/new-riders-check.md.

The checks behind the laws of keirin-research hold the strength of the riders equal by the race
score (競走得点), which puts a new man far too low. `write_without` copies the tables without the
races such men rode in, so that every check can be run again as it is; `Newcomers` also picks
those races out of an evaluation that has to learn from all of them.
"""

from __future__ import annotations

import csv
import shutil
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Any

from keirin.debut import SPAN, Debuts, by_race, is_own
from keirin.predict import group_of
from keirin.score import window_start
from keirin.storage import TABLES, read_rows, table_path

OWN_DAYS = 120  # the races among their own class are over by then
SETTLED = 60  # days on record before a first race is taken for a debut


def race_classes(data_dir: Path, day: date) -> dict[tuple[str, str], str]:
    rows = read_rows(table_path(data_dir, "races", day))
    return {(r["venue_code"], r["race_no"]): r["race_class"] for r in rows}


class Newcomers:
    """The men whose first race was among their own class of the school, and when the score of
    each of them is not to be trusted: until his SPAN-th ordinary race, and as long as a race of
    that first season is in the window of the score."""

    def __init__(self, debuts: Debuts, own: dict[str, list[date]]) -> None:
        self._debuts = debuts
        self._own = own  # racer_id -> the days of the races among his class after his debut

    @classmethod
    def from_tables(cls, data_dir: Path) -> Newcomers:
        first: dict[str, tuple[date, bool]] = {}  # of every rider: the day, among his class
        own: dict[str, list[date]] = defaultdict(list)
        opening: date | None = None
        for path in sorted((data_dir / "tables" / "entries").glob("*/*.csv")):
            day = date.fromisoformat(path.stem)
            opening = opening or day
            classes = race_classes(data_dir, day)
            for key, riders in by_race(path, ("racer_id", "term")).items():
                among = group_of(classes.get(key)) in ("A", "S") and is_own([t for _, t in riders])
                for rider, _ in riders:
                    debut, new = first.setdefault(rider, (day, among))
                    if not (among and new) or (debut - opening).days < SETTLED:
                        continue
                    if (day - debut).days <= OWN_DAYS:
                        own[rider].append(day)
        return cls(Debuts.from_tables(data_dir), dict(own))

    def _untold(self, racer_id: str, day: date) -> bool:
        own = self._own.get(racer_id)
        if own is None or day <= own[0]:
            return False
        if self._debuts.ordinary(racer_id, day) < SPAN:
            return True
        return any(window_start(day) <= d < day for d in own)

    def among(self, riders: Iterable[str], day: date) -> bool:
        """A race of `day` with such a man, or of new men only."""
        riders = list(riders)
        debuts = [self._own.get(r) for r in riders]
        if debuts and all(own and 0 <= (day - own[0]).days <= OWN_DAYS for own in debuts):
            return True
        return any(self._untold(r, day) for r in riders)


def _kind(race_class: str) -> str:
    """A, A3 (チャレンジ), S, L, or - for a race without a class."""
    group = group_of(race_class) or "-"
    return "A3" if group == "A" and "チ" in unicodedata.normalize("NFKC", race_class) else group


def _filtered(source: Path, target: Path, dropped: set[tuple[str, str]]) -> None:
    with source.open(encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    venue, race = (rows[0].index(n) for n in ("venue_code", "race_no"))
    with target.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerows([rows[0], *(r for r in rows[1:] if (r[venue], r[race]) not in dropped)])


def write_without(data_dir: Path, out: Path) -> dict[str, Any]:
    """Copy the tables to the new or empty directory `out` without the races of `Newcomers`.

    The races and meetings tables stay whole: what reads them counts the races of a day."""
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"{out} is not empty")
    new = Newcomers.from_tables(data_dir)
    races: Counter[str] = Counter()
    gone: Counter[str] = Counter()
    for path in sorted((data_dir / "tables" / "entries").glob("*/*.csv")):
        day = date.fromisoformat(path.stem)
        classes, dropped = race_classes(data_dir, day), set()
        for key, riders in by_race(path, ("racer_id",)).items():
            kind = _kind(classes.get(key, ""))
            races[kind] += 1
            if kind not in ("L", "-") and new.among([r for (r,) in riders], day):
                gone[kind] += 1
                dropped.add(key)
        for table in (*TABLES, "lines"):
            source, target = (table_path(d, table, day) for d in (data_dir, out))
            if not source.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if dropped and table not in ("races", "meetings"):
                _filtered(source, target, dropped)
            else:
                shutil.copyfile(source, target)
    return {"races": dict(sorted(races.items())), "dropped": dict(sorted(gone.items()))}
