"""Rider ratings from finishing orders, accounting for the strength of the opponents.

The official race score averages per-race points that depend on the programme
and the finishing position, not on who the opponents were. Here every race's
finishing order is modelled with a Plackett–Luce model: rider i has a strength
gamma_i and, at each place, the next finisher is drawn among the remaining
riders with probability proportional to gamma. Beating strong riders therefore
counts more than beating weak ones, and riders who changed class link the
S級 / A級 scales through the races they ran in both.

Fitting is the MAP estimate under a Gamma(a, b) prior (Caron & Doucet 2012; the
log posterior is concave in log gamma and is maximised with L-BFGS), each race
weighted by its age with an exponential decay (half-life in days). Riders who
dead-heat share the same choice, so the race says nothing about which of them is
better. Only races before `as_of` are used, so a rating can be evaluated against
that day's results without leakage.

theta = log(gamma) is the rating; `Ratings.calibration` maps it onto the
official score scale for display ("score equivalent").
"""

from __future__ import annotations

import csv
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import numpy as np
from scipy.optimize import minimize

from keirin.score import tier

DEFAULT_HALF_LIFE = 180.0  # days; chosen on 2025-01..06, like the two below (docs/rating.md)
DEFAULT_PRIOR = (2.0, 1.0)  # Gamma(a, b): one pseudo win and one pseudo exposure
DEFAULT_PLACES: int | None = None  # use the whole finishing order
HISTORY_DAYS = 3 * 365  # `weekly` reads no older races (they weigh less than 1.5%)


@dataclass(frozen=True)
class RaceOrder:
    date: date
    order: tuple[str, ...]  # racer ids of the finishers, winner first
    tiers: tuple[str | None, ...]  # each finisher's tier at race time
    tied: tuple[bool, ...] = ()  # finisher dead-heated with the one before; () = no dead heat


def load_orders(data_dir: Path, since: date | None = None) -> list[RaceOrder]:
    """Finishing orders of every collected race (riders without a place are left out)."""
    orders = []
    for path in sorted((data_dir / "tables" / "entries").glob("*/*.csv")):
        day = date.fromisoformat(path.stem)
        if since and day < since:
            continue
        races: dict[tuple[str, str], list[tuple[int, str, str | None]]] = defaultdict(list)
        with path.open(encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if row["finish_pos"] and row["racer_id"]:
                    races[(row["venue_code"], row["race_no"])].append(
                        (int(row["finish_pos"]), row["racer_id"], tier(row["class"]))
                    )
        for key in sorted(races):
            finishers = sorted(races[key])
            if len(finishers) >= 2:
                places = [p for p, _, _ in finishers]
                tied = (False, *(a == b for a, b in zip(places, places[1:], strict=False)))
                orders.append(
                    RaceOrder(
                        day,
                        tuple(r for _, r, _ in finishers),
                        tuple(t for _, _, t in finishers),
                        tied if any(tied) else (),
                    )
                )
    return orders


@dataclass
class Ratings:
    as_of: date
    theta: dict[str, float]  # racer_id -> log strength
    weight: dict[str, float]  # racer_id -> time-weighted number of races
    tier: dict[str, str | None]  # racer_id -> tier in the latest race

    def calibration(
        self, reference: dict[str, float], min_weight: float = 5.0
    ) -> dict[str, tuple[float, float]]:
        """Linear maps theta -> score, one per pool (men's tiers share a scale; L級 apart).

        Fitted by least squares on riders with a known official score
        (`reference`, racer_id -> score) and enough races.
        """
        pools: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for racer_id, score in reference.items():
            if racer_id in self.theta and self.weight[racer_id] >= min_weight:
                pools[_pool(self.tier.get(racer_id))].append((self.theta[racer_id], score))
        maps = {}
        for pool, points in pools.items():
            if len(points) < 10:
                continue
            x, y = np.array(points).T
            slope, intercept = np.polyfit(x, y, 1)
            maps[pool] = (float(intercept), float(slope))
        return maps

    def score_equivalent(self, racer_id: str, maps: dict[str, tuple[float, float]]) -> float | None:
        if racer_id not in self.theta:
            return None
        coef = maps.get(_pool(self.tier.get(racer_id)))
        if coef is None:
            return None
        return round(coef[0] + coef[1] * self.theta[racer_id], 2)


def _pool(t: str | None) -> str:
    return "L" if t == "L" else "men"


@dataclass(frozen=True)
class OrderTable:
    """The finishing orders as arrays (races x widest field), to fit many dates quickly."""

    ids: list[str]
    day: np.ndarray  # ordinal, ascending
    order: np.ndarray  # rider index by finishing position, -1 = empty
    first: np.ndarray  # position of the first and the last rider of the dead heat ...
    last: np.ndarray  # ... (both the rider's own position when there is none)
    tier: np.ndarray  # index into `tiers`
    tiers: list[str | None]


def order_table(orders: list[RaceOrder]) -> OrderTable:
    orders = sorted(orders, key=lambda o: o.date)
    ids = sorted({r for o in orders for r in o.order})
    tiers = sorted({t for o in orders for t in o.tiers}, key=str)
    index, code = {r: i for i, r in enumerate(ids)}, {t: i for i, t in enumerate(tiers)}
    shape = (len(orders), max((len(o.order) for o in orders), default=0))
    order, tier_code = np.full(shape, -1, dtype=np.int64), np.zeros(shape, dtype=np.int64)
    first = np.broadcast_to(np.arange(shape[1]), shape).copy()
    last = first.copy()
    for row, o in enumerate(orders):
        n = len(o.order)
        order[row, :n] = [index[r] for r in o.order]
        tier_code[row, :n] = [code[t] for t in o.tiers]
        for k in range(1, n if o.tied else 0):
            if o.tied[k]:
                first[row, k] = first[row, k - 1]
        for k in range(n - 2, -1 if o.tied else n, -1):
            if o.tied[k + 1]:
                last[row, k] = last[row, k + 1]
    day = np.array([o.date.toordinal() for o in orders], dtype=np.int64)
    return OrderTable(ids, day, order, first, last, tier_code, tiers)


def choices(table: OrderTable, use: np.ndarray, places: int | None) -> np.ndarray:
    """The choices that count: the finisher at each position against everybody still behind.

    The last finisher is forced (nobody is left to beat), unless they dead-heated.
    `places` keeps the choices of the first places only (3 = who came 1st, 2nd, 3rd).
    """
    first, order = table.first[use], table.order[use]
    finishers = (order >= 0).sum(axis=1)[:, None]
    picks = (order >= 0) & (first < finishers - 1)
    return picks if places is None else picks & (first < places)


def fit(
    orders: list[RaceOrder] | OrderTable,
    as_of: date,
    *,
    half_life: float = DEFAULT_HALF_LIFE,
    prior: tuple[float, float] = DEFAULT_PRIOR,
    places: int | None = DEFAULT_PLACES,
    init: dict[str, float] | None = None,
    tol: float = 1e-3,
) -> Ratings:
    """Ratings from the races before `as_of`.

    `init` only makes the fit start closer. It stops when no scaled gradient is above `tol`
    (1e-3 leaves theta within about 0.0003 of the maximum on three years of races).
    """
    table = orders if isinstance(orders, OrderTable) else order_table(orders)
    use = table.day < as_of.toordinal()
    if not use.any():
        return Ratings(as_of, {}, {}, {})
    order, first, last = table.order[use], table.first[use], table.last[use]
    n, present, picks = len(table.ids), order >= 0, choices(table, use, places)
    race_weight = 0.5 ** ((as_of.toordinal() - table.day[use]) / half_life)
    weights = np.broadcast_to(race_weight[:, None], order.shape)
    riders, safe = order[present], np.where(present, order, 0)
    wins = np.bincount(order[picks], weights=weights[picks], minlength=n)
    exposure = np.bincount(riders, weights=weights[present], minlength=n)
    pick_weight = np.where(picks, weights, 0.0)
    a, b = prior
    scale = 1.0 / np.sqrt(exposure + b)  # makes the curvature about the same for everybody

    def loss(x: np.ndarray) -> tuple[float, np.ndarray]:
        theta = x * scale
        gamma = np.exp(theta)
        remaining = np.cumsum(np.where(present, gamma[safe], 0.0)[:, ::-1], axis=1)[:, ::-1]
        # Everybody in a dead heat was picked from the riders behind the first of them.
        field = np.where(picks, np.take_along_axis(remaining, first, axis=1), 1.0)
        value = (pick_weight * np.log(field)).sum() - wins @ theta
        value += b * gamma.sum() - (a - 1) * theta.sum()
        # A rider was there to be picked up to their own place (the end of their dead heat).
        taken = np.take_along_axis(np.cumsum(pick_weight / field, axis=1), last, axis=1)
        there = np.bincount(riders, weights=taken[present], minlength=n)
        return value, (gamma * (b + there) - wins - (a - 1)) * scale

    start = np.array([(init or {}).get(r, 0.0) for r in table.ids]) / scale
    options = {"maxiter": 2000, "maxfun": 5000, "maxcor": 20, "ftol": 0.0, "gtol": tol}
    theta = minimize(loss, start, jac=True, method="L-BFGS-B", options=options).x * scale

    latest = np.zeros(n, dtype=np.int64)
    latest[riders] = table.tier[use][present]  # chronological: the last race stays
    seen = np.flatnonzero(exposure > 0)
    return Ratings(
        as_of,
        {table.ids[i]: float(theta[i]) for i in seen},
        {table.ids[i]: float(exposure[i]) for i in seen},
        {table.ids[i]: table.tiers[latest[i]] for i in seen},
    )


def monday(day: date) -> date:
    """The Monday whose ratings the races of `day` read."""
    return day - timedelta(days=day.weekday())


def weekly(data_dir: Path, start: date, end: date) -> dict[date, dict[str, float]]:
    """Monday -> racer_id -> theta from the races before it, for the races of start..end.

    The fits stop a little early (theta within about 0.004): the viewer waits for them.
    """
    table = order_table(load_orders(data_dir, since=end - timedelta(days=HISTORY_DAYS)))
    out: dict[date, dict[str, float]] = {}
    day, init = monday(start), None
    while day <= end:
        out[day] = init = fit(table, day, init=init, tol=3e-3).theta
        day += timedelta(days=7)
    return out


def latest_cards(data_dir: Path, before: date) -> dict[str, dict[str, str]]:
    """Each rider's latest race card row (name, class, official score) before a day."""
    latest: dict[str, dict[str, str]] = {}
    for path in sorted((data_dir / "tables" / "entries").glob("*/*.csv")):
        if date.fromisoformat(path.stem) >= before:
            continue
        with path.open(encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if row["racer_id"] and row["score"]:
                    latest[row["racer_id"]] = row
    return latest
