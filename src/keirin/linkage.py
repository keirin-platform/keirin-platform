"""The linkage of the line in the prediction (ラインの連動). See docs/prediction.md.

The model of predict.py picks the 1st, 2nd and 3rd one after another by the strength of the
riders left, whoever won. Two parts add what the riders of a line do together:

- link (つながり): once the winner is known, the riders of the same line are more (or less)
  likely to follow, by where they ride seen from the winner (and from the second).
- lead (主導権): first the chance of every line to hold the lead with half a lap to go (the B
  of the results), then the order given that line leads, mixed with those chances.

Who took the B is known in the races to learn from, so both steps of `lead` are fitted on
their own; the prediction never reads it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from scipy.optimize import minimize
from scipy.special import logsumexp

from keirin import predict, research, strength
from keirin.debut import Debuts
from keirin.newcomers import Newcomers
from keirin.predict import FEATURES, KC, L2, K, LineChances, Lines, Model, Race, Scored
from keirin.score import History

log = logging.getLogger(__name__)

COL = {name: i for i, name in enumerate(FEATURES)}
HEAD_READS = (  # card features that weigh differently for the leader of a line
    "back", "home", "start", "attack", "nige_style", "rating", "score", "win", "age", "form",
)  # fmt: skip
ALONE_READS = ("back", "attack", "rating")


@dataclass(frozen=True)
class Batch:
    """Races of the same shape: (races, width, ...), padded."""

    x: np.ndarray
    mask: np.ndarray
    line: np.ndarray  # -1: no rider
    pos: np.ndarray
    size: np.ndarray

    @property
    def head(self) -> np.ndarray:
        return self.mask & (self.pos == 1) & (self.size > 1)

    @property
    def alone(self) -> np.ndarray:
        return self.mask & (self.size == 1)

    def __getitem__(self, rows: np.ndarray) -> Batch:
        return Batch(
            self.x[rows], self.mask[rows], self.line[rows], self.pos[rows], self.size[rows]
        )


def pack(races: list[tuple[np.ndarray, Lines]]) -> Batch:
    """Columns after FEATURES (upper.py adds some) count as features of the line."""
    width = max(len(x) for x, _ in races)
    shape = (len(races), width)
    x, mask = np.zeros((*shape, races[0][0].shape[1])), np.zeros(shape, bool)
    line, pos, size = np.full(shape, -1), np.zeros(shape, int), np.zeros(shape, int)
    for i, (features, lines) in enumerate(races):
        n = len(features)
        x[i, :n], mask[i, :n] = features, True
        line[i, :n], pos[i, :n], size[i, :n] = lines.line, lines.pos, lines.size
    return Batch(x, mask, line, pos, size)


# --- features ------------------------------------------------------------------------------


def lead_features(b: Batch) -> np.ndarray:
    """What decides who takes the B: the features of the prediction, and apart for the leader
    of a line and for a rider alone."""
    head, alone = b.head, b.alone
    extra = [head, alone, head * (b.size - 2)]
    extra += [head * b.x[..., COL[f]] for f in HEAD_READS]
    extra += [alone * b.x[..., COL[f]] for f in ALONE_READS]
    return np.concatenate([b.x, np.stack(extra, axis=-1)], axis=-1)


def given_lead(b: Batch, leading: np.ndarray) -> np.ndarray:
    """What it changes for every rider that the line `leading` (one per race) has the lead."""
    inside = b.mask & (b.line == leading[:, None])
    head, alone = inside & b.head, inside & b.alone
    second, back = inside & (b.pos == 2), inside & (b.pos > 2)
    rival = ~inside & b.head
    attack, rating = b.x[..., COL["attack"]], b.x[..., COL["rating"]]
    columns = [
        head, second, back, alone, rival,
        head * (b.size - 2), second * (b.size - 2),
        head * rating, second * rating,
        head * attack, second * attack, rival * attack,
    ]  # fmt: skip
    return np.stack(columns, axis=-1).astype(float)


def _seen_from(b: Batch, rider: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(same line as `rider`, places behind them), for every rider of every race."""
    rows = np.arange(len(rider))
    same = b.mask & (b.line == b.line[rows, rider][:, None])
    return same, b.pos - b.pos[rows, rider][:, None]


def after_first(b: Batch, first: np.ndarray) -> np.ndarray:
    """Where every rider rides seen from the winner, for the 2nd place."""
    same, behind = _seen_from(b, first)
    led = (b.pos[np.arange(len(first)), first] == 1)[:, None]  # the winner led the line
    columns = [
        same & (behind == 1) & led,
        same & (behind == 1) & ~led,
        same & (behind == -1),
        same & (behind >= 2),
        same & (behind <= -2),
    ]
    return np.stack(columns, axis=-1).astype(float)


def after_second(b: Batch, first: np.ndarray, second: np.ndarray) -> np.ndarray:
    """Where every rider rides seen from the first two, for the 3rd place."""
    with_first, behind_first = _seen_from(b, first)
    with_second, behind_second = _seen_from(b, second)
    both = with_first & with_second
    first_only, second_only = with_first & ~both, with_second & ~both
    columns = [both, both & (b.pos == 1)]
    for only, behind in ((first_only, behind_first), (second_only, behind_second)):
        columns += [only & (behind == 1), only & (behind == -1), only & (np.abs(behind) > 1)]
    return np.stack(columns, axis=-1).astype(float)


N_GIVEN, N_FIRST, N_SECOND = 12, 5, 8
N_LEAD = K + 3 + len(HEAD_READS) + len(ALONE_READS)


# --- fitting ---------------------------------------------------------------------------------


def _spread(x: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """The size of every feature: the search runs in these units (see `predict.fit`)."""
    size = np.sqrt((x[mask] ** 2).mean(axis=0))
    size[size == 0] = 1.0
    return size


def _solve(objective, n: int, what: str) -> np.ndarray:
    result = minimize(objective, np.zeros(n), jac=True, method="L-BFGS-B")
    if not result.success:
        log.warning("%s: the fit did not converge (%s)", what, result.message)
    return result.x


def _choice(u: np.ndarray, mask: np.ndarray, chosen: np.ndarray) -> tuple[float, np.ndarray]:
    """Log-likelihood of the riders chosen, and its slope in the utilities."""
    rows = np.arange(len(chosen))
    z = np.where(mask, u, -np.inf)
    total = logsumexp(z, axis=1)
    slope = -np.exp(z - total[:, None])
    slope[rows, chosen] += 1.0
    return float((u[rows, chosen] - total).sum()), slope


def _fit_lead(b: Batch, lead: np.ndarray) -> np.ndarray:
    x = lead_features(b)
    size = _spread(x, b.mask)
    x = x / size

    def objective(w: np.ndarray) -> tuple[float, np.ndarray]:
        value, slope = _choice(x @ w, b.mask, lead)
        grad = np.einsum("rw,rwk->k", slope, x)
        return -value / len(x) + L2 * float(w @ w), -grad / len(x) + 2 * L2 * w

    return _solve(objective, x.shape[-1], "lead") / size


@dataclass(frozen=True)
class Weights:
    card: np.ndarray
    line1: np.ndarray  # line features (and those of a known lead) for the 1st place
    line23: np.ndarray  # ... for the 2nd and 3rd
    second: np.ndarray  # after_first (0 without the link)
    third: np.ndarray  # after_second
    t2: float
    t3: float


def order_objective(b: Batch, order: np.ndarray, given: np.ndarray | None, link: bool):
    """(objective, where its parts end, the units of the card and of the line features).

    The model of predict.py (the same stages and temperatures) with the features of a known
    lead in both line parts, and the relations to the first two added. The penalty differs:
    it weighs every feature in units of its own size, not in the raw units of predict.py.
    """
    rows = np.arange(len(order))
    card, line = b.x[..., :KC], b.x[..., KC:]
    if given is not None:
        line = np.concatenate([line, given], axis=-1)
    card_size, line_size = _spread(card, b.mask), _spread(line, b.mask)
    card, line = card / card_size, line / line_size
    left2 = b.mask.copy()
    left2[rows, order[:, 0]] = False
    left3 = left2.copy()
    left3[rows, order[:, 1]] = False
    second = after_first(b, order[:, 0])
    third = after_second(b, order[:, 0], order[:, 1])
    nl = line.shape[-1]
    ends = np.cumsum([KC, nl, nl, N_FIRST, N_SECOND])

    def objective(w: np.ndarray) -> tuple[float, np.ndarray]:
        beta, g1, g23, f2, f3, warmth = np.split(w, ends)
        t2, t3 = np.exp(warmth)
        base = card @ beta
        u23 = base + line @ g23
        grad = np.zeros_like(w)
        out = np.split(grad, ends)  # views
        value, slope = _choice(base + line @ g1, b.mask, order[:, 0])
        out[0] += np.einsum("rw,rwk->k", slope, card)
        out[1] += np.einsum("rw,rwk->k", slope, line)
        for k, (t, left, seen, f) in enumerate(((t2, left2, second, f2), (t3, left3, third, f3))):
            u = t * u23 + (seen @ f if link else 0.0)
            part, slope = _choice(u, left, order[:, k + 1])
            value += part
            out[0] += t * np.einsum("rw,rwk->k", slope, card)
            out[2] += t * np.einsum("rw,rwk->k", slope, line)
            if link:
                out[3 + k] += np.einsum("rw,rwk->k", slope, seen)
            out[5][k] += t * float((slope * u23).sum())
        w0 = w.copy()
        w0[ends[-1] :] = 0.0  # no penalty on the temperatures
        n = len(order)
        return -value / n + L2 * float(w0 @ w0), -grad / n + 2 * L2 * w0

    return objective, ends, card_size, line_size


def _fit_order(b: Batch, order: np.ndarray, given: np.ndarray | None, link: bool) -> Weights:
    objective, ends, card_size, line_size = order_objective(b, order, given, link)
    beta, g1, g23, f2, f3, warmth = np.split(_solve(objective, ends[-1] + 2, "order"), ends)
    t2, t3 = np.exp(warmth)
    return Weights(beta / card_size, g1 / line_size, g23 / line_size, f2, f3, float(t2), float(t3))


def _orders(w: Weights, b: Batch, given: np.ndarray | None) -> np.ndarray:
    """(races, width, width, width): chance of a, b and c finishing 1st, 2nd and 3rd."""
    line = b.x[..., KC:] if given is None else np.concatenate([b.x[..., KC:], given], axis=-1)
    base = b.x[..., :KC] @ w.card
    u23 = base + line @ w.line23
    races, width = b.mask.shape

    def draw(u: np.ndarray, left: np.ndarray) -> np.ndarray:
        z = np.where(left, u, -np.inf)
        return np.exp(z - logsumexp(z, axis=1)[:, None])

    win = draw(base + line @ w.line1, b.mask)
    out = np.zeros((races, width, width, width))
    for first in range(width):
        rows = np.flatnonzero(b.mask[:, first])
        some = b[rows]
        left = some.mask.copy()
        left[:, first] = False
        seen = after_first(some, np.full(len(rows), first)) @ w.second
        p2 = win[rows, first][:, None] * draw(w.t2 * u23[rows] + seen, left)
        for second in range(width):
            at = np.flatnonzero(left[:, second])
            if second == first or not len(at):
                continue
            fewer = some[at]
            rest = left[at].copy()
            rest[:, second] = False
            ones = np.ones(len(at), int)
            seen = after_second(fewer, first * ones, second * ones) @ w.third
            p3 = draw(w.t3 * u23[rows[at]] + seen, rest)
            out[rows[at], first, second] = p2[at, second][:, None] * p3
    return out


@dataclass(frozen=True)
class Linked:
    """The fitted model of one class."""

    order: Weights
    lead: np.ndarray | None  # weights of who takes the B; None: without the lead

    def leads(self, b: Batch) -> np.ndarray:
        """(races, lines): chance of every line to take the B."""
        z = np.where(b.mask, lead_features(b) @ self.lead, -np.inf)
        p = np.exp(z - logsumexp(z, axis=1)[:, None])
        return np.stack([(p * (b.line == k)).sum(axis=1) for k in range(b.line.max() + 1)], axis=1)

    def orders(self, b: Batch) -> np.ndarray:
        """(races, width, width, width) as `_orders`, over every line that may lead."""
        if self.lead is None:
            return _orders(self.order, b, None)
        chances = self.leads(b)
        out = np.zeros((*b.mask.shape, b.mask.shape[1], b.mask.shape[1]))
        for k in range(chances.shape[1]):
            rows = np.flatnonzero((b.line == k).any(axis=1))
            some = b[rows]
            given = given_lead(some, np.full(len(rows), k))
            out[rows] += chances[rows, k][:, None, None, None] * _orders(self.order, some, given)
        return out

    def race(self, x: np.ndarray, lines: Lines) -> LineChances:
        """One race of three riders or more."""
        b = pack([(x, lines)])
        orders = self.orders(b)
        place = places(orders)[0]
        count = int(lines.line.max()) + 1
        return LineChances(
            place,
            np.full(count, np.nan) if self.lead is None else self.leads(b)[0],
            np.array([place[lines.line == k, 0].sum() for k in range(count)]),
            same_line_first_two(orders, b.line)[0],
        )


def fit(races: list[Race], *, link: bool, lead: bool) -> Linked:
    """The model of one class, from races with lines (and a known B for `lead`)."""
    known = [r for r in races if r.lines is not None and (r.lead is not None or not lead)]
    b = pack([(r.x, r.lines) for r in known])
    order = np.array([r.order[:3] for r in known])
    if not lead:
        return Linked(_fit_order(b, order, None, link), None)
    took = np.array([r.lead for r in known])
    given = given_lead(b, b.line[np.arange(len(known)), took])
    return Linked(_fit_order(b, order, given, link), _fit_lead(b, took))


def places(orders: np.ndarray) -> np.ndarray:
    """(..., riders, 3) win / top 2 / top 3 from the chances of the orders."""
    first, second = orders.sum(axis=(-2, -1)), orders.sum(axis=(-3, -1))
    third = orders.sum(axis=(-3, -2))
    return np.stack([first, first + second, first + second + third], axis=-1)


def same_line_first_two(orders: np.ndarray, line: np.ndarray) -> np.ndarray:
    """(races, lines): chance that the line takes both the 1st and the 2nd place."""
    pairs = orders.sum(axis=-1)
    return np.stack(
        [
            np.einsum("rab,ra,rb->r", pairs, line == k, line == k)
            for k in range(int(line.max()) + 1)
        ],
        axis=1,
    )


def line_pairs(line: np.ndarray, pos: np.ndarray) -> np.ndarray:
    """(pairs, riders, riders): two riders of one line (LAW-001: rivals for a place are out),
    whatever they ride at, next to each other and further apart."""
    gap = np.abs(pos[:, None] - pos[None, :]) * (line[:, None] == line[None, :])
    return np.stack([gap > 0, gap == 1, gap > 1])


def pairs_in_top3(orders: np.ndarray, pairs: np.ndarray) -> np.ndarray:
    """(pairs,): how many of the pairs are expected among the first three of a race."""
    both = orders.sum(axis=2) + orders.sum(axis=1) + orders.sum(axis=0)  # (a, b), (a, c), (b, c)
    return np.einsum("ab,kab->k", both, pairs)


def fit_model(races: list[Race], *, min_races: int = predict.MIN_RACES) -> Model:
    """The model of the viewer: predict.py, and the linkage of the line on top for the men.

    A guessed formation is read by predict.py alone: the linkage made the winners of S級
    worse there (docs/prediction.md).
    """
    model = predict.fit(races, min_races=min_races)
    for group in sorted({"A", "S"} & set(model.params)):
        members = [r for r in races if r.group == group]
        known = sum(r.lead is not None for r in members)  # always, in the collected data
        model.linked[group] = fit(members, link=True, lead=known >= min_races)
    return model


def fit_recent(
    data_dir: Path, days: int = predict.TRAINING_DAYS, history: History | None = None
) -> Model:
    """The model of the viewer, fitted on the latest `days` days of collected data."""
    start = predict.recent_start(data_dir, days)
    if start is None:
        return fit_model([])
    debuts = Debuts.from_tables(data_dir)
    races, ratings = predict.load_rated_races(
        data_dir, start, start + timedelta(days=days), history, debuts
    )
    model = fit_model(races)
    model.ratings, model.debuts = ratings, debuts
    return model


# --- evaluation --------------------------------------------------------------------------------

VARIANTS = {  # (link, lead); "base" is the model of predict.py
    "link": (True, False),
    "two_stage": (False, True),
    "link+two_stage": (True, True),
}
# Decided before the evaluation (docs/prediction.md): the measure judged and its practical size
JUDGED = {"link": ("brier_top3", 0.0005), "two_stage": ("log_loss", 0.002)}
GUARDED = ("log_loss", "brier_top2", "brier_top3")  # none may get clearly worse for the men
LEAD_EDGES = (0.0, 0.1, 0.25, 0.4, 0.6, 0.8, 1.0)


@dataclass(frozen=True)
class LinkedRace:
    """A race predicted by every variant, with what the places of the riders do not show."""

    scored: Scored
    order_loss: dict[str, float]  # -log of the chance of the 1st, 2nd and 3rd in order
    first_two: dict[str, float]  # chance that the 1st and the 2nd come from one line
    first_two_seen: bool
    leads: np.ndarray  # chance of every line to take the B
    lead_line: int | None
    pairs: dict[str, np.ndarray]  # `line_pairs` expected in the top 3
    pairs_seen: np.ndarray
    shuffled: float  # pairs in the top 3 minus those of "base", the riders shuffled over the lines


def linked_races(
    today: list[Race], b: Batch, orders: dict[str, np.ndarray], leads: np.ndarray
) -> list[LinkedRace]:
    """The races of `b` with the orders every variant expects; `shuffled` is of the first one."""
    place = {name: places(o) for name, o in orders.items()}
    two = {name: same_line_first_two(o, b.line).sum(axis=1) for name, o in orders.items()}
    rng, out = np.random.default_rng(today[0].day.toordinal()), []
    for i, r in enumerate(today):
        n, (first, second, third) = len(r.x), r.order[:3]
        own = {name: o[i, :n, :n, :n] for name, o in orders.items()}
        seen = np.zeros((n, n, n))
        seen[first, second, third] = 1.0
        pairs, p = line_pairs(r.lines.line, r.lines.pos), rng.permutation(n)
        false = line_pairs(r.lines.line[p], r.lines.pos[p])
        out.append(
            LinkedRace(
                Scored(r, {name: p[i, :n] for name, p in place.items()}),
                {
                    name: -float(np.log(max(o[i, first, second, third], 1e-12)))
                    for name, o in orders.items()
                },
                {name: float(p[i]) for name, p in two.items()},
                bool(r.lines.line[first] == r.lines.line[second]),
                leads[i, : r.lines.line.max() + 1],
                None if r.lead is None else int(r.lines.line[r.lead]),
                {name: pairs_in_top3(o, pairs) for name, o in own.items()},
                pairs_in_top3(seen, pairs),
                float((pairs_in_top3(seen, false) - pairs_in_top3(own[next(iter(own))], false))[0]),
            )
        )
    return out


def _score_block(train: list[Race], test: list[Race], min_races: int) -> list[LinkedRace]:
    out = []
    for group in ("A", "S"):
        members, today = [[r for r in part if r.group == group] for part in (train, test)]
        if len(members) < min_races or not today:
            continue
        theta = predict.fit(members, min_races=min_races).params[group]
        models = {n: fit(members, link=k, lead=d) for n, (k, d) in VARIANTS.items()}
        b = pack([(r.x, r.lines) for r in today])
        width = b.mask.shape[1]
        orders = {"base": np.zeros((len(today), width, width, width))}
        for i, r in enumerate(today):
            n = len(r.x)
            orders["base"][i, :n, :n, :n] = predict.top3_order_probabilities(theta, r.x)
        orders |= {name: m.orders(b) for name, m in models.items()}
        out += linked_races(today, b, orders, models["link+two_stage"].leads(b))
    return out


def walk_forward[T](
    races: list[Race],
    start: date,
    end: date,
    *,
    days: int,
    step: int,
    min_races: int,
    jobs: int,
    score: Callable[[list[Race], list[Race], int], list[T]] = _score_block,
) -> list[T]:
    """As `predict.walk_forward`, for the men; `score` fits a block and predicts the next."""
    men = [r for r in races if r.group in ("A", "S") and r.lines is not None]
    blocks, block = [], start
    while block < end:
        following = min(block + timedelta(days=step), end)
        train = [r for r in men if block - timedelta(days=days) <= r.day < block]
        blocks.append((train, [r for r in men if block <= r.day < following]))
        block = following
    if jobs == 1:
        return [s for b in blocks for s in score(*b, min_races)]
    with ProcessPoolExecutor(jobs) as pool:
        waiting = [pool.submit(score, *b, min_races) for b in blocks]
        return [s for w in waiting for s in w.result()]


def judge(
    by_segment: dict[str, dict[str, Any]], variant: str, measure: str, practical: float
) -> dict[str, Any]:
    """入れる / 入れない / 保留 by the change of `measure` for the men (docs/prediction.md)."""
    men = by_segment["men"][variant]
    groups = {g: by_segment[g][variant][measure] for g in ("A", "S") if by_segment.get(g)}
    entry = men[measure]
    decision = predict.decide_feature(
        entry["change"],
        tuple(entry["ci95"]),
        tuple(entry["halves"]),
        tuple(g["ci95"][0] for g in groups.values()),
        practical,
    )
    worse = [m for m in GUARDED if men[m]["ci95"][0] > 0]
    if decision == "入れる" and worse:
        decision = "保留"
    return {
        "measure": measure,
        **entry,
        "practical": practical,
        "by_group": groups,
        "worse": worse,
        "decision": decision,
    }


def linked_measures(races: list[LinkedRace], base: str, n_boot: int) -> dict[str, Any]:
    """The orders and the pairs of a line, which no place of a single rider shows."""
    rng = np.random.default_rng(0)
    names = list(races[0].order_loss)
    loss = np.array([[r.order_loss[n] for n in names] for r in races])
    change = loss - loss[:, [names.index(base)]]
    boot = np.array(
        [change[rng.integers(0, len(races), len(races))].mean(axis=0) for _ in range(n_boot)]
    )
    out: dict[str, Any] = {
        "races": len(races),
        "first_two_seen": round(float(np.mean([r.first_two_seen for r in races])), 4),
    }
    for k, name in enumerate(names):
        out[name] = {
            "order_loss": round(float(loss[:, k].mean()), 4),
            "change": round(float(change[:, k].mean()), 4),
            "ci95": [round(float(q), 4) for q in np.quantile(boot[:, k], [0.025, 0.975])],
            "first_two": round(float(np.mean([r.first_two[name] for r in races])), 4),
        }
    return out


def _excess(values: np.ndarray, days: np.ndarray, n_boot: int) -> dict[str, Any]:
    middle = np.sort(days)[(len(days) - 1) // 2]
    halves = [float(values[part].mean()) for part in (days <= middle, days > middle) if part.any()]
    ci = research.bootstrap_ci(values, n_boot=n_boot)
    return {
        "per_race": round(float(values.mean()), 4),
        "ci95": [round(v, 4) for v in ci],
        "halves": [round(v, 4) for v in halves],
        "decision": research.decide(ci, tuple(halves), research.LINKAGE_PRACTICAL),
    }


def pair_measures(races: list[LinkedRace], n_boot: int) -> dict[str, Any]:
    """Pairs of a line in the top 3, seen minus expected: what LAW-001 of keirin-research counts,
    against models that know where in the line everybody rides."""
    days = np.array([r.scored.race.day.toordinal() for r in races])
    seen = np.array([r.pairs_seen for r in races])
    out: dict[str, Any] = {"seen": [int(v) for v in seen.sum(axis=0)]}
    for name in races[0].pairs:
        said = np.array([r.pairs[name] for r in races])
        kinds = zip(("all", "next", "apart"), (seen - said).T, said.sum(axis=0), strict=True)
        out[name] = {
            k: {"expected": round(float(total), 1), **_excess(v, days, n_boot)}
            for k, v, total in kinds
        }
    out["shuffled"] = _excess(np.array([r.shuffled for r in races]), days, n_boot)
    return out


def _most_backs(race: Race) -> int:
    """The line whose leader has the most B on the card (the better score when equal)."""
    heads = np.flatnonzero(race.lines.pos == 1)
    best = max(heads, key=lambda i: (race.x[i, COL["back"]], race.x[i, COL["score"]]))
    return int(race.lines.line[best])


def lead_measures(races: list[LinkedRace]) -> dict[str, Any]:
    """How the chances to take the B meet who took it."""
    seen = [r for r in races if r.lead_line is not None]
    p = np.concatenate([r.leads for r in seen])
    y = np.concatenate([np.arange(len(r.leads)) == r.lead_line for r in seen])
    bins = []
    for low, high in zip(LEAD_EDGES[:-1], LEAD_EDGES[1:], strict=True):
        part = (p >= low) & ((p < high) | (high == 1.0))
        if part.any():
            said, was = (round(float(v[part].mean()), 4) for v in (p, y))
            bins.append({"from": low, "lines": int(part.sum()), "said": said, "was": was})
    return {
        "races": len(seen),
        "log_loss": round(float(np.mean([-np.log(r.leads[r.lead_line]) for r in seen])), 4),
        "log_loss_even": round(float(np.mean([np.log(len(r.leads)) for r in seen])), 4),
        "hit": round(float(np.mean([r.leads.argmax() == r.lead_line for r in seen])), 4),
        "hit_most_backs": round(
            float(np.mean([_most_backs(r.scored.race) == r.lead_line for r in seen])), 4
        ),
        "bins": bins,
    }


def summarise(
    races: list[LinkedRace],
    *,
    new_from: date | None,
    n_boot: int,
    newcomers: Newcomers | None = None,
) -> dict[str, Any]:
    """The pairs are counted again without the races of `newcomers` (docs/new-riders-check.md)."""
    scored = [r.scored for r in races]
    segments = strength.form_segments([s.race for s in scored])
    longest = np.array([int(s.race.lines.size.max()) for s in scored])
    segments |= {
        "longest_2": longest == 2,
        "longest_3": longest == 3,
        "longest_4_up": longest >= 4,
    }
    options = {"new_from": new_from, "segments": segments, "n_boot": n_boot}
    against = {"base": predict.compare(scored, base="base", **options)}
    link = judge(against["base"]["variants"], "link", *JUDGED["link"])
    # The lead is judged on top of the link when the link is in.
    on, variant = "base", "two_stage"
    if link["decision"] == "入れる":
        on, variant = "link", "link+two_stage"
        against[on] = predict.compare(scored, base=on, **options)
    staged = judge(against[on]["variants"], variant, *JUDGED["two_stage"])
    group = np.array([s.race.group for s in scored])
    parts = {"men": np.ones(len(races), bool), "A": group == "A", "S": group == "S"} | {
        k: segments[k] for k in ("longest_2", "longest_3", "longest_4_up", "finals")
    }
    split = {k: [races[i] for i in np.flatnonzero(m)] for k, m in parts.items() if m.any()}
    without = {}
    if newcomers is not None:
        for name in [k for k in ("men", "A", "S") if k in split]:
            of = [(r, r.scored.race) for r in split[name]]
            kept = [r for r, race in of if not newcomers.among(race.riders, race.day)]
            if kept:
                without[name] = {"races": len(kept), **pair_measures(kept, n_boot)}
    return {
        "races": against["base"]["races"],
        "decisions": {"link": link, "two_stage": {"against": on, **staged}},
        "against_base": against["base"]["variants"],
        **({"against_link": against["link"]["variants"]} if "link" in against else {}),
        "linked": {k: linked_measures(v, "base", n_boot) for k, v in split.items()},
        "pairs": {k: pair_measures(v, n_boot) for k, v in split.items()},
        "pairs_without_new_riders": without,
        "lead": {k: lead_measures(split[k]) for k in ("men", "A", "S") if k in split},
        "calibration": against["base"]["calibration"],
    }


def linkage_summary(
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
    ratings, _ = strength.weekly_ratings(data_dir, first, end, jobs=jobs, average=False)
    [races] = strength.load_races(data_dir, first, end, [ratings], jobs=jobs)
    linked = walk_forward(races, test[0], end, days=days, step=step, min_races=min_races, jobs=jobs)
    if not linked:
        raise ValueError("no race could be predicted from the days before")
    new = Newcomers.from_tables(data_dir)
    return summarise(linked, new_from=new_from, n_boot=n_boot, newcomers=new)
