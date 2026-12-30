"""Rain and strong wind: riders who suffer from them, and what they do to the races.

The design (questions, exclusions, practical sizes) was fixed before measuring; see
docs/weather.md. Every output is an aggregate: no rider ids or names leave this module.

A rider's difference is the mean residual in the condition minus the mean residual
otherwise (residual: place minus the mean place of the same class, field size and score
rank), so a rider's constant strengths cancel. Whether riders differ is judged against
weather labels shuffled by whole meetings, because rain lasts through a day and form
through a meeting.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, fields
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
from scipy import sparse

from keirin import predict
from keirin.research import decide
from keirin.storage import table_path

INDOOR = frozenset({"22", "81"})  # Maebashi and Kokura: the wind is always 0, rain stays out
STRONG_WIND = 3.0  # m/s
MIN_FIELD = 5
MIN_STARTS = 5  # a rider needs this many starts both in the condition and otherwise
SLOTS = 12  # a day is cut into 12 so that days with fewer races can be exchanged
SD_PRACTICAL = 0.2  # places, between riders; fixed before measuring
AVERAGE_PRACTICAL = 0.02  # share of races; fixed before measuring
CHUNK = 100  # shuffles multiplied at once
WIND_BINS = ((0, 1), (1, 2), (2, 3), (3, 4), (4, math.inf))
MOVES = {"nige": "逃げ", "makuri": "捲り", "sashi": "差し"}


@dataclass(frozen=True)
class Starts:
    """One element per rider and race, in race order."""

    day: np.ndarray  # ordinal
    venue: np.ndarray
    meeting: np.ndarray
    meeting_day: np.ndarray  # 0, 1, ... within the meeting
    slot: np.ndarray  # time of the day, 0..SLOTS-1
    race: np.ndarray
    rider: np.ndarray
    group: np.ndarray  # S / A / L
    field: np.ndarray  # riders without the scratched ones
    rank: np.ndarray  # score rank within the race
    style: np.ndarray
    place: np.ndarray  # riders without a place (fell, disqualified) count as last
    placed: np.ndarray
    rain: np.ndarray
    snow: np.ndarray
    wind: np.ndarray
    winner_move: np.ndarray  # of the race
    programme: np.ndarray  # S / A / A3 (チャレンジ) / L
    time_slot: np.ndarray
    hour: np.ndarray  # of the start

    def __len__(self) -> int:
        return len(self.day)

    @property
    def strong_wind(self) -> np.ndarray:
        return self.wind >= STRONG_WIND

    def take(self, keep: np.ndarray) -> Starts:
        return Starts(**{f.name: getattr(self, f.name)[keep] for f in fields(self)})


# --- loading ----------------------------------------------------------------------------


def load_starts(data_dir: Path, start: date, end: date) -> Starts:
    """Starts of start <= day < end at the outdoor venues (docs/weather.md, 4)."""
    rows: list[tuple] = []
    meetings: dict[str, tuple[int, str, int, int]] = {}  # venue: day, title, number, day index
    riders: dict[str, int] = {}
    races = n_meetings = 0
    for path in sorted((data_dir / "tables" / "entries").glob("*/*.csv")):
        day = date.fromisoformat(path.stem)
        if day < start or day >= end:
            continue
        entries: dict[tuple[str, int], list[dict[str, str]]] = defaultdict(list)
        for r in predict.read_rows(path):
            if r["venue_code"] not in INDOOR and not predict.is_scratched(r):
                entries[(r["venue_code"], int(r["race_no"]))].append(r)
        held = {
            r["venue_code"]: (r["title"], r["time_slot"])
            for r in predict.read_rows(table_path(data_dir, "meetings", day))
        }
        cards = {
            (r["venue_code"], int(r["race_no"])): r
            for r in predict.read_rows(table_path(data_dir, "races", day))
        }
        last_race: dict[str, int] = {}
        for venue, number in cards:
            last_race[venue] = max(number, last_race.get(venue, 0))
        for key in sorted(entries):
            venue, number = key
            card, field = cards.get(key), entries[key]
            group = predict.group_of(card["race_class"]) if card else None
            if (
                group is None
                or not card["weather"]
                or len(field) < MIN_FIELD
                or any(r["score"] == "" for r in field)
                or sum(r["finish_pos"] != "" for r in field) < 3
            ):
                continue
            (title, time_slot), today = held.get(venue, ("", "")), day.toordinal()
            seen = meetings.get(venue)
            if seen is None or seen[1] != title or today - seen[0] > 1:
                meetings[venue] = seen = (today, title, n_meetings, 0)
                n_meetings += 1
            elif seen[0] != today:
                meetings[venue] = seen = (today, title, seen[2], seen[3] + 1)
            scores = [float(r["score"]) for r in field]
            move = next((r["kimarite"] for r in field if r["finish_pos"] == "1"), "")
            slot = (number - 1) * SLOTS // last_race[venue]
            programme = "A3" if group == "A" and "チ" in card["race_class"] else group
            for r, score in zip(field, scores, strict=True):
                rows.append(
                    (
                        today,
                        int(venue),
                        seen[2],
                        seen[3],
                        slot,
                        races,
                        riders.setdefault(r["racer_id"], len(riders)),
                        group,
                        len(field),
                        1 + sum(other > score for other in scores),
                        r["style"],
                        float(r["finish_pos"] or len(field)),
                        r["finish_pos"] != "",
                        card["weather"] == "雨",
                        card["weather"] == "雪",
                        float(card["wind_speed"] or 0),
                        move,
                        programme,
                        time_slot,
                        int(card["start_time"][:2] or 0),
                    )
                )
            races += 1
    return Starts(*(np.array(column) for column in zip(*rows, strict=True)))


def residuals(s: Starts, y: np.ndarray) -> np.ndarray:
    """y minus its mean over the same class, field size and score rank."""
    _, cell = np.unique(
        np.array([f"{g}{n}-{r}" for g, n, r in zip(s.group, s.field, s.rank, strict=True)]),
        return_inverse=True,
    )
    return y - (np.bincount(cell, y) / np.bincount(cell))[cell]


# --- individual differences ---------------------------------------------------------------


def meeting_strata(s: Starts) -> list[tuple[int, int, int]]:
    """Venue, quarter and number of days of every meeting."""
    numbers, first = np.unique(s.meeting, return_index=True)
    length = np.zeros(numbers[-1] + 1, int)
    np.maximum.at(length, s.meeting, s.meeting_day + 1)
    quarter = {int(d): (date.fromordinal(int(d)).month - 1) // 3 for d in np.unique(s.day[first])}
    out = [(-1, i, 0) for i in range(numbers[-1] + 1)]  # an absent number stays where it is
    for m, i in zip(numbers.tolist(), first.tolist(), strict=True):
        out[m] = (int(s.venue[i]), quarter[int(s.day[i])], int(length[m]))
    return out


def shuffles(strata: list[tuple], n: int, rng: np.random.Generator) -> Iterator[np.ndarray]:
    """Permutations of the meetings that stay inside a stratum."""
    members = defaultdict(list)
    for i, key in enumerate(strata):
        members[key].append(i)
    groups = [np.array(m) for m in members.values() if len(m) > 1]
    for _ in range(n):
        p = np.arange(len(strata))
        for g in groups:
            p[g] = rng.permutation(g)
        yield p


def _weather_grid(s: Starts, condition: np.ndarray, days: int) -> np.ndarray:
    """(meetings, days, slots); a slot without a race takes the nearest earlier race."""
    shape = (int(s.meeting.max()) + 1, days, SLOTS)
    grid, seen = np.zeros(shape, bool), np.zeros(shape, bool)
    at = (s.meeting, s.meeting_day, s.slot)
    grid[at], seen[at] = condition, True
    for order in (range(1, SLOTS), range(SLOTS - 2, -1, -1)):  # forward, then backward
        step = -1 if order.step > 0 else 1
        for i in order:
            fill = ~seen[:, :, i] & seen[:, :, i + step]
            grid[:, :, i] = np.where(fill, grid[:, :, i + step], grid[:, :, i])
            seen[:, :, i] |= fill
    return grid


def _modal_group(s: Starts, size: int) -> np.ndarray:
    """The most frequent class and style of every rider, as a number."""
    _, label = np.unique(np.char.add(s.group, s.style), return_inverse=True)
    counts = np.zeros((size, label.max() + 1), int)
    np.add.at(counts, (s.rider, label), 1)
    return counts.argmax(axis=1)


def _spread(diff: np.ndarray, weight: np.ndarray, group: np.ndarray) -> np.ndarray:
    """Weighted squares of the riders' differences around their group's mean, per column."""
    product = weight * diff
    total = np.einsum("ij,ij->j", product, diff, dtype=float)
    for g in np.unique(group):
        mass = weight[group == g].sum(axis=0, dtype=float)
        mean = product[group == g].sum(axis=0, dtype=float)
        total -= mean**2 / np.where(mass > 0, mass, 1.0)
    return total


def rider_test(
    s: Starts,
    residual: np.ndarray,
    condition: np.ndarray,
    *,
    n_perm: int = 2000,
    seed: int = 0,
    by_style: bool = False,
    columns: bool = False,
) -> dict[str, Any]:
    """Do riders differ in how much the condition changes their residual?

    `sd` is the standard deviation of the true differences between riders, `sd_upper` the
    end of its 95% interval: with larger differences, a statistic as small as the observed
    one would appear in less than 2.5% of the shuffled data. `by_style` first takes out the
    mean of the rider's class and style. `columns` adds the riders' differences (observed
    first) for the split-half correlation; they never leave this module.
    """
    size = int(s.rider.max()) + 1
    days = int(s.meeting_day.max()) + 1
    grid = _weather_grid(s, condition, days)
    # one column per race time that has starts
    number = (s.meeting * days + s.meeting_day) * SLOTS + s.slot
    _, at, cell = np.unique(number, return_index=True, return_inverse=True)
    meeting, time = s.meeting[at], (s.meeting_day * SLOTS + s.slot)[at]
    grid = grid.reshape(len(grid), -1)
    shape = (size, len(at))
    starts = sparse.csr_matrix((np.ones(len(s), np.float32), (s.rider, cell)), shape)
    value = sparse.csr_matrix((residual.astype(np.float32), (s.rider, cell)), shape)
    all_starts = np.bincount(s.rider, minlength=size)[:, None]
    all_value = np.bincount(s.rider, residual, minlength=size)[:, None]
    group = _modal_group(s, size) if by_style else np.zeros(size, int)

    def differences(labels: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        inside, total = starts @ labels, value @ labels
        outside = all_starts - inside
        keep = (inside >= MIN_STARTS) & (outside >= MIN_STARTS)
        a, b = np.where(keep, inside, 1.0), np.where(keep, outside, 1.0)
        diff = np.where(keep, total / a - (all_value - total) / b, 0.0)
        weight = np.where(keep, a * b / (a + b), 0.0)
        return diff.astype(np.float32), weight.astype(np.float32)

    diff, weight = differences(grid[meeting, time][:, None].astype(np.float32))
    observed = float(_spread(diff, weight, group)[0])
    rng = np.random.default_rng(seed)
    permutations = list(shuffles(meeting_strata(s), n_perm, rng))
    parts = [
        differences(
            grid[np.array(permutations[i : i + CHUNK])[:, meeting], time].T.astype(np.float32)
        )
        for i in range(0, n_perm, CHUNK)
    ]
    null_diff = np.concatenate([d for d, _ in parts], axis=1)
    null_weight = np.concatenate([w for _, w in parts], axis=1)
    null = _spread(null_diff, null_weight, group)

    extra = rng.standard_normal(null_diff.shape, np.float32)

    def as_small(sd: float) -> float:
        return float((_spread(null_diff + sd * extra, null_weight, group) <= observed).mean())

    low, high = 0.0, 4.0
    if as_small(low) <= 0.025:
        high = 0.0
    while high - low > 0.005:
        middle = (low + high) / 2
        low, high = (middle, high) if as_small(middle) > 0.025 else (low, middle)
    keep = weight[:, 0] > 0
    in_condition = np.bincount(s.rider[condition], minlength=size)[keep]
    out = {
        "riders": int(keep.sum()),
        "starts_in_condition": {
            "median": float(np.median(in_condition)) if keep.any() else None,
            "max": int(in_condition.max()) if keep.any() else None,
        },
        "mean_difference": float((weight * diff).sum() / weight.sum()) if keep.any() else None,
        "p": (int((null >= observed).sum()) + 1) / (n_perm + 1),
        "sd": math.sqrt(max(observed - float(null.mean()), 0.0) / max(float(weight.sum()), 1e-9)),
        "sd_upper": high,
    }
    if columns:
        out["columns"] = (
            np.concatenate([diff, null_diff], axis=1),
            np.concatenate([weight, null_weight], axis=1) > 0,
        )
    return out


def decide_individual(upper: float, ps: tuple[float, ...]) -> str:
    """docs/weather.md, 6: too small to matter / differences in every period / pending."""
    if upper < SD_PRACTICAL:
        return "実質的な個人差なし"
    return "個人差あり" if all(p < 0.05 for p in ps) else "保留"


def _split_half(first: tuple, second: tuple) -> dict[str, Any]:
    """Correlation of the riders' differences in the two halves; the null is shuffled."""
    size = min(len(first[0]), len(second[0]))  # later numbers start in one half only
    (a, keep_a), (b, keep_b) = ([x[:size] for x in half] for half in (first, second))
    r = []
    for i in range(a.shape[1]):
        both = keep_a[:, i] & keep_b[:, i]
        ok = both.sum() >= 3 and a[both, i].std() > 0 and b[both, i].std() > 0
        r.append(float(np.corrcoef(a[both, i], b[both, i])[0, 1]) if ok else 0.0)
    null = np.array(r[1:])
    return {
        "riders": int((keep_a[:, 0] & keep_b[:, 0]).sum()),
        "r": r[0],
        "p": (int((null >= r[0]).sum()) + 1) / (len(null) + 1),
    }


def individual_summary(
    s: Starts, condition: np.ndarray, first: np.ndarray, *, n_perm: int, seed: int = 0
) -> dict[str, Any]:
    place = residuals(s, s.place)

    options = {"n_perm": n_perm, "seed": seed}
    whole = rider_test(s, place, condition, **options)
    halves = [
        rider_test(s.take(half), place[half], condition[half], columns=True, **options)
        for half in (first, ~first)
    ]
    split = _split_half(*(h.pop("columns") for h in halves))
    return {
        "whole_period": whole,
        "first_half": halves[0],
        "second_half": halves[1],
        "split_half": split,
        "practical_sd": SD_PRACTICAL,
        "decision": decide_individual(
            whole["sd_upper"], (whole["p"], halves[0]["p"], halves[1]["p"])
        ),
    }


def individual_reference(
    s: Starts, condition: np.ndarray, *, n_perm: int, seed: int = 0
) -> dict[str, Any]:
    """The same test in other ways (docs/weather.md, 6: not used for the decision)."""
    place = residuals(s, s.place)
    options = {"n_perm": n_perm, "seed": seed}
    done, dry = s.placed, ~s.snow
    top3 = residuals(s, (s.place <= 3) & s.placed)
    finished = residuals(s.take(done), s.place[done])
    return {
        "within_class_and_style": rider_test(s, place, condition, by_style=True, **options),
        "top3": rider_test(s, top3, condition, **options),
        "without_unplaced": rider_test(s.take(done), finished, condition[done], **options),
        "without_snow": rider_test(s.take(dry), place[dry], condition[dry], **options),
    }


# --- averages -----------------------------------------------------------------------------


def adjusted_difference(
    y: np.ndarray,
    condition: np.ndarray,
    stratum: np.ndarray,
    meeting: np.ndarray,
    first: np.ndarray,
    *,
    n_boot: int = 2000,
    seed: int = 0,
) -> dict[str, Any]:
    """Mean of y in the condition minus otherwise, within strata; bootstrap over meetings.

    A stratum weighs n1 * n0 / (n1 + n0), which gives the smallest variance and leaves out
    strata seen in only one of the two.
    """
    _, stratum = np.unique(stratum, return_inverse=True)
    _, meeting = np.unique(meeting, return_inverse=True)
    y, shape = np.asarray(y, float), (stratum.max() + 1, meeting.max() + 1)

    def totals(keep: np.ndarray, values: np.ndarray) -> sparse.csr_matrix:
        return sparse.csr_matrix((values[keep], (stratum[keep], meeting[keep])), shape)

    ones = np.ones(len(y))
    tables = [totals(k, v) for k in (condition, ~condition) for v in (ones, y)]

    def rates(times: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        n1, y1, n0, y0 = (t @ times for t in tables)
        both = (n1 > 0) & (n0 > 0)
        a, b = np.where(both, n1, 1.0), np.where(both, n0, 1.0)
        w = np.where(both, a * b / (a + b), 0.0)
        mass = np.maximum(w.sum(axis=0), 1e-9)
        return (w * y1 / a).sum(axis=0) / mass, (w * y0 / b).sum(axis=0) / mass

    size = shape[1]
    inside, outside = rates(np.ones((size, 1)))
    draws = np.random.default_rng(seed).multinomial(size, np.full(size, 1 / size), n_boot).T
    boot = np.subtract(*rates(draws.astype(float)))
    half = np.zeros(size, bool)
    half[meeting[first]] = True
    halves = [float(np.subtract(*rates(h[:, None].astype(float)))[0]) for h in (half, ~half)]
    low, high = np.percentile(boot, [2.5, 97.5])
    return {
        "cases": int(condition.sum()),
        "others": int((~condition).sum()),
        "rate": float(inside[0]),
        "rate_otherwise": float(outside[0]),
        "difference": float(inside[0] - outside[0]),
        "ci95": [float(low), float(high)],
        "first_half": halves[0],
        "second_half": halves[1],
    }


def _strata(*columns: np.ndarray) -> np.ndarray:
    return np.array(["-".join(map(str, key)) for key in zip(*columns, strict=True)])


def average_summary(s: Starts, first: np.ndarray, *, n_boot: int, seed: int = 0) -> dict[str, Any]:
    conditions = {"rain": s.rain, "strong_wind": s.strong_wind}
    head = np.zeros(len(s), bool)
    head[np.unique(s.race, return_index=True)[1]] = True  # one element per race
    races = s.take(head)
    # the winner's score rank; a race whose top score is shared has no single favourite
    leaders = np.bincount(s.race, s.rank == 1)
    favourite_won = np.bincount(s.race, (s.rank == 1) & s.placed & (s.place == 1)) > 0
    outcomes = {f"{k}_win": races.winner_move == v for k, v in MOVES.items()}
    outcomes["top_scorer_win"] = favourite_won[races.race]
    single = leaders[races.race] == 1
    stratum = _strata(races.venue, races.group, races.field)
    finer = {
        "same_quarter": _strata(
            stratum, [(date.fromordinal(int(d)).month - 1) // 3 for d in races.day]
        ),
        # added after seeing the results: the wind changes through the day, and so does the card
        "same_programme_and_hour": _strata(
            races.venue, races.programme, races.field, races.time_slot, races.hour
        ),
        "same_meeting": _strata(races.meeting, races.programme, races.field),
    }

    def compare(name: str, condition: np.ndarray, keep: np.ndarray, strata=stratum):
        keep = keep & (single if name == "top_scorer_win" else True)
        if not (condition & keep).any() or not (~condition & keep).any():
            return None
        return adjusted_difference(
            outcomes[name][keep], condition[keep], strata[keep], races.meeting[keep],
            first[head][keep], n_boot=n_boot, seed=seed,
        )  # fmt: skip

    men = races.group != "L"
    decisions, reference = {}, defaultdict(dict)
    for label, whole in conditions.items():
        z = whole[head]
        for name in ("nige_win", "top_scorer_win"):
            d = compare(name, z, men)
            if d is not None:
                d |= {
                    "practical": AVERAGE_PRACTICAL,
                    "decision": decide(
                        tuple(d["ci95"]), (d["first_half"], d["second_half"]), AVERAGE_PRACTICAL
                    ),
                }
            decisions[f"{label}_{name}"] = d
            reference[f"{label}_{name}"] = {
                **{key: compare(name, z, men, strata) for key, strata in finer.items()},
                **{g: compare(name, z, races.group == g) for g in ("S", "A", "L")},
            }
        for name in ("makuri_win", "sashi_win"):
            reference[f"{label}_{name}"] = {"men": compare(name, z, men)}
    bins: dict[str, dict] = {}
    for low, high in WIND_BINS[1:]:
        z = (races.wind >= low) & (races.wind < high)
        keep = men & (z | (races.wind < WIND_BINS[0][1]))
        bins[f"{low}+" if math.isinf(high) else f"{low}-{high}"] = {
            name: compare(name, z, keep) for name in ("nige_win", "top_scorer_win")
        }
    place, top3 = residuals(s, s.place), residuals(s, (s.place <= 3) & s.placed)
    styles: dict[str, dict] = {}
    for label, z in conditions.items():
        styles[label] = {}
        for group in ("S", "A", "L"):
            for style in ("逃", "両", "追"):
                keep = (s.group == group) & (s.style == style)
                if (z & keep).any() and (~z & keep).any():
                    styles[label][f"{group}{style}"] = {
                        name: adjusted_difference(
                            y[keep], z[keep], s.venue[keep], s.meeting[keep], first[keep],
                            n_boot=n_boot, seed=seed,
                        )
                        for name, y in (("place", place), ("top3", top3))
                    }  # fmt: skip
    unplaced = {
        label: adjusted_difference(
            ~s.placed, z, _strata(s.venue, s.group), s.meeting, first, n_boot=n_boot, seed=seed
        )
        for label, z in conditions.items()
        if z.any() and not z.all()
    }
    return {
        "decisions": decisions,
        "reference": dict(reference),
        "wind_bins_vs_under_1": bins,
        "styles": styles,
        "unplaced": unplaced,
    }


def weather_summary(s: Starts, *, n_boot: int = 2000, seed: int = 0) -> dict[str, Any]:
    middle = int(np.sort(s.day)[len(s) // 2])
    first = s.day <= middle
    race = np.unique(s.race, return_index=True)[1]
    conditions = {"rain": s.rain, "strong_wind": s.strong_wind}
    with ProcessPoolExecutor(5) as pool:  # independent, and minutes one after another
        main = {
            label: pool.submit(individual_summary, s, z, first, n_perm=n_boot, seed=seed)
            for label, z in conditions.items()
        }
        reference = {
            label: pool.submit(individual_reference, s, z, n_perm=n_boot, seed=seed)
            for label, z in conditions.items()
        }
        averages = pool.submit(average_summary, s, first, n_boot=n_boot, seed=seed)
    return {
        "counts": {
            "races": len(race),
            "starts": len(s),
            "riders": len(np.unique(s.rider)),
            "meetings": len(np.unique(s.meeting)),
            "rain": int(s.rain[race].sum()),
            "strong_wind": int(s.strong_wind[race].sum()),
            "both": int((s.rain & s.strong_wind)[race].sum()),
            "first_half_until": date.fromordinal(middle).isoformat(),
        },
        "individual": {
            label: main[label].result() | {"reference": reference[label].result()}
            for label in conditions
        },
        "averages": averages.result(),
    }
