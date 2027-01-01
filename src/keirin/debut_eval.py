"""Does raising the ratings of the new riders (debut.py) make the men's prediction better?

`keirin predict-debut` learns and predicts every race three times: with the ratings as they
are (now), with those of the new riders raised (raised), and with the same rises given to
other riders of the same race (shuffled: it should not help). Judged on the races with a new
rider, as the rest of the year hides them. See docs/prediction.md.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from unicodedata import normalize

import numpy as np

from keirin import linkage, predict, strength, upper
from keirin.debut import RISE, SPAN, Debuts
from keirin.linkage import LinkedRace
from keirin.predict import FEATURES, Race

# Decided before the evaluation (docs/prediction.md)
PRACTICAL = 0.02  # of the win log loss of the races with a new rider
COL = {name: i for i, name in enumerate(FEATURES)}
VARIANTS = ("now", "shuffled", "raised")
STARTS = ((0, 2), (3, 5), (6, 8), (9, 11))  # ordinary races so far


@dataclass(frozen=True)
class DebutRace:
    linked: LinkedRace
    lead_loss: dict[str, float] | None  # -log of the chance of the line that took the B


def with_rise(race: Race, rise: np.ndarray) -> Race:
    """The race with `rise` in the ratings in place of the one it was loaded with."""
    change, x, lines = rise - race.rise, race.x.copy(), race.lines
    if not change.any():
        return race
    x[:, COL["rating"]] += change - change.mean()
    for line in np.unique(lines.line[lines.size > 1]):
        behind = (lines.line == line) & (lines.pos > 1)
        heads = np.flatnonzero((lines.line == line) & (lines.pos == 1))
        head = heads[x[heads, COL["score"]].argmax()]
        for name, places in (("second", lines.pos == 2), ("third", lines.pos > 2)):
            x[behind & places, COL[f"{name}_x_head_rating"]] = x[head, COL["rating"]]
    return replace(race, x=x, rise=rise)


def has_new(race: Race) -> bool:
    """A new rider among others (not a race of the new riders alone)."""
    return bool((race.rise > 0).any() and (race.rise == 0).any())


def shuffled(race: Race, rng: np.random.Generator) -> np.ndarray:
    """The rises of the race given to riders who are not new."""
    out, new = np.zeros(len(race.rise)), np.flatnonzero(race.rise > 0)
    others = np.flatnonzero(race.rise == 0)
    n = min(len(new), len(others))
    out[rng.permutation(others)[:n]] = race.rise[new[:n]]
    return out


def versions(races: list[Race], rng: np.random.Generator) -> dict[str, list[Race]]:
    return {
        "now": [with_rise(r, np.zeros(len(r.x))) for r in races],
        "shuffled": [with_rise(r, shuffled(r, rng)) for r in races],
        "raised": races,
    }


def _score_block(train: list[Race], test: list[Race], min_races: int) -> list[DebutRace]:
    out = []
    for group in ("A", "S"):
        members, today = [[r for r in part if r.group == group] for part in (train, test)]
        if len(members) < min_races or not today:
            continue
        rng = np.random.default_rng(today[0].day.toordinal())
        learned, asked = versions(members, rng), versions(today, rng)
        models = {"now": linkage.fit(learned["now"], link=True, lead=True)}
        for name in VARIANTS[1:]:  # without a new rider to learn from, the model is the same
            same = all(a is b for a, b in zip(learned["now"], learned[name], strict=True))
            models[name] = models["now"] if same else linkage.fit(
                learned[name], link=True, lead=True
            )  # fmt: skip
        packed = {n: linkage.pack([(r.x, r.lines) for r in races]) for n, races in asked.items()}
        orders = {n: models[n].orders(packed[n]) for n in VARIANTS}
        leads = {n: models[n].leads(packed[n]) for n in VARIANTS}
        scored = linkage.linked_races(asked["raised"], packed["raised"], orders, leads["raised"])
        for i, race in enumerate(scored):
            took = race.lead_line
            loss = {n: -float(np.log(max(leads[n][i, took], 1e-12))) for n in VARIANTS} if (
                took is not None
            ) else None  # fmt: skip
            out.append(DebutRace(race, loss))
    return out


def judge(by_segment: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """入れる / 入れない / 保留 (docs/prediction.md)."""
    new = by_segment["new_riders"]["raised"]
    entry = new["log_loss"]
    guards = {
        f"{segment}:{measure}": by_segment[segment]["raised"][measure]["ci95"]
        for segment, measures in (
            ("new_riders", ("brier_top2", "brier_top3")),
            ("men", ("log_loss", "brier_top2", "brier_top3")),
            ("A", ("log_loss",)),
            ("S", ("log_loss",)),
            ("without", ("log_loss",)),
        )
        if by_segment.get(segment)
        for measure in measures
    }
    halves = tuple(h for h in entry["halves"] if h is not None)
    decision = (
        predict.decide_feature(
            entry["change"],
            tuple(entry["ci95"]),
            halves,
            tuple(lo for lo, _ in guards.values()),
            PRACTICAL,
        )
        if len(halves) == 2
        else "保留"
    )
    worse = [name for name, (lo, _) in guards.items() if lo > 0]
    return {**entry, "practical": PRACTICAL, "worse": worse, "decision": decision}


def by_starts(races: list[LinkedRace], *, n_boot: int) -> list[dict[str, Any]]:
    """The new riders by their ordinary races so far: chances given and what happened."""
    rows = defaultdict(list)
    for r in races:
        race = r.scored.race
        for i in np.flatnonzero(race.rise > 0):
            starts = round(SPAN * (1 - race.rise[i] / RISE))
            said = [r.scored.probs[n][i, k] for n in ("now", "raised") for k in (0, 2)]
            rows[starts].append([*said, i == race.order[0], i in race.order[:3]])
    out, rng = [], np.random.default_rng(0)
    for low, high in STARTS:
        part = np.array([v for n in range(low, high + 1) for v in rows[n]], float)
        if not len(part):
            continue
        entry: dict[str, Any] = {"starts": [low, high], "riders": len(part)}
        pick = rng.integers(0, len(part), (n_boot, len(part)))
        for name, at, seen in (("win", 0, 4), ("top3", 1, 5)):
            off = part[:, [seen]] - part[:, [at, at + 2]]
            ends = np.quantile(off[pick].mean(axis=1), [0.025, 0.975], axis=0).T
            entry[name] = {
                "seen": round(float(part[:, seen].mean()), 4),
                "now": round(float(part[:, at].mean()), 4),
                "raised": round(float(part[:, at + 2].mean()), 4),
                "off_now_ci95": [round(float(v), 4) for v in ends[0]],
                "off_raised_ci95": [round(float(v), 4) for v in ends[1]],
            }
        out.append(entry)
    return out


def by_rider_interval(races: list[LinkedRace], *, n_boot: int) -> dict[str, Any]:
    """The change of the win log loss with the new riders drawn again, not the races (a race of
    several counts for the newest of them)."""
    sums: dict[str, np.ndarray] = defaultdict(lambda: np.zeros(2))
    for r in races:
        race, p = r.scored.race, r.scored.probs
        loss = {n: -np.log(max(p[n][race.order[0], 0], 1e-12)) for n in ("now", "raised")}
        sums[race.riders[int(race.rise.argmax())]] += (loss["raised"] - loss["now"], 1)
    table, rng = np.array(list(sums.values())), np.random.default_rng(0)
    drawn = table[rng.integers(0, len(table), (n_boot, len(table)))].sum(axis=1)
    low, high = np.quantile(drawn[:, 0] / drawn[:, 1], [0.025, 0.975])
    return {"riders": len(table), "ci95": [round(float(low), 5), round(float(high), 5)]}


def lead_change(races: list[DebutRace], *, n_boot: int) -> dict[str, Any]:
    """The log loss of who takes the B."""
    known = [r.lead_loss for r in races if r.lead_loss is not None]
    change = np.array([v["raised"] - v["now"] for v in known])
    return {
        "races": len(known),
        "now": round(float(np.mean([v["now"] for v in known])), 4),
        "change": round(float(change.mean()), 5),
        "ci95": [round(float(v), 5) for v in strength.bootstrap_ci(change, n_boot=n_boot)],
    }


def summarise(races: list[DebutRace], *, new_from: date | None, n_boot: int) -> dict[str, Any]:
    linked = [r.linked for r in races]
    men = [r.scored.race for r in linked]
    new = np.array([has_new(r) for r in men])
    if not new.any():
        raise ValueError("no race with a new rider in the days to predict")
    july = np.array([r.day.month == 7 for r in men])
    challenge = np.array([r.group == "A" and "チ" in normalize("NFKC", r.race_class) for r in men])
    segments = {
        "new_riders": new,
        "new_riders_july": new & july,
        "new_riders_later": new & ~july,
        "without": ~new,
        "challenge": challenge,
        "challenge_without": challenge & ~new,
    }
    compared = predict.compare(
        [r.scored for r in linked], base="now", new_from=new_from, segments=segments, n_boot=n_boot
    )
    some = [linked[i] for i in np.flatnonzero(new)]
    parts = {k: np.flatnonzero(segments[k]) for k in ("new_riders", "challenge", "without")}
    return {
        "races": compared["races"],
        "decision": judge(compared["variants"]),
        "by_rider": by_rider_interval(some, n_boot=n_boot),
        "by_starts": by_starts(some, n_boot=n_boot),
        "against_now": compared["variants"],
        "position_wins": {
            k: upper.position_wins([linked[i] for i in at], n_boot=n_boot)
            for k, at in parts.items()
            if len(at)
        },
        "linked": {
            k: linkage.linked_measures([linked[i] for i in at], "now", n_boot)
            for k, at in parts.items()
            if len(at)
        },
        "lead": {
            k: lead_change([races[i] for i in at], n_boot=n_boot)
            for k, at in parts.items()
            if len(at)
        },
    }


def debut_summary(
    data_dir: Path,
    *,
    test: tuple[date, date],
    days: int,
    step: int,
    min_races: int,
    jobs: int,
    n_boot: int,
    new_from: date | None = None,
) -> dict[str, Any]:
    """`test` is (first day, last day), predicted from the `days` before."""
    first, end = test[0] - timedelta(days=days), test[1] + timedelta(days=1)
    debuts = Debuts.from_tables(data_dir)
    ratings, _ = strength.weekly_ratings(data_dir, first, end, jobs=jobs, average=False)
    [races] = strength.load_races(data_dir, first, end, [ratings], jobs=jobs, debuts=debuts)
    scored = linkage.walk_forward(
        races, test[0], end, days=days, step=step, min_races=min_races, jobs=jobs,
        score=_score_block,
    )  # fmt: skip
    if not scored:
        raise ValueError("no race could be predicted from the days before")
    return summarise(scored, new_from=new_from, n_boot=n_boot)
