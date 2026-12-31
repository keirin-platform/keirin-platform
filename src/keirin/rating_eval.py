"""Does the rating tell who finishes ahead better than the race score? See docs/rating.md.

Two riders of a race are compared by a value known before the meeting: the official score,
the score corrected for class changes (`score.py`) and the rating (`rating.py`). The share of
pairs in which the higher value finished ahead is compared on the same pairs. The score on
the cards does not move during a meeting, so the rating only reads the races before the first
day of the meeting. The settings of the rating are chosen on the days before the evaluation.

Every output is an aggregate: no rider ids or names leave this module.
"""

from __future__ import annotations

import itertools
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, fields
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from scipy.optimize import minimize_scalar

from keirin import rating
from keirin.analysis import corrected_card_rows, read_entries
from keirin.predict import is_scratched, read_rows
from keirin.rating import OrderTable, Ratings
from keirin.score import History, tier, window_start
from keirin.storage import table_path
from keirin.timeutil import date_range

WIDTH = 9
PRACTICAL = 0.005  # share of pairs; decided before the evaluation (docs/rating.md)
MAX_BREAK = 4  # days: a later day of a meeting belongs to the first day at most this far back
TUNE_STEP = 7  # days between the fits that choose the settings (the evaluation fits every day)
HALF_LIVES = (90.0, 180.0, 365.0, float("inf"))
PLACES = (None, 3)
PRIORS = ((2.0, 1.0), (5.0, 4.0))  # one and four pseudo wins and exposures
BLENDS = tuple(np.round(np.arange(0, 1.01, 0.1), 1))
SCORES = ("official", "corrected")
MEN, GIRLS = ("S", "A12", "A3"), ("L",)


@dataclass(frozen=True)
class Setting:
    half_life: float
    places: int | None
    prior: tuple[float, float]

    def options(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    def report(self) -> dict[str, Any]:
        return {
            "half_life": None if np.isinf(self.half_life) else self.half_life,
            "places": self.places,
            "prior": list(self.prior),
        }


SETTINGS = [Setting(*s) for s in itertools.product(HALF_LIVES, PLACES, PRIORS)]


@dataclass(frozen=True)
class Cards:
    """The races as arrays: one row per race, WIDTH riders (scratched ones left out)."""

    day: np.ndarray  # ordinal
    start: np.ndarray  # ordinal of the first day of the meeting
    grade: np.ndarray
    tier: np.ndarray  # S / A12 / A3 / L
    moved: np.ndarray  # a rider has races of another tier in the score window
    rider: np.ndarray  # index into the ids of the order table, -1 = none
    active: np.ndarray
    finish: np.ndarray  # 0 = no place
    official: np.ndarray
    corrected: np.ndarray

    def __len__(self) -> int:
        return len(self.day)

    def take(self, keep: np.ndarray) -> Cards:
        return Cards(*(getattr(self, f.name)[keep] for f in fields(self)))


# --- loading ------------------------------------------------------------------------------


def meeting_starts(data_dir: Path, start: date, end: date) -> dict[tuple[str, str], date]:
    """(day, venue) -> first day of that meeting, for the days from `start` to `end`."""
    starts: dict[tuple[str, str], date] = {}
    current: dict[str, tuple[date, date]] = {}  # venue -> (first day, latest day)
    for day in date_range(start - timedelta(days=10), end):
        for m in read_rows(table_path(data_dir, "meetings", day)):
            first, latest = current.get(m["venue_code"], (day, date.min))
            if m["day_label"] == "初日" or (day - latest).days > MAX_BREAK:
                first = day
            current[m["venue_code"]] = (first, day)
            starts[(day.isoformat(), m["venue_code"])] = first
    return starts


def load_cards(data_dir: Path, start: date, end: date, ids: list[str]) -> Cards:
    history = History.from_tables(data_dir, since=window_start(start))
    starts, index = meeting_starts(data_dir, start, end), {r: i for i, r in enumerate(ids)}
    rows = []
    for day in date_range(start, end):
        grades = {
            m["venue_code"]: m["grade"] for m in read_rows(table_path(data_dir, "meetings", day))
        }
        out = {
            (e["venue_code"], int(e["race_no"]), int(e["car_no"]))
            for e in read_entries(data_dir, day)
            if is_scratched(e)
        }
        races: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
        for c in corrected_card_rows(data_dir, day, history):
            if (c["venue_code"], c["race_no"], c["car_no"]) not in out:
                races[(c["venue_code"], c["race_no"])].append(c)
        for (venue, _), cards in sorted(races.items()):
            cards = cards[:WIDTH]
            pad = [None] * (WIDTH - len(cards))
            tiers = [tier(c["class"]) for c in cards]
            rows.append(
                (
                    day.toordinal(),
                    starts.get((day.isoformat(), venue), day).toordinal(),
                    grades.get(venue, ""),
                    max(set(tiers), key=lambda t: (tiers.count(t), str(t))) or "",
                    any(c["adjustment"] for c in cards),
                    [index.get(c["racer_id"], -1) for c in cards] + [-1] * len(pad),
                    [True] * len(cards) + [False] * len(pad),
                    [c["finish_pos"] or 0 for c in cards] + [0] * len(pad),
                    # 0 on the card means no score yet (no race in the window), not a low one
                    [c["score"] or None for c in cards] + pad,
                    [c["corrected"] if c["score"] else None for c in cards] + pad,
                )
            )
    kinds = (int, int, str, str, bool, int, bool, int, float, float)
    columns = zip(*rows, strict=True) if rows else [[] for _ in kinds]
    return Cards(*(np.array(list(c), dtype=k) for c, k in zip(columns, kinds, strict=True)))


# --- ratings on many dates ----------------------------------------------------------------


def against_average(table: OrderTable, fitted: Ratings, setting: Setting) -> np.ndarray:
    """The rating when every opponent is an average rider of the tier of the race.

    Same races, weights, places and prior as `fitted`; only who the opponents were is lost.
    """
    use = table.day < fitted.as_of.toordinal()
    order, first, last, tiers = (a[use] for a in (table.order, table.first, table.last, table.tier))
    n, width, present = len(table.ids), order.shape[1], order >= 0
    levels = np.ones(len(table.tiers))
    for k, name in enumerate(table.tiers):
        strengths = [v for r, v in fitted.theta.items() if fitted.tier[r] == name]
        levels[k] = np.exp(np.mean(strengths)) if strengths else 1.0
    picks = rating.choices(table, use, setting.places)
    age = fitted.as_of.toordinal() - table.day[use]
    weight = np.where(picks, (0.5 ** (age / setting.half_life))[:, None], 0.0)
    behind = present.sum(axis=1)[:, None] - first  # riders to pick from at each position
    # there[rider, tier, size]: weight of the choices of that size the rider was part of
    there = np.zeros((n, len(levels), width + 1))
    for k in range(width):  # the choice of the k-th place, for riders whose place ends at >= k
        in_choice = present & (last >= k) & picks[:, k : k + 1]
        row, col = np.nonzero(in_choice)
        cell = (order[row, col], tiers[row, col], behind[row, k])
        there += np.bincount(
            np.ravel_multi_index(cell, there.shape), weights=weight[row, k], minlength=there.size
        ).reshape(there.shape)
    a, b = setting.prior
    wins = np.bincount(order[picks], weights=weight[picks], minlength=n)
    others = np.arange(width + 1)[None, :] - 1.0
    opponents = levels[:, None] * np.maximum(others, 0.0)
    gamma = np.ones(n)
    for _ in range(60):  # each rider alone: the own share is small, so this settles fast
        gamma = (a - 1 + wins) / (b + (there / (gamma[:, None, None] + opponents)).sum((1, 2)))
    seen = np.isin(np.arange(n), order[present])
    return np.where(seen, np.log(gamma), np.nan)


def _fit_days(
    table: OrderTable, days: list[int], setting: Setting, average: bool
) -> tuple[np.ndarray, np.ndarray]:
    full = np.full((len(days), len(table.ids)), np.nan)
    simple, init = full.copy(), None
    for k, day in enumerate(days):
        fitted = rating.fit(table, date.fromordinal(day), init=init, **setting.options())
        full[k] = [fitted.theta.get(r, np.nan) for r in table.ids]
        if average:
            simple[k] = against_average(table, fitted, setting)
        init = fitted.theta
    return full, simple


def fit_days(
    table: OrderTable, days: list[int], settings: list[Setting], *, jobs: int, average: bool = False
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Per setting: (days x riders) of the rating and of `against_average` (nan if not asked)."""
    parts = max(1, jobs if len(settings) < jobs else 1)
    chunks = [[int(d) for d in c] for c in np.array_split(days, parts) if len(c)]
    tasks = [(s, c) for s in settings for c in chunks]
    if jobs == 1:
        done = [_fit_days(table, c, s, average) for s, c in tasks]
    else:
        with ProcessPoolExecutor(jobs) as pool:
            futures = [pool.submit(_fit_days, table, c, s, average) for s, c in tasks]
            done = [f.result() for f in futures]
    n = len(chunks)
    return [
        tuple(np.concatenate([part[side] for part in done[k : k + n]]) for side in (0, 1))
        for k in range(0, len(done), n)
    ]


def values_on(
    cards: Cards, days: np.ndarray, theta: np.ndarray, as_of: np.ndarray | None = None
) -> np.ndarray:
    """Each rider's value from the latest fit up to `as_of` (default: the meeting's first day)."""
    at = np.searchsorted(days, cards.start if as_of is None else as_of, side="right") - 1
    if (at < 0).any():
        raise ValueError("no fit on or before the first meeting")
    return np.where(cards.rider >= 0, theta[at[:, None], cards.rider], np.nan)


# --- comparison ---------------------------------------------------------------------------


def hits(value: np.ndarray, finish: np.ndarray, ok: np.ndarray) -> np.ndarray:
    """Per race: pairs in which the higher value finished ahead (0.5 for equal values)."""
    i, j = np.triu_indices(value.shape[1], 1)
    pair = ok[:, i] & ok[:, j] & (finish[:, i] != finish[:, j])
    ahead = np.sign(finish[:, j] - finish[:, i])  # 1: i finished ahead of j
    better = np.sign(np.where(pair, value[:, i] - value[:, j], 0.0))
    return np.where(pair, 0.5 + 0.5 * ahead * better, 0.0).sum(1)


def pairs_of(finish: np.ndarray, ok: np.ndarray) -> np.ndarray:
    i, j = np.triu_indices(finish.shape[1], 1)
    return (ok[:, i] & ok[:, j] & (finish[:, i] != finish[:, j])).sum(1).astype(float)


def _resampled(columns: np.ndarray, *, n_boot: int, seed: int) -> np.ndarray:
    """Sums of the columns (one row per race) over races drawn with replacement."""
    rng, n = np.random.default_rng(seed), len(columns)
    return np.array(
        [
            np.bincount(rng.integers(0, n, n), minlength=n).astype(float) @ columns
            for _ in range(n_boot)
        ]
    )


def differences(
    day: np.ndarray, pairs: np.ndarray, gains: dict[str, np.ndarray], *, n_boot: int, seed: int
) -> dict[str, dict[str, Any]]:
    """Per gain in told pairs: its share of the pairs, the 95% interval and the two halves."""
    if not gains:
        return {}
    early = day <= np.median(day)
    boot = _resampled(np.column_stack([*gains.values(), pairs]), n_boot=n_boot, seed=seed)
    out = {}
    for k, (name, gain) in enumerate(gains.items()):
        lo, hi = np.percentile(boot[:, k] / boot[:, -1], [2.5, 97.5])
        halves = [gain[m].sum() / pairs[m].sum() if m.any() else np.nan for m in (early, ~early)]
        out[name] = {
            "difference": round(float(gain.sum() / pairs.sum()), 5),
            "ci95": [round(float(lo), 5), round(float(hi), 5)],
            "halves": [round(float(h), 5) for h in halves],
        }
    return out


def verdict(main: dict[str, Any], parts: list[dict[str, Any]]) -> str:
    """足す / 足さない / 保留 against one score (the rule in docs/rating.md)."""
    lo, hi = main["ci95"]
    if hi < 0 or (-PRACTICAL < lo and hi < PRACTICAL):
        return "足さない"
    clear = main["difference"] >= PRACTICAL and lo > 0 and min(main["halves"]) > 0
    return "足す" if clear and all(p["ci95"][1] >= 0 for p in parts) else "保留"


def decide_column(verdicts: list[str]) -> str:
    """The column is added only when the rating beats every score."""
    if "足さない" in verdicts:
        return "足さない"
    return "足す" if set(verdicts) == {"足す"} else "保留"


def _win_loss(beta: float, value: np.ndarray, active: np.ndarray, won: np.ndarray) -> np.ndarray:
    """-log P(winner) per race when P ~ exp(beta * value)."""
    x = np.where(active, beta * value, -np.inf)
    top = x.max(1)
    return np.log(np.exp(x - top[:, None]).sum(1)) + top - x[won]


def _winner(cards: Cards, known: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(races with one winner and a value for every rider, the winners as a mask)."""
    won = cards.active & (cards.finish == 1)
    complete = ~(cards.active & ~known).any(1)
    return (won.sum(1) == 1) & complete & (cards.active.sum(1) > 1), won


def _blend(weight: float, a: np.ndarray, b: np.ndarray, spread: tuple[float, float]) -> np.ndarray:
    return (1 - weight) * a / spread[0] + weight * b / spread[1]


def _spread(value: np.ndarray, ok: np.ndarray) -> float:
    """Standard deviation inside the races."""
    v = np.where(ok, value, np.nan)
    v = v[ok.sum(1) > 1]
    return float(np.sqrt(np.nanmean((v - np.nanmean(v, axis=1, keepdims=True)) ** 2)))


def _pool(cards: Cards, tiers: tuple[str, ...]) -> np.ndarray:
    return np.isin(cards.tier, tiers)


def _known(cards: Cards, values: dict[str, np.ndarray]) -> np.ndarray:
    return cards.active & np.all([np.isfinite(v) for v in values.values()], axis=0)


def choose_setting(
    cards: Cards, table: OrderTable, settings: list[Setting], *, jobs: int
) -> tuple[Setting, list[dict[str, Any]]]:
    """The setting that tells the most men's pairs right, with the table of all of them."""
    days = np.arange(cards.start.min(), cards.start.max() + 1, TUNE_STEP)
    men = cards.take(_pool(cards, MEN))
    rows = []
    for setting, (theta, _) in zip(
        settings, fit_days(table, list(days), settings, jobs=jobs), strict=True
    ):
        value = values_on(men, days, theta)
        ok = _known(men, {"r": value, "o": men.official, "c": men.corrected}) & (men.finish > 0)
        pairs = pairs_of(men.finish, ok)
        rate = hits(value, men.finish, ok).sum() / pairs.sum()
        rows.append((float(rate), setting))
    best = max(rows, key=lambda r: r[0])[1]
    return best, [{**s.report(), "rate": round(r, 5)} for r, s in rows]


def compare(
    cards: Cards, values: dict[str, np.ndarray], *, n_boot: int, seed: int = 0
) -> dict[str, Any]:
    """The values against each other on the same pairs, and what the first choice is worth."""
    known = _known(cards, values)
    ok = known & (cards.finish > 0)
    pairs = pairs_of(cards.finish, ok)
    use = pairs > 0
    told = {name: hits(v, cards.finish, ok)[use] for name, v in values.items()}
    day, pairs = cards.day[use], pairs[use]
    top = {}
    for name, v in values.items():
        best = np.argmax(np.where(ok, v, -np.inf), axis=1)[use]
        place = cards.finish[use][np.arange(use.sum()), best]
        top[name] = {
            "win": round(float((place == 1).mean()), 4),
            "top3": round(float((place <= 3).mean()), 4),
        }
    against = {
        "rating_vs_corrected": ("rating", "corrected"),
        "rating_vs_official": ("rating", "official"),
        "rating_vs_average_opponents": ("rating", "average_opponents"),
        "average_opponents_vs_corrected": ("average_opponents", "corrected"),
        "blend_vs_corrected": ("blend", "corrected"),
        "blend_vs_rating": ("blend", "rating"),
        "live_vs_corrected": ("live", "corrected"),
        "corrected_vs_official": ("corrected", "official"),
    }
    gains = {k: told[a] - told[b] for k, (a, b) in against.items() if a in told and b in told}
    return {
        "races": int(use.sum()),
        "pairs": int(pairs.sum()),
        "rate": {n: round(float(h.sum() / pairs.sum()), 5) for n, h in told.items()},
        "best_rider": top,
        **differences(day, pairs, gains, n_boot=n_boot, seed=seed),
    }


def _groups(cards: Cards) -> dict[str, np.ndarray]:
    month = np.array([date.fromordinal(int(d)).month for d in cards.day], dtype=int)
    after_change = (month - 1) % 6 < 3
    grade = cards.grade
    return {
        "S級": cards.tier == "S",
        "A級": np.isin(cards.tier, ("A12", "A3")),
        "A級1・2班": cards.tier == "A12",
        "A級3班": cards.tier == "A3",
        "期替わりから3か月以内": after_change,
        "それ以外の月": ~after_change,
        "昇降級した選手がいる": cards.moved,
        "昇降級した選手がいない": ~cards.moved,
        "GP・G1・G2・G3": np.isin(grade, ("GP", "G1", "G2", "G3")),
        "F1": grade == "F1",
        "F2": grade == "F2",
        "開催の初日": cards.day == cards.start,
        "開催の2日目以降": cards.day > cards.start,
    }


def _losses(
    tune: Cards,
    tune_values: dict[str, np.ndarray],
    test: Cards,
    test_values: dict[str, np.ndarray],
    names: tuple[str, ...],
    *,
    n_boot: int,
) -> dict[str, Any]:
    """Log loss of the winner with one value at a time; its scale per tier is from `tune`."""
    per_race: dict[str, list[np.ndarray]] = defaultdict(list)
    for t in sorted(set(test.tier.tolist()) & set(tune.tier.tolist())):
        a, b = tune.take(tune.tier == t), test.take(test.tier == t)
        va = {n: v[tune.tier == t] for n, v in tune_values.items()}
        vb = {n: v[test.tier == t] for n, v in test_values.items()}
        (use_a, won_a), (use_b, won_b) = _winner(a, _known(a, va)), _winner(b, _known(b, vb))
        if not use_a.any() or not use_b.any():
            continue
        for n in names:
            # around the race mean, so that the scale is searched on tame numbers
            unit = _spread(va[n], a.active & use_a[:, None])
            fit_x, test_x = va[n][use_a] / unit, vb[n][use_b] / unit
            args = (fit_x, a.active[use_a], won_a[use_a])
            beta = minimize_scalar(
                lambda k, args=args: _win_loss(k, *args).mean(), bounds=(0, 5), method="bounded"
            ).x
            per_race[n].append(_win_loss(beta, test_x, b.active[use_b], won_b[use_b]))
    loss = {n: np.concatenate(v) for n, v in per_race.items()}
    if not loss:
        return {}
    out: dict[str, Any] = {
        "races": len(loss[names[0]]),
        "win_loss": {n: round(float(v.mean()), 5) for n, v in loss.items()},
    }
    for n in names:
        if n != "corrected":
            gain = loss[n] - loss["corrected"]
            boot = _resampled(gain[:, None], n_boot=n_boot, seed=0)[:, 0] / len(gain)
            out[f"{n}_minus_corrected"] = {
                "difference": round(float(gain.mean()), 5),
                "ci95": [round(float(q), 5) for q in np.percentile(boot, [2.5, 97.5])],
            }
    return out


def rating_eval_summary(
    data_dir: Path,
    *,
    tune: tuple[date, date],
    test: tuple[date, date],
    settings: list[Setting] = SETTINGS,
    jobs: int = 1,
    n_boot: int = 2000,
) -> dict[str, Any]:
    table = rating.order_table(rating.load_orders(data_dir))
    cards = load_cards(data_dir, tune[0], test[1], table.ids)
    in_tune = cards.day <= tune[1].toordinal()
    in_test = cards.day >= test[0].toordinal()
    setting, tried = choose_setting(cards.take(in_tune), table, settings, jobs=jobs)

    # The meetings start on nearly every day; `live` also needs the days inside them.
    days = np.unique(np.concatenate([cards.start, cards.day]))
    [(theta, simple)] = fit_days(table, list(days), [setting], jobs=jobs, average=True)
    values = {
        "official": cards.official,
        "corrected": cards.corrected,
        "rating": values_on(cards, days, theta),
        "average_opponents": values_on(cards, days, simple),
        "live": values_on(cards, days, theta, cards.day),
    }
    out: dict[str, Any] = {
        "setting": setting.report(),
        "settings_tried": tried,
        "practical": PRACTICAL,
    }
    for pool, tiers in (("男子", MEN), ("ガールズ", GIRLS)):
        a, b = _pool(cards, tiers) & in_tune, _pool(cards, tiers) & in_test
        if not a.any() or not b.any():
            continue
        early, late = cards.take(a), cards.take(b)
        va, vb = {n: v[a] for n, v in values.items()}, {n: v[b] for n, v in values.items()}
        ok = _known(early, va) & (early.finish > 0)
        spread = (_spread(va["corrected"], ok), _spread(va["rating"], ok))
        rates = [
            hits(_blend(w, va["corrected"], va["rating"], spread), early.finish, ok).sum()
            for w in BLENDS
        ]
        weight = float(BLENDS[int(np.argmax(rates))])
        for v in (va, vb):
            v["blend"] = _blend(weight, v["corrected"], v["rating"], spread)
        total = compare(late, vb, n_boot=n_boot)
        parts = {}
        for name, m in _groups(late).items():
            if pool == "男子" and m.any() or pool == "ガールズ" and "開催" in name and m.any():
                parts[name] = compare(late.take(m), {n: v[m] for n, v in vb.items()}, n_boot=n_boot)
        classes = [parts[c] for c in ("S級", "A級") if c in parts]
        verdicts = {
            s: verdict(total[f"rating_vs_{s}"], [c[f"rating_vs_{s}"] for c in classes])
            for s in SCORES
        }
        missing = late.active & (late.finish > 0) & ~_known(late, vb)
        out[pool] = {
            "decision": decide_column(list(verdicts.values())),
            "verdicts": verdicts,
            "all": total,
            "blend_weight_of_rating": weight,
            "finishers_left_out": int(missing.sum()),
            "winner": _losses(
                early,
                va,
                late,
                vb,
                ("corrected", "official", "rating", "average_opponents", "blend"),
                n_boot=n_boot,
            ),
            "groups": parts,
        }
    return out
