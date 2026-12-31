"""Who takes the S (the place behind the pacer at the start, 前受け)? See docs/prediction.md.

The data do not say who took the S in a race. But a race card counts the S a rider took in
this month and the three before, up to their last meeting. Two cards of the same month share
the first day of that window, so they differ by exactly the S taken in the meeting between
them. (The B and H counts work the same way and the results do have those, which tells the
pairs of cards that can be trusted.) The chances

    P(rider takes the S) ~ exp(car weight + slope * log1p(S count on the card))

are fitted to make their sums over the races of a meeting match the S taken there. The card
is from before the meeting, and no finishing order is read. The fitted weights are the
constants `predict.START_CARS` and `predict.START_COUNT`. Every output is an aggregate: no
rider ids or names leave this module.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
from scipy import sparse
from scipy.optimize import minimize

from keirin import predict
from keirin.storage import table_path

WIDTH = 9  # riders per race in the arrays
MIN_GAP = 4  # days from a meeting to the next: a card made too early misses the meeting
RIDGE = 1e-3  # keeps the weights finite (the car weights only matter up to a constant)
N_WEIGHTS = 7 + 9 + 1  # cars of races up to car 7, cars of the larger races, slope


@dataclass(frozen=True)
class Run:
    """A rider in a race: the card (car, S / B / H counts) and the B and H of the result."""

    rider: str
    car: int
    starts: float
    backs: float = 0.0
    homes: float = 0.0
    back: bool = False
    home: bool = False


@dataclass(frozen=True)
class Field:
    """A men's race without its scratched riders."""

    day: date
    venue: str
    runs: tuple[Run, ...]


@dataclass(frozen=True)
class Starts:
    """The races as arrays, padded to WIDTH columns."""

    fields: list[Field]
    active: np.ndarray = field(init=False)
    car: np.ndarray = field(init=False)
    count: np.ndarray = field(init=False)  # S count on the card

    def __post_init__(self) -> None:
        shape = (len(self.fields), WIDTH)
        active, car, count = np.zeros(shape, bool), np.zeros(shape, int), np.zeros(shape)
        for i, race in enumerate(self.fields):
            n = len(race.runs)
            active[i, :n] = True
            car[i, :n] = [r.car for r in race.runs]
            count[i, :n] = [r.starts for r in race.runs]
        for name, value in (("active", active), ("car", car), ("count", count)):
            object.__setattr__(self, name, value)

    def __len__(self) -> int:
        return len(self.fields)


@dataclass(frozen=True)
class Meetings:
    """The S a rider took in a meeting, with the races they rode there."""

    first: np.ndarray  # ordinal of the rider's first day there
    last: np.ndarray  # ... and of the last
    taken: np.ndarray
    races: sparse.csr_matrix  # (meetings, races * WIDTH): 1 for each race of the rider

    def __len__(self) -> int:
        return len(self.first)

    def take(self, keep: np.ndarray) -> Meetings:
        return Meetings(self.first[keep], self.last[keep], self.taken[keep], self.races[keep])


# --- loading ------------------------------------------------------------------------------


def _fields_of_days(data_dir: Path, days: list[date]) -> list[Field]:
    out = []
    for day in days:
        men = {
            (r["venue_code"], r["race_no"])
            for r in predict.read_rows(table_path(data_dir, "races", day))
            if predict.group_of(r["race_class"]) in ("A", "S")
        }
        races: dict[tuple[str, str], list[Run]] = defaultdict(list)
        for r in predict.read_rows(table_path(data_dir, "entries", day)):
            key = (r["venue_code"], r["race_no"])
            if key in men and not predict.is_scratched(r):
                counts = (float(r[name] or 0) for name in ("start", "back", "home"))
                bh = r.get("bh") or ""
                run = Run(r["racer_id"], int(r["car_no"]), *counts, "B" in bh, "H" in bh)
                races[key].append(run)
        out.extend(Field(day, key[0], tuple(races[key])) for key in sorted(races))
    return out


def load_starts(data_dir: Path, end: date, *, jobs: int = 1) -> Starts:
    """The men's races before `end` (every collected day)."""
    months: dict[tuple[int, int], list[date]] = defaultdict(list)
    for path in sorted((data_dir / "tables" / "entries").glob("*/*.csv")):
        day = date.fromisoformat(path.stem)
        if day < end:
            months[(day.year, day.month)].append(day)
    if jobs == 1:
        parts: Iterable[list[Field]] = [_fields_of_days(data_dir, m) for m in months.values()]
    else:
        with ProcessPoolExecutor(jobs) as pool:
            parts = list(pool.map(_fields_of_days, [data_dir] * len(months), months.values()))
    return Starts([race for part in parts for race in part])


def meetings_of(starts: Starts) -> tuple[Meetings, dict[str, int]]:
    """The S every rider took in every meeting followed by another one in the same month.

    Left out: meetings followed by another within MIN_GAP days, the pairs of cards whose B
    or H counts do not differ by the B and H of the results in between (some other race was
    counted or dropped), and an S count that went down or up by more than the races. Also
    returns how many pairs were left out for what.
    """
    own: dict[str, list[tuple[date, str, int, Run]]] = defaultdict(list)
    for i, race in enumerate(starts.fields):
        for j, run in enumerate(race.runs):
            own[run.rider].append((race.day, race.venue, i * WIDTH + j, run))
    first, last, taken, rows, cols = [], [], [], [], []
    seen = {"pairs": 0, "too_close": 0, "back_or_home_differ": 0, "impossible_s": 0}
    for races in own.values():
        races.sort(key=lambda r: r[0])
        stays: list[list[tuple[date, str, int, Run]]] = []
        for race in races:
            before = stays[-1][-1] if stays else None
            if before and before[1] == race[1] and (race[0] - before[0]).days <= 1:
                stays[-1].append(race)
            else:
                stays.append([race])
        for stay, following in zip(stays, stays[1:], strict=False):
            (day, _, _, card), (then, _, _, later) = stay[0], following[0]
            if (day.year, day.month) != (then.year, then.month):
                continue
            seen["pairs"] += 1
            if (then - stay[-1][0]).days < MIN_GAP:
                seen["too_close"] += 1
                continue
            backs, homes = (sum(getattr(r[3], k) for r in stay) for k in ("back", "home"))
            if later.backs - card.backs != backs or later.homes - card.homes != homes:
                seen["back_or_home_differ"] += 1
                continue
            s = later.starts - card.starts
            if not 0 <= s <= len(stay):
                seen["impossible_s"] += 1
                continue
            rows.extend([len(taken)] * len(stay))
            cols.extend(r[2] for r in stay)
            first.append(day.toordinal())
            last.append(stay[-1][0].toordinal())
            taken.append(s)
    shape = (len(taken), len(starts) * WIDTH)
    ridden = sparse.csr_matrix((np.ones(len(rows)), (rows, cols)), shape=shape)
    return Meetings(np.array(first, int), np.array(last, int), np.array(taken, float), ridden), seen


# --- the model ----------------------------------------------------------------------------


def _car_index(starts: Starts) -> np.ndarray:
    """Position of each rider's car weight: 0-6 in races up to car 7, 7-15 in the others."""
    large = np.where(starts.active, starts.car, 0).max(axis=1) > 7
    return np.where(starts.active, starts.car - 1 + 7 * large[:, None], 0)


def chances(starts: Starts, weights: np.ndarray, index: np.ndarray | None = None) -> np.ndarray:
    """(races, WIDTH): `predict.front_chances` with these weights, for every race."""
    index = _car_index(starts) if index is None else index
    u = weights[index] + weights[-1] * np.log1p(starts.count)
    u = np.where(starts.active, u, -np.inf)
    p = np.exp(u - u.max(axis=1, keepdims=True))
    return p / p.sum(axis=1, keepdims=True)


def rule(starts: Starts) -> np.ndarray:
    """The same for `predict.front_rider`: 1 for the rider it names."""
    most = np.where(starts.active, starts.count, -np.inf).max(axis=1, keepdims=True)
    near = starts.active & (starts.count >= most - predict.FRONT_NEAR)
    p = np.zeros(starts.count.shape)
    p[np.arange(len(starts)), np.where(near, starts.car, WIDTH + 1).argmin(axis=1)] = 1.0
    return p


def _loss(
    weights: np.ndarray,
    starts: Starts,
    index: np.ndarray,
    meetings: Meetings,
    back: sparse.csr_matrix,
) -> tuple[float, np.ndarray]:
    """Poisson loss of the S taken per meeting (+ ridge) and its gradient."""
    p = chances(starts, weights, index)
    expected = meetings.races @ p.ravel() + 1e-9
    loss = float(np.sum(expected - meetings.taken * np.log(expected)))
    by_start = (back @ (1 - meetings.taken / expected)).reshape(p.shape)
    by_u = p * (by_start - (p * by_start).sum(axis=1, keepdims=True))
    grad = np.bincount(index.ravel(), by_u.ravel(), minlength=N_WEIGHTS)
    grad[-1] = float(np.sum(by_u * np.log1p(starts.count)))
    n = max(len(meetings), 1)
    return (loss + RIDGE * float(weights @ weights)) / n, (grad + 2 * RIDGE * weights) / n


def fit_front(starts: Starts, meetings: Meetings) -> np.ndarray:
    """Car weights (car 1 is 0 in both tables) and the slope of the S count."""
    index, back = _car_index(starts), meetings.races.T.tocsr()
    guess = np.zeros(N_WEIGHTS)
    guess[-1] = 1.0
    args = (starts, index, meetings, back)
    w = minimize(_loss, guess, args=args, jac=True, method="L-BFGS-B").x
    w[:7] -= w[0]
    w[7:16] -= w[7]
    return w


def constants() -> np.ndarray:
    """The weights the prediction uses (`predict.START_CARS`, `predict.START_COUNT`)."""
    return np.array([*predict.START_CARS[7], *predict.START_CARS[9], predict.START_COUNT])


# --- how well the S taken are met --------------------------------------------------------------

RATE_EDGES = (0.0, 0.02, 0.05, 0.1, 0.2, 0.35, 0.5, 0.7, 1.0)  # expected S per race


def accuracy(p: np.ndarray, meetings: Meetings) -> dict[str, Any]:
    """S taken in the meetings against the sums of `p` over the rider's races there."""
    expected, taken = meetings.races @ p.ravel(), meetings.taken
    varies = expected.std() > 0 and taken.std() > 0
    n = np.asarray(meetings.races.sum(axis=1)).ravel()
    bins = []
    for lo, hi in zip(RATE_EDGES, RATE_EDGES[1:], strict=False):
        at = (expected / n >= lo) & ((expected / n < hi) | (hi == RATE_EDGES[-1]))
        if at.any():
            bins.append(
                {"from": lo, "to": hi, "races": int(n[at].sum()),
                 "expected": round(float(expected[at].sum() / n[at].sum()), 4),
                 "taken": round(float(taken[at].sum() / n[at].sum()), 4)}
            )  # fmt: skip
    return {
        "squared_error": round(float(np.mean((taken - expected) ** 2)), 4),
        "correlation": round(float(np.corrcoef(expected, taken)[0, 1]), 3) if varies else None,
        "slope": round(float(np.polyfit(expected, taken, 1)[0]), 3) if varies else None,
        "taken_per_expected": round(float(taken.sum() / expected.sum()), 3),
        "s_per_race": bins,
    }


def front_model_summary(
    starts: Starts, fit_to: date, check_from: date, check_to: date
) -> dict[str, Any]:
    """Weights fitted on the meetings up to `fit_to`, and how they, the weights in use and
    the rule they may replace meet the S taken in the meetings of check_from..check_to."""
    meetings, seen = meetings_of(starts)
    train = meetings.take(meetings.last <= fit_to.toordinal())
    check = meetings.take(
        (meetings.first >= check_from.toordinal()) & (meetings.last <= check_to.toordinal())
    )
    w = fit_front(starts, train)
    ways = {
        "rule": rule(starts),
        "chance_in_use": chances(starts, constants()),
        "chance_fitted": chances(starts, w),
    }
    return {
        "meetings": {**seen, "used": len(meetings)},
        "fitted": {
            "meetings": len(train),
            "cars_to_7": [round(float(v), 2) for v in w[:7]],
            "cars_to_9": [round(float(v), 2) for v in w[7:16]],
            "s_count": round(float(w[-1]), 2),
        },
        "check": {"meetings": len(check)}
        | ({name: accuracy(p, check) for name, p in ways.items()} if len(check) else {}),
    }
