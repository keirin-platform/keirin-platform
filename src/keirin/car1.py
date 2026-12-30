"""Is car 1 (the innermost start) worth anything by itself? (keirin-research CAND-031)

The design (questions, adjustments, practical sizes) was fixed before measuring; see
docs/car1.md. Every output is an aggregate: no rider ids or names leave this module.

The programme gives car 1 to home riders and to top scorers with larger gaps, so raw win
rates mix the programme with the car number. Two models take the card out: a logistic
regression of the top scorer's win (primary) and a conditional logit of the winner over
all riders (secondary). An effect is the average change in the win rate when the car-1
term is switched on. Intervals resample races; each resample is one Newton step from the
full fit, which matches a refit to well within the width of the interval.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, fields
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np

from keirin import predict
from keirin.lines import REGIONS, VENUE_PREFECTURE
from keirin.research import decide
from keirin.storage import table_path

TOP_PRACTICAL = 0.03  # win rate of the top scorer; fixed before measuring
FIELD_PRACTICAL = 0.015  # win rate of the rider in car 1; fixed before measuring
SEEN = (date(2025, 8, 24), date(2026, 10, 30))  # the days of the first try (2026-11-01)
WIDTH = 9  # riders per race in the arrays
WITHIN_MIN = 5  # starts from car 1 and from other cars, for the same-rider comparison
LEVELS = ("raw", "score", "card", "lines")
RIDGE = 1e-6  # keeps columns that are constant in a subset finite
CHUNK = 500  # resamples evaluated at once


@dataclass(frozen=True)
class Races:
    """One row per race; the riders are padded to WIDTH columns (`active` marks the real
    ones, scratched riders left out)."""

    day: np.ndarray  # ordinal
    group: np.ndarray  # A / A3 (チャレンジ) / S / L
    kind: np.ndarray  # heat / semi / final / pick / other
    cars: np.ndarray  # cars on the card, with the scratched ones
    has_lines: np.ndarray  # the real formation is known
    active: np.ndarray
    car: np.ndarray
    score: np.ndarray
    home: np.ndarray  # registered in the prefecture of the venue
    style: np.ndarray
    back: np.ndarray  # B count on the card
    start: np.ndarray  # S count on the card
    same_region: np.ndarray  # riders of the same region, with the rider
    changed: np.ndarray  # class differs from the last term
    rider: np.ndarray
    place: np.ndarray  # 0: no place
    line_pos: np.ndarray
    line_size: np.ndarray

    def __len__(self) -> int:
        return len(self.day)

    def take(self, keep: np.ndarray) -> Races:
        return Races(**{f.name: getattr(self, f.name)[keep] for f in fields(self)})


# --- loading ----------------------------------------------------------------------------


def kind_of(race_class: str) -> str:
    for word, kind in (
        ("準決", "semi"), ("決勝", "final"), ("予", "heat"), ("特選", "pick"), ("選抜", "pick"),
    ):  # fmt: skip
        if word in race_class:
            return kind
    return "other"


def _day_races(data_dir: Path, path: Path) -> list[tuple]:
    day = date.fromisoformat(path.stem)
    slots = {
        r["venue_code"]: r["time_slot"]
        for r in predict.read_rows(table_path(data_dir, "meetings", day))
    }
    cards = {
        (r["venue_code"], int(r["race_no"])): r
        for r in predict.read_rows(table_path(data_dir, "races", day))
    }
    formations: dict[tuple[str, int], dict[int, dict[str, Any]]] = defaultdict(dict)
    lines = table_path(data_dir, "lines", day)
    for r in predict.read_rows(lines) if lines.exists() else ():
        formations[(r["venue_code"], int(r["race_no"]))][int(r["car_no"])] = {
            "line_no": int(r["line_no"]),
            "line_pos": int(r["line_pos"]),
        }
    entries: dict[tuple[str, int], list[dict[str, str]]] = defaultdict(list)
    for r in predict.read_rows(path):
        entries[(r["venue_code"], int(r["race_no"]))].append(r)
    out = []
    for key in sorted(entries):
        rows, card = entries[key], cards.get(key)
        group = predict.group_of(card["race_class"]) if card else None
        if (
            group is None
            or slots.get(key[0]) == "midnight"
            or int(card["entries"]) not in (7, 9)
            or any(r["score"] == "" for r in rows)
            or sum(r["finish_pos"] != "" for r in rows) < 3
        ):
            continue
        if group == "A" and "チ" in card["race_class"]:
            group = "A3"
        scratched = {int(r["car_no"]) for r in rows if predict.is_scratched(r)}
        riders = [r for r in rows if int(r["car_no"]) not in scratched]
        regions = [REGIONS.get(r["prefecture"]) for r in riders]
        lined = predict.close_gaps(formations[key], scratched) if key in formations else {}
        out.append(
            (
                day.toordinal(),
                group,
                kind_of(card["race_class"]),
                int(card["entries"]),
                bool(lined),
                [
                    (
                        True,
                        int(r["car_no"]),
                        float(r["score"]),
                        r["prefecture"] == VENUE_PREFECTURE.get(key[0]),
                        r["style"],
                        float(r["back"] or 0),
                        float(r["start"] or 0),
                        regions.count(region),
                        r["class"] != r["prev_class"],
                        r["racer_id"],
                        int(r["finish_pos"] or 0),
                        lined.get(int(r["car_no"]), {}).get("line_pos", 1),
                        lined.get(int(r["car_no"]), {}).get("line_size", 1),
                    )
                    for r, region in zip(riders, regions, strict=True)
                ],
            )
        )
    return out


def _load_paths(data_dir: Path, paths: list[Path]) -> list[tuple]:
    return [race for path in paths for race in _day_races(data_dir, path)]


def load_races(data_dir: Path, start: date, end: date) -> Races:
    """Races of start <= day < end outside midnight, 7 or 9 cars (docs/car1.md, 5)."""
    months: dict[str, list[Path]] = defaultdict(list)
    for path in sorted((data_dir / "tables" / "entries").glob("*/*.csv")):
        if start <= date.fromisoformat(path.stem) < end:
            months[path.stem[:7]].append(path)
    if len(months) > 3:
        with ProcessPoolExecutor(5) as pool:
            parts = list(pool.map(_load_paths, [data_dir] * len(months), months.values()))
    else:
        parts = [_load_paths(data_dir, paths) for paths in months.values()]
    races = [race for part in parts for race in part]
    ids: dict[str, int] = {}
    blank = (False, 0, 0.0, False, "", 0.0, 0.0, 0, False, "", 0, 1, 1)
    padded = [race[5] + [blank] * (WIDTH - len(race[5])) for race in races]
    kinds = (bool, int, float, bool, str, float, float, int, bool, None, int, int, int)
    columns = []
    for k, kind in enumerate(kinds):
        values = [[rider[k] for rider in race] for race in padded]
        if kind is None:  # rider ids become numbers
            values = [[ids.setdefault(v, len(ids)) for v in row] for row in values]
            kind = int
        columns.append(np.array(values, dtype=kind).reshape(len(races), WIDTH))
    return Races(*(np.array([race[k] for race in races]) for k in range(5)), *columns)


def top_scorers(r: Races) -> tuple[Races, np.ndarray]:
    """The races with one clear top scorer, and the column of that rider."""
    score = np.where(r.active, r.score, -np.inf)
    clear = (score == score.max(axis=1, keepdims=True)).sum(axis=1) == 1
    return r.take(clear), score[clear].argmax(axis=1)


# --- the two models ---------------------------------------------------------------------


@dataclass(frozen=True)
class TopModel:
    """Logistic regression, one row per race. The last column is car 1."""

    x: np.ndarray  # (races, columns)
    y: np.ndarray

    @property
    def races(self) -> int:
        return len(self.y)

    def take(self, keep: np.ndarray) -> TopModel:
        return TopModel(self.x[keep], self.y[keep])

    def parts(self, beta: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        p = _sigmoid(self.x @ beta)
        return self.x * (self.y - p)[:, None], (self.x * np.sqrt(p * (1 - p))[:, None])[:, None]

    def changes(self, beta: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """The win rate gained in each race with the car-1 term on, and which races count."""
        base = self.x[:, :-1] @ beta[:-1]
        return _sigmoid(base + beta[-1]) - _sigmoid(base), np.ones(self.races)

    def expected(self, beta: np.ndarray) -> np.ndarray:
        return _sigmoid(self.x @ beta)


@dataclass(frozen=True)
class FieldModel:
    """Conditional logit of the winner, (races, riders, columns). The last column is car 1."""

    x: np.ndarray
    y: np.ndarray  # (races, riders): the winner, shared in a dead heat
    active: np.ndarray

    @property
    def races(self) -> int:
        return len(self.y)

    def take(self, keep: np.ndarray) -> FieldModel:
        return FieldModel(self.x[keep], self.y[keep], self.active[keep])

    def expected(self, beta: np.ndarray) -> np.ndarray:
        u = np.where(self.active, self.x @ beta, -np.inf)
        e = np.exp(u - u.max(axis=1, keepdims=True))
        return e / e.sum(axis=1, keepdims=True)

    def parts(self, beta: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        p = self.expected(beta)
        centred = self.x - np.einsum("ri,rik->rk", p, self.x)[:, None]
        return np.einsum("ri,rik->rk", self.y - p, centred), centred * np.sqrt(p)[:, :, None]

    def changes(self, beta: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """As in TopModel; only races with a rider in car 1 count."""
        car1 = (self.x[:, :, -1] == 1) & self.active
        u = np.where(self.active, self.x[:, :, :-1] @ beta[:-1], -np.inf)
        own = np.where(car1, u, 0).sum(axis=1)
        others = np.where(car1, -np.inf, u)
        top = others.max(axis=1)
        rest = top + np.log(np.exp(others - top[:, None]).sum(axis=1))
        counted = car1.any(axis=1).astype(float)
        return (_sigmoid(own + beta[-1] - rest) - _sigmoid(own - rest)) * counted, counted


Model = TopModel | FieldModel


def _sigmoid(eta: np.ndarray) -> np.ndarray:
    return 1 / (1 + np.exp(-np.clip(eta, -30, 30)))


def solve(model: Model) -> np.ndarray:
    beta = np.zeros(model.x.shape[-1])
    for _ in range(30):
        grad, root = model.parts(beta)
        flat = root.reshape(-1, len(beta))
        step = np.linalg.solve(
            flat.T @ flat + RIDGE * np.eye(len(beta)), grad.sum(axis=0) - RIDGE * beta
        )
        beta = beta + step
        if np.abs(step).max() < 1e-8:
            break
    return beta


def effect_of(model: Model, beta: np.ndarray) -> float:
    change, counted = model.changes(beta)
    return float(change.sum() / counted.sum())


def resampled_effects(model: Model, beta: np.ndarray, weights: np.ndarray) -> np.ndarray:
    """The effect with the races weighted, to first order around the full fit: one Newton
    step for the coefficients, and the slope of each race's change along it."""
    grad, root = model.parts(beta)
    k = len(beta)
    hess = np.einsum("rmi,rmj->rij", root, root, optimize=True).reshape(len(grad), k * k)
    hessians = (weights @ hess).reshape(-1, k, k) + RIDGE * np.eye(k)
    steps = np.linalg.solve(hessians, (weights @ grad)[:, :, None])[:, :, 0]
    change, counted = model.changes(beta)
    nudge = np.eye(k) * 1e-4
    slopes = np.column_stack(
        [(model.changes(beta + d)[0] - model.changes(beta - d)[0]) / 2e-4 for d in nudge]
    )
    moved = weights @ change + ((weights @ slopes) * steps).sum(axis=1)
    return moved / (weights @ counted)


def _interval(model: Model, beta: np.ndarray, *, n_boot: int, seed: int) -> list[float]:
    rng = np.random.default_rng(seed)
    n = model.races
    effects = []
    for i in range(0, n_boot, CHUNK):
        weights = np.array(
            [
                np.bincount(rng.integers(0, n, n), minlength=n)
                for _ in range(min(CHUNK, n_boot - i))
            ],
            float,
        )
        effects.append(resampled_effects(model, beta, weights))
    return [round(float(v), 4) for v in np.percentile(np.concatenate(effects), [2.5, 97.5])]


# --- the card as columns ----------------------------------------------------------------


def _sorted_scores(r: Races) -> np.ndarray:
    return -np.sort(-np.where(r.active, r.score, -np.inf), axis=1)


def _line_columns(pos: np.ndarray, size: np.ndarray) -> list[np.ndarray]:
    """Head and second of a line of two or of three and more, third and later; alone: 0."""
    return [
        (pos == 1) & (size == 2), (pos == 1) & (size >= 3),
        (pos == 2) & (size == 2), (pos == 2) & (size >= 3), pos >= 3,
    ]  # fmt: skip


def _rider_columns(r: Races, lines: bool) -> list[np.ndarray]:
    """What the card says about each rider besides the score, (races, riders) each."""
    out = [
        r.home, r.style == "逃", r.style == "追", np.clip(r.back, 0, 20) / 5,
        np.clip(r.start, 0, 20) / 5, np.clip(r.same_region, 1, 4), r.changed,
    ]  # fmt: skip
    return out + (_line_columns(r.line_pos, r.line_size) if lines else [])


def top_model(r: Races, level: str, outcome: int = 1) -> TopModel:
    """The top scorer finishing within the first `outcome` places."""
    if level == "lines":
        r = r.take(r.has_lines)
    r, top = top_scorers(r)
    rows = np.arange(len(r))
    columns = [np.ones(len(r))]
    if level != "raw":
        score, n = _sorted_scores(r), r.active.sum(axis=1)
        others = (np.where(r.active, r.score, 0).sum(axis=1) - score[:, 0]) / (n - 1)
        gap = np.clip(score[:, 0] - score[:, 1], 0, 12)
        mean_gap = np.clip(score[:, 0] - others, 0, 20)
        columns += [gap, np.sqrt(gap), mean_gap, np.sqrt(mean_gap)]
        columns.append(np.clip(score[:, 1] - score[:, 2], 0, 12))
        for group in ("A3", "S"):
            inside = r.group == group
            columns += [inside, inside * gap, inside * mean_gap]
    if level in ("card", "lines"):
        columns += [r.kind == kind for kind in ("heat", "semi", "final", "pick")]
        # Of the top scorer and of the opponents: car 1 is often a home opponent when the top
        # scorer starts from elsewhere.
        for c in _rider_columns(r, level == "lines"):
            columns += [c[rows, top], (c * r.active).sum(axis=1) - c[rows, top]]
    columns.append(r.car[rows, top] == 1)
    place = r.place[rows, top]
    return TopModel(
        np.column_stack(columns).astype(float), ((place > 0) & (place <= outcome)).astype(float)
    )


def field_model(r: Races, level: str) -> FieldModel:
    if level == "lines":
        r = r.take(r.has_lines)
    n = r.active.sum(axis=1, keepdims=True)
    score = np.where(r.active, r.score, 0)
    above = np.clip(score - score.sum(axis=1, keepdims=True) / n, -20, 20)
    behind = np.sqrt(np.clip(score.max(axis=1, keepdims=True) - score, 0, 30))
    columns = [above, behind]
    columns += [(r.group == g)[:, None] * above for g in ("A3", "S")]
    columns += [(r.kind == k)[:, None] * above for k in ("heat", "semi", "final", "pick")]
    columns += _rider_columns(r, level == "lines")
    columns.append(r.car == 1)
    x = np.stack(columns, axis=2).astype(float) * r.active[:, :, None]
    won = (r.place == 1) & r.active
    return FieldModel(x, won / np.maximum(won.sum(axis=1, keepdims=True), 1), r.active)


# --- the comparisons --------------------------------------------------------------------


def _round(x: float) -> float | None:
    return None if np.isnan(x) else round(float(x), 4)


def _effect(model: Model, day: np.ndarray, *, n_boot: int, seed: int) -> dict[str, Any]:
    if model.races == 0:
        return {"races": 0}
    beta = solve(model)
    median = statistics.median_low(day.tolist())
    halves = []
    for half in (day <= median, day > median):
        part = model.take(half)
        halves.append(effect_of(part, solve(part)))
    return {
        "races": model.races,
        "effect": _round(effect_of(model, beta)),
        "ci95": _interval(model, beta, n_boot=n_boot, seed=seed),
        "first_half": _round(halves[0]),
        "second_half": _round(halves[1]),
        "first_half_until": date.fromordinal(median).isoformat(),
    }


def top_effect(
    r: Races, *, level: str, outcome: int = 1, n_boot: int = 2000, seed: int = 0
) -> dict[str, Any]:
    """The top scorer from car 1 minus from another car, with the card held the same."""
    model = top_model(r, level, outcome)
    car1 = model.x[:, -1] == 1
    if not 0 < car1.sum() < len(car1):
        return {"races": model.races, "car1_races": int(car1.sum())}
    kept = top_scorers(r.take(r.has_lines) if level == "lines" else r)[0]
    without = TopModel(model.x[:, :-1], model.y)
    expected = without.expected(solve(without))
    return {
        **_effect(model, kept.day, n_boot=n_boot, seed=seed),
        "car1_races": int(car1.sum()),
        "car1_rate": _round(model.y[car1].mean()),
        "other_rate": _round(model.y[~car1].mean()),
        "expected_gap": _round(expected[car1].mean() - expected[~car1].mean()),
    }


def field_effect(r: Races, *, level: str, n_boot: int = 2000, seed: int = 0) -> dict[str, Any]:
    """The rider in car 1, whatever the score rank, against the same rider in another car."""
    kept = r.take(r.has_lines) if level == "lines" else r
    return _effect(field_model(r, level), kept.day, n_boot=n_boot, seed=seed)


def within_rider(r: Races, *, n_boot: int = 2000, seed: int = 0) -> dict[str, Any]:
    """The same rider from car 1 and from the other cars: wins above the card, riders
    resampled. Takes out whatever is constant about a rider and not on the card."""
    model = field_model(r, "card")
    beta = solve(model)
    beta[-1] = 0  # the card alone
    above = ((r.place == 1) - model.expected(beta))[r.active]
    rider, car1 = r.rider[r.active], (r.car == 1)[r.active]
    size = int(rider.max()) + 1
    n1 = np.bincount(rider[car1], minlength=size)
    n0 = np.bincount(rider[~car1], minlength=size)
    keep = (n1 >= WITHIN_MIN) & (n0 >= WITHIN_MIN)
    if not keep.any():
        return {"riders": 0}
    one = np.bincount(rider[car1], above[car1], size)[keep] / n1[keep]
    other = np.bincount(rider[~car1], above[~car1], size)[keep] / n0[keep]
    weight = n1[keep] * n0[keep] / (n1[keep] + n0[keep])
    rng = np.random.default_rng(seed)
    picks = rng.integers(0, keep.sum(), (n_boot, int(keep.sum())))
    boots = (weight * (one - other))[picks].sum(axis=1) / weight[picks].sum(axis=1)
    return {
        "riders": int(keep.sum()),
        "effect": _round((weight * (one - other)).sum() / weight.sum()),
        "ci95": [_round(v) for v in np.percentile(boots, [2.5, 97.5])],
    }


def by_car(r: Races) -> dict[str, Any]:
    """Wins by car number against what the card alone expects (a model without cars)."""
    top = top_model(r, "card")
    top = TopModel(top.x[:, :-1], top.y)
    kept, column = top_scorers(r)
    everyone = field_model(r, "card")
    everyone = FieldModel(everyone.x[:, :, :-1], everyone.y, everyone.active)
    views = {
        "top_scorer": (
            kept.car[np.arange(len(kept)), column], top.y, top.expected(solve(top)),
        ),
        "everyone": (
            r.car[r.active], everyone.y[r.active], everyone.expected(solve(everyone))[r.active],
        ),
    }  # fmt: skip
    return {
        name: {
            str(number): {
                "starts": int(own.sum()),
                "win": _round(won[own].mean()),
                "expected": _round(expected[own].mean()),
                "above": _round((won - expected)[own].mean()),
                "standard_error": _round((won - expected)[own].std() / np.sqrt(own.sum())),
            }
            for number in range(1, 8)
            if (own := car == number).any()
        }
        for name, (car, won, expected) in views.items()
    }


def decide_with_lines(main: dict[str, Any], lines: dict[str, Any], practical: float) -> str:
    """COMMIT-002, and an effect must still exclude 0 on the same side once the real lines
    are held the same (docs/car1.md, 6)."""
    if "ci95" not in main:
        return "保留"
    lo, hi = main["ci95"]
    decision = decide((lo, hi), (main["first_half"], main["second_half"]), practical)
    held = {
        "正の効果": lambda: lines.get("ci95", (0, 0))[0] > 0,
        "負の効果": lambda: lines.get("ci95", (0, 0))[1] < 0,
    }.get(decision)
    return "保留" if held is not None and not held() else decision


def car1_summary(races: Races, *, n_boot: int = 2000, seed: int = 0) -> dict[str, Any]:
    options = {"n_boot": n_boot, "seed": seed}
    men = races.take((races.group != "L") & (races.cars == 7))
    seen = (men.day >= SEEN[0].toordinal()) & (men.day <= SEEN[1].toordinal())
    primary = {level: top_effect(men, level=level, **options) for level in ("card", "lines")}
    secondary = {level: field_effect(men, level=level, **options) for level in ("card", "lines")}
    with_lines = men.take(men.has_lines)
    return {
        "primary": {
            "decision": decide_with_lines(primary["card"], primary["lines"], TOP_PRACTICAL),
            "practical": TOP_PRACTICAL,
            **primary,
        },
        "secondary": {
            "decision": decide_with_lines(secondary["card"], secondary["lines"], FIELD_PRACTICAL),
            "practical": FIELD_PRACTICAL,
            **secondary,
        },
        "reference": {
            "raw": top_effect(men, level="raw", **options),
            "score": top_effect(men, level="score", **options),
            "card_where_lines_exist": top_effect(with_lines, level="card", **options),
            "unseen": top_effect(men.take(~seen), level="card", **options)
            if (~seen).any()
            else None,
            "top3": top_effect(men, level="card", outcome=3, **options),
            "by_group": {
                g: {
                    "top_scorer": top_effect(men.take(men.group == g), level="card", **options),
                    "everyone": field_effect(men.take(men.group == g), level="card", **options),
                }
                for g in ("A", "A3", "S")
                if (men.group == g).any()
            },
            "by_car": by_car(men),
            "within_rider": within_rider(men, **options),
            "nine_cars": top_effect(
                races.take((races.group != "L") & (races.cars == 9)), level="card", **options
            ),
            "girls": top_effect(
                races.take((races.group == "L") & (races.cars == 7)), level="card", **options
            ),
        },
    }
