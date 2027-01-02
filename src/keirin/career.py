"""Leaders in their first two years (キャリアの浅い先頭). See docs/new-riders-check.md.

keirin-research CAND-038: in class A a line led by a man who made his debut at most two years
ago is won by him, and any other line by the second. The split, the measure and the rule for
what becomes of the candidate were fixed before measuring, on races that had not been used to
find it. Every output is an aggregate: no rider ids, names or race rows leave this module.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Hashable, Iterable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np

from keirin import predict, research
from keirin.debut import by_race
from keirin.newcomers import Newcomers
from keirin.storage import table_path

YOUNG = 2  # years since the debut
PART = 30  # days read by one process at a time
YOUTH = 27  # years of age, to tell the career from being young
GROUPS = ("チャレンジ", "A級1・2班", "S級")
BANDS: dict[str, tuple[float, float]] = {  # first and last year of the career
    "1年目": (-math.inf, 1),
    "2年目": (2, 2),
    "3〜4年目": (3, 4),
    "5年目以降": (5, math.inf),
}


class TooFewRaces(ValueError):
    """Nothing to fit the score-only model on."""


def career_year(term: str, day: date) -> int | None:
    """1 in the year from the May of the debut, told from the class of the school: the men of
    class 125 started in May 2024, and every second number is a year. None without a class."""
    if not term.isdigit():
        return None
    return day.year - (2024 + (int(term) - 125) // 2) + (day.month >= 5)


@dataclass(frozen=True)
class Lead:
    """The head of a line of two or more."""

    group: str  # GROUPS
    year: int | None  # of his career
    age: int | None
    rider: str  # kept in memory only; never part of an output
    race: Hashable
    back: bool  # he took the B, and nobody contests a place in his line
    won: bool
    second_won: bool
    expected: float  # his win under the score-only model

    @property
    def young(self) -> bool:
        return self.year is not None and self.year <= YOUNG


def _cards(path: Path, day: date, new: Newcomers) -> dict[str, tuple[str, str, bool]]:
    """Of every rider on the cards of a day: his class, his age, a race of `Newcomers`."""
    out = {}
    for riders in by_race(path, ("racer_id", "term", "age")).values():
        among = new.among([rider for rider, *_ in riders], day)
        out |= {rider: (term, age, among) for rider, term, age in riders}
    return out


def load_leads(
    data_dir: Path, start: date, end: date, model: predict.Model, new: Newcomers
) -> tuple[list[Lead], dict[str, int]]:
    """The heads in the men's races of start <= day < end that `research.load_line_races`
    reads, without the races of `Newcomers` (left_out)."""
    cards: dict[date, dict[str, tuple[str, str, bool]]] = {}
    leads, left_out = [], 0
    races = research.load_line_races(data_dir, start, end, model)
    for number, race in enumerate(races):
        if race.day not in cards:
            path = table_path(data_dir, "entries", race.day)
            cards[race.day] = _cards(path, race.day, new)
        card = cards[race.day]
        if card[race.riders[0]][2]:
            left_out += 1
            continue
        group = GROUPS[2 if race.group == "S" else 0 if race.challenge else 1]
        for i, cell in enumerate(research._cells(race)):
            if not cell.startswith("head_") and cell != "contested_head":
                continue
            seconds = [
                k
                for k in range(len(race.pos))
                if race.line[k] == race.line[i] and race.pos[k] == 2 and not race.fight[k]
            ]
            term, age, _ = card[race.riders[i]]
            leads.append(
                Lead(
                    group,
                    career_year(term, race.day),
                    int(age) if age.isdigit() else None,
                    race.riders[i],
                    (race.day, number),
                    race.back == i and cell.startswith("head_"),
                    race.order[0] == i,
                    race.order[0] in seconds,
                    float(race.prob[i, 0]),
                )
            )
    return leads, {"races": len(races) - left_out, "left_out": left_out}


def load_periods(
    data_dir: Path, periods: list[tuple[date, date]], *, days: int, min_races: int, jobs: int = 1
) -> list[tuple[list[Lead], dict[str, Any]]]:
    """The leaders of each period (its first and last day) and what was read for it. The
    score-only model of a period learns from the `days` before it."""
    new = Newcomers.from_tables(data_dir)
    out = []
    with ProcessPoolExecutor(jobs) as pool:
        models = pool.map(
            partial(_score_model, data_dir, days=days, min_races=min_races),
            [first for first, _ in periods],
        )
        reading = []
        for (first, last), model in zip(periods, models, strict=True):
            if not model.params:
                raise TooFewRaces(f"not enough races before {first} to fit the score-only model")
            end = last + timedelta(days=1)
            starts = [first + timedelta(k) for k in range(0, (end - first).days, PART)]
            ends = [*starts[1:], end]
            reading.append(
                [
                    pool.submit(load_leads, data_dir, a, b, model, new)
                    for a, b in zip(starts, ends, strict=True)
                ]
            )
            fitted = [str(model.first_day), str(model.last_day)]
            about = {"fitted_on": fitted, "races": model.races}
            out.append(([], {"from": str(first), "to": str(last), "model": about}))
        for (leads, about), parts in zip(out, reading, strict=True):
            counts: Counter[str] = Counter()
            for part in parts:
                members, read = part.result()
                leads.extend(members)
                counts.update(read)
            about.update(counts)
    return out


def _score_model(data_dir: Path, first: date, *, days: int, min_races: int) -> predict.Model:
    train = predict.load_races(data_dir, start=first - timedelta(days), end=first)
    return predict.fit(train, min_races=min_races, columns=("score", "no_score"))


# --- the figures ------------------------------------------------------------------------------


def _mean(values: np.ndarray) -> float:
    return float(values.mean()) if len(values) else math.nan


def _interval(
    values: np.ndarray, clusters: Iterable[Hashable], n_boot: int, seed: int
) -> tuple[float, float]:
    """95% interval of the mean, resampling whole clusters (races, or riders)."""
    if not len(values):
        return math.nan, math.nan
    number: dict[Hashable, int] = {}
    of = np.array([number.setdefault(c, len(number)) for c in clusters])
    sums, sizes = np.bincount(of, weights=values), np.bincount(of)
    rng = np.random.default_rng(seed)
    means = []
    for first in range(0, n_boot, 100):
        k = len(number)
        draws = rng.multinomial(k, np.full(k, 1 / k), size=min(100, n_boot - first))
        means.append((draws @ sums) / (draws @ sizes))
    lo, hi = np.percentile(np.concatenate(means), [2.5, 97.5])
    return float(lo), float(hi)


def _rounded(values: Iterable[float]) -> list[float | None]:
    return [None if math.isnan(v) else round(float(v), 4) for v in values]


def _differences(leads: Iterable[Lead]) -> np.ndarray:
    return np.array([float(x.second_won) - float(x.won) for x in leads])


def _back_line(
    periods: list[list[Lead]],
    keep: Callable[[Lead], bool],
    *,
    n_boot: int,
    seed: int,
    practical: float | None = None,
) -> dict[str, Any]:
    """Win rate of the second minus that of the head, of the lines whose head led at the back."""
    kept = [[x for x in leads if x.back and keep(x)] for leads in periods]
    lines = [x for leads in kept for x in leads]
    values = _differences(lines)
    ci = _interval(values, [x.race for x in lines], n_boot, seed)
    by_period = tuple(_mean(_differences(leads)) for leads in kept)
    head, second, value = _rounded(
        _mean(v) for v in (np.array([x.won for x in lines]),
                           np.array([x.second_won for x in lines]), values)
    )  # fmt: skip
    out = {
        "lines": len(lines),
        "lines_by_period": [len(leads) for leads in kept],
        "leaders": len({x.rider for x in lines}),
        "head_win": head,
        "second_win": second,
        "value": value,
        "ci95": _rounded(ci),
        "ci95_by_rider": _rounded(_interval(values, [x.rider for x in lines], n_boot, seed)),
        "by_period": _rounded(by_period),
    }
    if practical is not None:
        decision = research.decide(ci, by_period, practical)
        out |= {"practical": practical, "decision": decision}
    return out


def _excess(leads: list[Lead], *, n_boot: int, seed: int) -> dict[str, Any]:
    """Wins of the heads minus those the score-only model expects, B or not."""
    won = np.array([float(x.won) for x in leads])
    expected = np.array([x.expected for x in leads])
    win, mean, value = _rounded(_mean(v) for v in (won, expected, won - expected))
    return {
        "rides": len(leads),
        "win": win,
        "expected": mean,
        "value": value,
        "ci95": _rounded(_interval(won - expected, [x.race for x in leads], n_boot, seed)),
    }


def _shuffled(leads: list[Lead], *, n_perm: int, seed: int) -> dict[str, Any]:
    """The gap between the two careers, and what is left of it when the careers of the leaders
    are dealt out at random: nothing, if the gap is about the career."""
    values = _differences(leads)
    young = np.array([x.young for x in leads], bool)
    if not young.any() or young.all():
        return {"gap": None}

    def gap(mark: np.ndarray) -> float:
        return float(values[mark].mean() - values[~mark].mean())

    rng = np.random.default_rng(seed)
    gaps = np.array([gap(rng.permutation(young)) for _ in range(n_perm)])
    return {
        "gap": round(gap(young), 4),
        "mean": round(float(gaps.mean()), 4),
        "range95": _rounded(np.percentile(gaps, [2.5, 97.5])),
        "share_as_large": float(np.mean(np.abs(gaps) >= abs(gap(young)))),
    }


def verdict(challenge: str, others: str, others_old: str) -> str:
    """What becomes of CAND-038, from the decisions on the young leaders of チャレンジ and of
    A級1・2班, and on the other leaders of A級1・2班."""
    minus = "負の効果"
    if challenge == others == minus:
        return "候補のまま" if others_old == minus else "法則にする"
    if challenge == minus:
        return "チャレンジだけ法則にする"
    if others == minus:
        return "A級1・2班だけ法則にする"
    if {challenge, others} <= {"実質的な差なし", "正の効果"}:
        return "否定する"
    return "候補のまま"


def career_summary(
    periods: list[list[Lead]],
    found: list[Lead] | None = None,
    *,
    n_boot: int = 2000,
    seed: int = 0,
) -> dict[str, Any]:
    """`periods`: the leaders of each period, which stand for the halves of COMMIT-002.
    `found`: those of the period the candidate was found in, for the size only."""
    how = {"n_boot": n_boot, "seed": seed}
    careers: dict[str, Callable[[Lead], bool]] = {
        "2年以内": lambda x: x.young,
        "そのほか": lambda x: not x.young,
    }
    ages: dict[str, Callable[[Lead], bool]] = {
        f"{YOUTH}歳以下": lambda x: x.age is not None and x.age <= YOUTH,
        f"{YOUTH + 1}歳以上": lambda x: x.age is not None and x.age > YOUTH,
    }

    def within(band: str) -> Callable[[Lead], bool]:
        first, last = BANDS[band]
        return lambda x: x.year is not None and first <= x.year <= last

    def report(periods: list[list[Lead]], keeps: dict, **more: Any) -> dict[str, Any]:
        return {name: _back_line(periods, keep, **how, **more) for name, keep in keeps.items()}

    of_group = {g: [[x for x in leads if x.group == g] for leads in periods] for g in GROUPS}
    back_line = {
        g: report(own, careers, practical=research.BACK_LINE_PRACTICAL)
        for g, own in of_group.items()
    }
    bands = {band: within(band) for band in BANDS}
    out = {
        "verdict": verdict(
            back_line["チャレンジ"]["2年以内"]["decision"],
            back_line["A級1・2班"]["2年以内"]["decision"],
            back_line["A級1・2班"]["そのほか"]["decision"],
        ),
        "back_line": back_line,
        "bands": {g: report(own, bands) for g, own in of_group.items()},
        "others_by_age": {
            g: report([[x for x in leads if not x.young] for leads in own], ages)
            for g, own in of_group.items()
        },
        "excess": {
            g: {
                band: _excess([x for leads in own for x in leads if keep(x)], **how)
                for band, keep in bands.items()
            }
            for g, own in of_group.items()
        },
        "shuffled": {
            g: _shuffled([x for leads in own for x in leads if x.back], n_perm=n_boot, seed=seed)
            for g, own in of_group.items()
        },
    }
    if found is not None:
        out["with_found"] = {
            g: report([*own, [x for x in found if x.group == g]], careers)
            for g, own in of_group.items()
        }
    return out
