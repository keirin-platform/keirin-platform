"""How the riders did earlier in the meeting (今開催の出来). See docs/prediction.md.

The scores, rates and counts on the card do not move during a meeting, and the ratings are
those of the Monday, so the later days of a meeting need the results of its first days on
their own. A race a rider ran is worth the share of the opponents they beat minus the share
their ratings expected; the form is the sum over the earlier races of the meeting.

The same races come from the tables (training, collected days) and from the card of the day
(`card_races`): a rider's card lists their places in the meeting with a token per race, and
the riders of a race share its token. The card therefore needs neither another request nor
the collection of the day before.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from keirin.storage import is_scratched, read_rows, table_path

MAX_BREAK = 4  # days: a later day of a meeting belongs to the day before at most this far back
LONGEST = 10  # days a meeting spans at most, with a day or two called off
NO_PLACE = ("落", "故", "失", "棄")  # how the card names a race started but not finished

Places = dict[str, int | None]  # racer_id -> place (None: started without getting one)


def places_of(rows: list[dict[str, Any]]) -> Places:
    """The places of a race from its entries; empty when the race was not run."""
    places = {
        r["racer_id"]: int(r["finish_pos"]) if r["finish_pos"] else None
        for r in rows
        if r["racer_id"] and not is_scratched(r)
    }
    return places if sum(p is not None for p in places.values()) > 1 else {}


def card_races(cards: list[dict[str, Any]]) -> list[Places]:
    """The earlier races of the meeting from the race cards of a day (JSJ002 `raceInfo`)."""
    races: dict[str, Places] = defaultdict(dict)
    for card in cards:
        for rider in card.get("sensyuTypeInfo") or []:
            meeting = rider.get("konResultInfoSubData") or {}
            for result in meeting.get("resultInfoSubData") or []:
                name, token = result.get("imgTyakuiName") or "", result.get("kkrParameter")
                if token and name.isdigit():
                    races[token][rider["sensyuRegistNo"]] = int(name)
                elif token and name.startswith(NO_PLACE):
                    races[token][rider["sensyuRegistNo"]] = None
    return list(races.values())


def residuals(places: Places, theta: dict[str, float]) -> dict[str, float]:
    """Per finisher: the share of the others beaten minus the share the ratings expected."""
    riders = [r for r, p in places.items() if p is not None]
    if len(riders) < 2:
        return {}
    lowest = min((theta[r] for r in riders if r in theta), default=0.0)
    strength = np.array([theta.get(r, lowest) for r in riders])
    place = np.array([places[r] for r in riders])
    ahead = 0.5 + 0.5 * np.sign(place[None, :] - place[:, None])  # [i, j]: i beat j
    expected = 1 / (1 + np.exp(strength[None, :] - strength[:, None]))
    gain = (ahead - expected).sum(axis=1) / (len(riders) - 1)  # a rider against themself: 0
    return dict(zip(riders, gain.tolist(), strict=True))


def totals(races: list[Places], theta: dict[str, float]) -> dict[str, tuple[float, float]]:
    """racer_id -> (form, 1.0 after a race without a place) from the earlier races."""
    form: dict[str, float] = defaultdict(float)
    fell: dict[str, float] = defaultdict(float)
    for places in races:
        for rider, gain in residuals(places, theta).items():
            form[rider] += gain
        for rider, place in places.items():
            if place is None:
                fell[rider] = 1.0
    return {r: (form[r], fell[r]) for r in {**form, **fell}}


@dataclass
class _Meeting:
    latest: date
    earlier: int = 0  # days of the meeting before `latest`
    races: list[Places] = field(default_factory=list)


class Meetings:
    """The races run so far in the current meeting of each venue, day after day."""

    def __init__(self) -> None:
        self._at: dict[str, _Meeting] = {}

    def open(self, day: date, rows: list[dict[str, Any]]) -> None:
        """Start a day with its rows of the meetings table."""
        for row in rows:
            venue, current = row["venue_code"], self._at.get(row["venue_code"])
            if (
                current is None
                or row["day_label"] == "初日"
                or (day - current.latest).days > MAX_BREAK
            ):
                self._at[venue] = _Meeting(day)
            elif day > current.latest:
                current.latest = day
                current.earlier += 1

    def add(self, venue: str, places: Places) -> None:
        """A race of the day, once the whole day has been read."""
        if places and venue in self._at:
            self._at[venue].races.append(places)

    def earlier(self, venue: str) -> tuple[int, list[Places]]:
        """(days, races) of the meeting before the day."""
        current = self._at.get(venue)
        return (current.earlier, current.races) if current else (0, [])


def table_races(data_dir: Path, day: date, venue_code: str) -> list[Places]:
    """The earlier races of the meeting of a collected day, from the tables."""
    meetings = Meetings()
    for back in range(LONGEST, -1, -1):
        past = day - timedelta(days=back)
        rows = read_rows(table_path(data_dir, "meetings", past))
        meetings.open(past, [r for r in rows if r["venue_code"] == venue_code])
        if not back:
            break
        races: dict[str, list[dict[str, Any]]] = defaultdict(list)
        if any(r["venue_code"] == venue_code for r in rows):
            for e in read_rows(table_path(data_dir, "entries", past)):
                if e["venue_code"] == venue_code:
                    races[e["race_no"]].append(e)
        for entries in races.values():
            meetings.add(venue_code, places_of(entries))
    return meetings.earlier(venue_code)[1]
