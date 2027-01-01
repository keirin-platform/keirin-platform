"""Win / top-2 / top-3 probabilities of the riders of a race. See docs/prediction.md.

A race's finishing order is modelled with a Plackett–Luce (rank-ordered logit)
model: the winner is drawn among all riders with probability proportional to
exp(utility), the second among the others, then the third. The utility is linear
in the race card (score, rates, style, B/H/S counts, ...) and in the rider's
position in the line formation. Line positions weigh differently for the win
(gamma1) and for the 2nd/3rd places (gamma23): a third rider of a line seldom
wins but often comes third. The 2nd and 3rd draws scale the utility by the
temperatures t2 and t3, since lower places are more random.

S級, A級 and L級 (girls) are fitted separately. Training uses a race's captured
formation (tables/lines) when there is one, and otherwise guesses it from the
riders' regions (`lines.guess_formation`). Girls' keirin has no lines: every
rider of an L級 race rides alone.

The men's models also read how the score is corrected for a class change (score.py) and
the rating of who beat whom (rating.py), taken on the Monday before the race. Every model
reads how the riders did on the earlier days of the meeting (form.py).

A fit uses DEFAULT_FEATURES. `walk_forward` and `compare` score groups of features against
the model without them on later days: the four groups of line features of 2026-11-17
(CANDIDATES, `keirin predict-compare`), the correction and the rating (STRENGTHS, `keirin
predict-strength`) and the form (FORM, `keirin predict-form`) of 2027-01-01 were adopted
that way.
"""

from __future__ import annotations

import itertools
import logging
import math
import unicodedata
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Protocol

import numpy as np
from scipy.optimize import minimize
from scipy.special import logsumexp

from keirin import form, rating
from keirin.debut import Debuts
from keirin.lines import Formation, guess_formation
from keirin.score import History, window_start
from keirin.storage import is_scratched, read_rows, table_path

log = logging.getLogger(__name__)

CARD_FEATURES = (
    "score",  # race score minus the race average (missing: 3 below the lowest)
    "no_score",
    "win",  # win / top-2 / top-3 rates, 0..1
    "top2",
    "top3",
    "nige_style",  # 脚質 逃
    "ryo_style",  # 脚質 両
    "back",  # log1p of the B / H / S counts
    "home",
    "start",
    "attack",  # log1p(逃げ + 捲り) - log1p(差し + マーク)
    "age",  # (age - 40) / 10
    "prev_s",  # S級 in the previous term
    "adjust",  # corrected score - score (昇降級の補正), minus the race average
    "rating",  # rating of the week (rating.py), minus the race average (missing: the lowest)
    "form",  # how the rider did earlier in the meeting (form.py), minus the race average
    "fell",  # had a race without a place earlier in the meeting
)
LINE_FEATURES = (
    "second",  # 番手
    "third_plus",  # 3番手 or further back
    "solo",  # 単騎
    "second_x_head",  # 番手 x the line leader's (centered) score
    "third_x_head",
    "head_size",  # leader x (line size - 2)
    "head_chaser",  # leader whose style is 追
    # the groups compared in docs/prediction.md (2026-11-17, all adopted)
    "second_size",  # 番手 x (line size - 2)
    "third_size",  # 3番手 x (line size - 3)
    "fourth_plus",  # 4番手 or further back (on top of third_plus)
    "contested",  # shares the place with another rider (競り)
    "head_contested",  # leader of a line with a contested place behind
    "second_x_head_back",  # 番手 x log1p(the leader's B count)
    "front_line",  # chance that a rider of the line takes the S (前受け; see front_chances)
    "front_two",  # ... in a race with exactly two lines of two or more riders (0 otherwise)
    "front_two_lead",  # ... and its leader has more B than the other line's leader
    "second_x_head_adjust",  # 番手 / 3番手 or further back x the line leader's adjust and rating
    "third_x_head_adjust",
    "second_x_head_rating",
    "third_x_head_rating",
    "second_x_head_form",  # ... x the line leader's form
    "third_x_head_form",
)
FEATURES = CARD_FEATURES + LINE_FEATURES
KC, KL = len(CARD_FEATURES), len(LINE_FEATURES)
K = KC + KL
N_PARAMS = K + KL + 2  # beta, gamma1, gamma23, log t2, log t3
MIN_RACES = 100
L2 = 1e-3
TRAINING_DAYS = 120  # the viewer fits on the latest collected days only (fit time)

CANDIDATES = {  # groups of line features `variants` adds to the base model
    "size": ("second_size", "third_size", "fourth_plus"),
    "contest": ("contested", "head_contested"),
    "lead": ("second_x_head_back",),
    "start": ("front_line", "front_two", "front_two_lead"),
}
STRENGTHS = {  # groups of men's features, adopted on 2027-01-01 (`keirin predict-strength`)
    "adjust": ("adjust", "second_x_head_adjust", "third_x_head_adjust"),
    "rating": ("rating", "second_x_head_rating", "third_x_head_rating"),
}
FORM = {  # adopted on 2027-01-01 for the men and the girls (`keirin predict-form`)
    "form": ("form", "fell", "second_x_head_form", "third_x_head_form"),
}
FRONT_NEAR = 2  # S counts within this of the largest count as "about the same"
# Chance to take the S ~ exp(START_CARS[car] + START_COUNT * log1p(S count on the card)), fitted
# by `keirin front-model` on the S taken in the men's meetings up to 2025-12-21 (front.py)
START_CARS = {
    7: (0.0, -1.29, -1.66, -2.01, -2.17, -2.40, -2.23),
    9: (0.0, -1.27, -1.30, -1.98, -1.89, -2.09, -1.95, -2.32, -1.81),
}
START_COUNT = 1.33
DEFAULT_FEATURES = FEATURES  # what `fit` uses for the men
CARD_AND_LINES = tuple(  # the model before the groups of STRENGTHS and FORM
    f for f in FEATURES if not any(f in g for g in (*STRENGTHS.values(), *FORM.values()))
)
GIRLS_FEATURES = CARD_AND_LINES + FORM["form"]  # what `fit` uses for the girls
BASE_FEATURES = tuple(  # the model before the groups of CANDIDATES as well
    f for f in CARD_AND_LINES if not any(f in group for group in CANDIDATES.values())
)


def group_of(race_class: str | None) -> str | None:
    """S / A / L from the race class (Ｓ級特選, Ａ級一般, Ｌ級ガ予, ...)."""
    first = unicodedata.normalize("NFKC", race_class or "")[:1]
    return first if first in ("S", "A", "L") else None


def is_challenge(race_class: str | None) -> bool:
    """A race of A級3班 (Ａ級チ予選, Ａ級チ決勝, ...)."""
    return group_of(race_class) == "A" and "チ" in unicodedata.normalize("NFKC", race_class or "")


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# --- features --------------------------------------------------------------------------


def front_rider(cars: list[int], starts: list[float], near: float = FRONT_NEAR) -> int | None:
    """Index of the rider expected to take the S (the place behind the pacer, 前受け):
    the innermost car among the riders within `near` of the largest S count on the card.
    Who took the S in a race is not in the data, so this is a guess before the race.
    The checks of the front line (research.py, LAW-010) use it; the prediction uses
    `front_chances`, which meets the S taken much better (docs/prediction.md)."""
    if not cars:
        return None
    top = max(starts)
    return min(
        (car, i) for i, (car, s) in enumerate(zip(cars, starts, strict=True)) if s >= top - near
    )[1]


def front_chances(cars: list[int], starts: list[float]) -> np.ndarray:
    """Chance of each rider to take the S, from the car numbers and the S counts on the card
    (sums to 1 over the race). The car weighs differently in races with cars 8 and 9."""
    if not cars:
        return np.zeros(0)
    weights = START_CARS[9 if max(cars) > 7 else 7]
    u = np.array([weights[c - 1] for c in cars]) + START_COUNT * np.log1p(starts)
    return np.exp(u - logsumexp(u))


def feature_matrix(riders: list[dict[str, Any]], by_car: dict[int, dict[str, Any]]) -> np.ndarray:
    """One row per rider (card features, then line features).

    `riders` are race card rows (numbers or CSV strings); `by_car` maps a car number to
    its line_no / line_pos / line_size (and contested). Riders missing from it count as 単騎.
    The rows may carry `adjustment` (score.py), `rating` (rating.py), `rise` (debut.py, on top
    of the rating), `form` and `fell` (form.py); 0 everywhere without.
    """
    col = {name: i for i, name in enumerate(FEATURES)}
    x = np.zeros((len(riders), K))
    scores = [s if s and s > 0 else None for s in (_num(r.get("score")) for r in riders)]
    known = [s for s in scores if s is not None]
    floor = min(known) - 3 if known else 0.0
    filled = np.array([floor if s is None else s for s in scores])
    centered = filled - filled.mean() if len(filled) else filled
    # A rider without a score has no score to correct.
    adjust = np.array(
        [
            _num(r.get("adjustment")) or 0.0 if s else 0.0
            for r, s in zip(riders, scores, strict=True)
        ]
    )
    rated = [_num(r.get("rating")) for r in riders]
    lowest = min((v for v in rated if v is not None), default=0.0)
    strength = np.array([lowest if v is None else v for v in rated])
    strength = strength + np.array([_num(r.get("rise")) or 0.0 for r in riders])
    if riders:
        x[:, col["adjust"]] = adjust - adjust.mean()
        x[:, col["rating"]] = strength - strength.mean()
        so_far = np.array([_num(r.get("form")) or 0.0 for r in riders])
        x[:, col["form"]] = so_far - so_far.mean()
        x[:, col["fell"]] = [_num(r.get("fell")) or 0.0 for r in riders]

    for i, r in enumerate(riders):

        def num(key: str, row: dict[str, Any] = r) -> float:
            return _num(row.get(key)) or 0.0

        age = _num(r.get("age"))
        x[i, col["score"]] = centered[i]
        x[i, col["no_score"]] = scores[i] is None
        x[i, col["win"]] = num("win_rate") / 100
        x[i, col["top2"]] = num("top2_rate") / 100
        x[i, col["top3"]] = num("top3_rate") / 100
        x[i, col["nige_style"]] = r.get("style") == "逃"
        x[i, col["ryo_style"]] = r.get("style") == "両"
        x[i, col["back"]] = math.log1p(num("back"))
        x[i, col["home"]] = math.log1p(num("home"))
        x[i, col["start"]] = math.log1p(num("start"))
        x[i, col["attack"]] = math.log1p(num("nige") + num("makuri")) - math.log1p(
            num("sashi") + num("mark")
        )
        x[i, col["age"]] = (age - 40) / 10 if age else 0.0
        x[i, col["prev_s"]] = str(r.get("prev_class") or "").startswith("S")

    lines = [by_car.get(int(r["car_no"])) for r in riders]
    head_of: dict[int, int] = {}  # line -> its leader (the best score when it is contested)
    head_back: dict[int, float] = {}
    fought: set[int] = set()  # lines with a contested place
    for i, info in enumerate(lines):
        if not info or int(info["line_size"]) < 2:
            continue
        line_no = int(info["line_no"])
        if info.get("contested"):
            fought.add(line_no)
        if int(info["line_pos"]) == 1:
            if line_no not in head_of or centered[i] > centered[head_of[line_no]]:
                head_of[line_no] = i
            head_back[line_no] = max(head_back.get(line_no, 0.0), x[i, col["back"]])
    for i, info in enumerate(lines):
        size = int(info["line_size"]) if info else 1
        if size == 1:
            x[i, col["solo"]] = 1
            continue
        line_no, pos = int(info["line_no"]), int(info["line_pos"])
        head = (
            x[head_of[line_no], [col["score"], col["adjust"], col["rating"], col["form"]]]
            if line_no in head_of
            else np.zeros(4)
        )
        x[i, col["contested"]] = bool(info.get("contested"))
        if pos == 1:
            x[i, col["head_size"]] = size - 2
            x[i, col["head_chaser"]] = riders[i].get("style") == "追"
            x[i, col["head_contested"]] = line_no in fought and not info.get("contested")
        elif pos == 2:
            x[i, col["second"]] = 1
            x[i, col["second_x_head"]] = head[0]
            for name, value in zip(("adjust", "rating", "form"), head[1:], strict=True):
                x[i, col[f"second_x_head_{name}"]] = value
            x[i, col["second_size"]] = size - 2
            x[i, col["second_x_head_back"]] = head_back.get(line_no, 0.0)
        else:
            x[i, col["third_plus"]] = 1
            x[i, col["third_x_head"]] = head[0]
            for name, value in zip(("adjust", "rating", "form"), head[1:], strict=True):
                x[i, col[f"third_x_head_{name}"]] = value
            if pos == 3:
                x[i, col["third_size"]] = size - 3
            else:
                x[i, col["fourth_plus"]] = 1

    # 前受け: the chance of the riders of each line of two or more (none for a rider alone)
    in_line = [int(info["line_no"]) if info else None for info in lines]
    chance: dict[int, float] = defaultdict(float)
    takes = front_chances(
        [int(r["car_no"]) for r in riders], [_num(r.get("start")) or 0.0 for r in riders]
    )
    for line_no, p in zip(in_line, takes, strict=True):
        if line_no in head_back:
            chance[line_no] += float(p)
    two = len(head_back) == 2  # lines of two or more riders
    for i, line_no in enumerate(in_line):
        if line_no not in head_back:
            continue
        others = [b for other, b in head_back.items() if other != line_no]
        x[i, col["front_line"]] = chance[line_no]
        x[i, col["front_two"]] = two * chance[line_no]
        x[i, col["front_two_lead"]] = (two and head_back[line_no] > others[0]) * chance[line_no]
    return x


def _by_car(formation: Formation) -> dict[int, dict[str, Any]]:
    return {
        row["car_no"]: {k: row[k] for k in ("line_no", "line_pos", "line_size", "contested")}
        for row in formation.rows({}, "guess")
    }


def _guess_input(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "car_no": int(row["car_no"]),
        "prefecture": row.get("prefecture") or "",
        "style": row.get("style") or "",
        "score": _num(row.get("score")),
        "back": _num(row.get("back")),
    }


def close_gaps(by_car: dict[int, dict[str, Any]], scratched: set[int]) -> dict[int, dict]:
    """Line positions once the scratched riders are taken out."""
    members: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for car, info in by_car.items():
        if car not in scratched:
            members[int(info["line_no"])].append((int(info["line_pos"]), car))
    out = {}
    for line_no, cars in members.items():
        positions = sorted({pos for pos, _ in cars})
        for pos, car in cars:
            out[car] = {
                "line_no": line_no,
                "line_pos": positions.index(pos) + 1,
                "line_size": len(cars),
                "contested": sum(p == pos for p, _ in cars) > 1,
            }
    return out


def _alone(by_car: dict[int, dict[str, Any]], cars: list[int]) -> dict[int, dict[str, Any]]:
    """`by_car` with every rider it misses riding alone (in a line of their own)."""
    out = dict(by_car)
    line_no = max((int(info["line_no"]) for info in by_car.values()), default=0)
    for car in cars:
        if car not in out:
            line_no += 1
            out[car] = {"line_no": line_no, "line_pos": 1, "line_size": 1, "contested": False}
    return out


# --- the model -------------------------------------------------------------------------


def utilities(theta: np.ndarray, x: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """u1 (1st), u23 (2nd and 3rd) and the temperatures (t2, t3). research.py uses it too."""
    base = x[..., :KC] @ theta[:KC]
    u1 = base + x[..., KC:] @ theta[KC:K]
    u23 = base + x[..., KC:] @ theta[K : K + KL]
    return u1, u23, np.exp(theta[-2:])


def _objective(
    theta: np.ndarray, x: np.ndarray, mask: np.ndarray, order: np.ndarray, l2: float
) -> tuple[float, np.ndarray]:
    """Mean negative log-likelihood of the top-3 orders (+ L2) and its gradient.

    x: (races, width, K), mask: rider present, order: rows of the 1st..3rd (-1: none).
    """
    u1, u23, (t2, t3) = utilities(theta, x)
    available = mask.copy()
    loglik, grad = 0.0, np.zeros_like(theta)
    for stage, (u, t) in enumerate(((u1, 1.0), (u23, t2), (u23, t3))):
        valid = order[:, stage] >= 0
        rows, chosen = np.flatnonzero(valid), order[valid, stage]
        picks = np.arange(len(rows))
        v = t * u[valid]
        z = np.where(available[valid], v, -np.inf)
        lse = logsumexp(z, axis=1)
        resid = -np.exp(z - lse[:, None])
        resid[picks, chosen] += 1.0
        loglik += np.sum(v[picks, chosen] - lse)
        grad[:KC] += t * np.einsum("rw,rwk->k", resid, x[valid][..., :KC])
        line_grad = t * np.einsum("rw,rwk->k", resid, x[valid][..., KC:])
        if stage == 0:
            grad[KC:K] += line_grad
        else:
            grad[K : K + KL] += line_grad
            grad[stage - 3] += t * np.sum(resid * u[valid])  # d(t u)/d(log t) = t u
        available[rows, chosen] = False
    n = len(x)
    weights = theta[:-2]
    grad = -grad / n
    grad[:-2] += 2 * l2 * weights
    return -loglik / n + l2 * float(weights @ weights), grad


def race_probabilities(theta: np.ndarray, x: np.ndarray) -> np.ndarray:
    """(riders, 3): probabilities of winning, of the top 2 and of the top 3."""
    u1, u23, (t2, t3) = utilities(theta, x)
    n = len(x)

    def draw(u: np.ndarray, left: np.ndarray) -> np.ndarray:
        z = np.where(left, u, -np.inf)
        return np.exp(z - logsumexp(z))

    p1 = draw(u1, np.ones(n, bool))
    top2, top3 = p1.copy(), p1.copy()
    for a in range(n):
        left = np.ones(n, bool)
        left[a] = False
        if not left.any():
            continue
        p2 = draw(t2 * u23, left)
        top2 += p1[a] * p2
        top3 += p1[a] * p2
        for b in np.flatnonzero(left):
            rest = left.copy()
            rest[b] = False
            if rest.any():
                top3 += p1[a] * p2[b] * draw(t3 * u23, rest)
    return np.column_stack([p1, np.minimum(top2, 1.0), np.minimum(top3, 1.0)])


def top3_order_probabilities(theta: np.ndarray, x: np.ndarray) -> np.ndarray:
    """(n, n, n): probability that riders a, b and c finish 1st, 2nd and 3rd.

    The model of `race_probabilities` as one array (three or more riders).
    """
    u1, u23, (t2, t3) = utilities(theta, x)
    n = len(x)
    off = ~np.eye(n, dtype=bool)
    p1 = np.exp(u1 - logsumexp(u1))
    e2 = np.exp(t2 * u23 - (t2 * u23).max())
    e3 = np.exp(t3 * u23 - (t3 * u23).max())
    p2 = np.where(off, e2[None, :], 0.0)
    p2 /= p2.sum(axis=1, keepdims=True)  # (a, b): b is second once a has won
    free = off[:, :, None] & off[:, None, :] & off[None, :, :]  # a, b and c all differ
    p3 = np.where(free, e3[None, None, :], 0.0)
    left = p3.sum(axis=2, keepdims=True)
    p3 = np.divide(p3, left, out=np.zeros_like(p3), where=left > 0)
    return p1[:, None, None] * p2[:, :, None] * p3


def expected_places(theta: np.ndarray, x: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(n, 3) win / top 2 / top 3 and (n, n) both in the top 3, under the model."""
    t = top3_order_probabilities(theta, x)
    first, second, third = t.sum(axis=(1, 2)), t.sum(axis=(0, 2)), t.sum(axis=(0, 1))
    m = t.sum(axis=2) + t.sum(axis=1) + t.sum(axis=0)
    return np.column_stack([first, first + second, first + second + third]), m + m.T


@dataclass(frozen=True)
class Lines:
    """Who rides with whom, by row of the race (a rider alone is a line of one)."""

    line: np.ndarray  # (riders,) index of the line
    pos: np.ndarray  # 1: leader, 2: 番手, ... (contested places are shared)
    size: np.ndarray


def lines_of(cars: list[int], by_car: dict[int, dict[str, Any]]) -> Lines:
    """The lines of the riders; those missing from `by_car` ride alone."""
    info = [by_car.get(c) for c in cars]
    keys = [
        ("alone", c) if v is None else ("line", v["line_no"])
        for c, v in zip(cars, info, strict=True)
    ]
    index = {key: i for i, key in enumerate(dict.fromkeys(keys))}
    return Lines(
        np.array([index[k] for k in keys]),
        np.array([1 if v is None else v["line_pos"] for v in info]),
        np.array([1 if v is None else v["line_size"] for v in info]),
    )


@dataclass(frozen=True)
class Race:
    group: str
    x: np.ndarray  # (riders, K)
    order: tuple[int, ...]  # rows of the 1st, 2nd and 3rd
    day: date | None
    grade: str = ""  # of the meeting
    race_class: str = ""
    earlier: int = 0  # days of the meeting before this one
    lines: Lines | None = None
    lead: int | None = None  # row of the rider who took the B (残り半周の先頭)
    guessed: bool = False  # the formation was guessed from the regions
    rise: np.ndarray | None = None  # in the rating of every rider (debut.py)
    riders: tuple[str, ...] = ()  # racer_id by row


@dataclass(frozen=True)
class LineChances:
    """A race seen by the model of linkage.py; the lines are those of `Lines.line`."""

    places: np.ndarray  # (riders, 3): win, top 2, top 3
    lead: np.ndarray  # (lines,): takes the B
    win: np.ndarray  # the winner comes from the line
    first_two: np.ndarray  # ... and the second as well


class LinkedModel(Protocol):
    def race(self, x: np.ndarray, lines: Lines) -> LineChances: ...


@dataclass
class Model:
    params: dict[str, np.ndarray]  # group -> parameter vector
    races: dict[str, int]  # group -> number of training races
    first_day: date | None
    last_day: date | None
    ratings: dict[date, dict[str, float]] = field(default_factory=dict)  # see `rating.weekly`
    linked: dict[str, LinkedModel] = field(default_factory=dict)  # used when the lines are known
    debuts: Debuts | None = None  # raises the ratings of the new men

    def ratings_on(self, day: date | None) -> dict[str, float]:
        """The latest ratings a race of `day` may read (the first ones for an older race)."""
        past = [m for m in self.ratings if day is None or m <= day]
        if past:
            return self.ratings[max(past)]
        return self.ratings[min(self.ratings)] if self.ratings else {}

    def probabilities(
        self, group: str, x: np.ndarray, lines: Lines | None = None
    ) -> np.ndarray | None:
        """`lines` as published (None when they were guessed): the linkage needs the real ones."""
        if group in self.linked and lines is not None and len(x) >= 3:
            return self.linked[group].race(x, lines).places
        theta = self.params.get(group)
        return None if theta is None else race_probabilities(theta, x)


def _pack(races: list[Race], keep: np.ndarray):
    width = max(len(r.x) for r in races)
    x = np.zeros((len(races), width, K))
    mask = np.zeros((len(races), width), bool)
    order = np.full((len(races), 3), -1)
    for i, r in enumerate(races):
        x[i, : len(r.x)] = r.x
        mask[i, : len(r.x)] = True
        order[i, : len(r.order[:3])] = r.order[:3]
    x[..., ~keep] = 0.0
    return x, mask, order


def fit(
    races: list[Race],
    *,
    min_races: int = MIN_RACES,
    l2: float = L2,
    columns: tuple[str, ...] | None = None,
    init: Model | None = None,
) -> Model:
    """Maximum likelihood per group (groups with fewer than `min_races` are left out).

    `columns` restricts the model to those features (the others get a weight of 0),
    e.g. ("score", "no_score") for a score-only baseline. The default is DEFAULT_FEATURES,
    without the groups of STRENGTHS for the girls (they never change class, and the rating
    says nothing their score does not; docs/rating.md).
    `init` starts the search from another model's weights (faster for a larger variant).
    """
    groups: dict[str, list[Race]] = defaultdict(list)
    for race in races:
        groups[race.group].append(race)
    params, counts = {}, {}
    for group, members in sorted(groups.items()):
        if len(members) < min_races:
            continue
        default = GIRLS_FEATURES if group == "L" else DEFAULT_FEATURES
        keep = np.array([f in (default if columns is None else columns) for f in FEATURES])
        x, mask, order = _pack(members, keep)
        start = init.params[group].copy() if init and group in init.params else np.zeros(N_PARAMS)
        # The features have very different sizes: searching in units of each one's spread takes
        # about a quarter of the steps to the same weights.
        size = np.sqrt((x[mask] ** 2).mean(axis=0))
        size[size == 0] = 1.0
        scale = 1 / np.concatenate([size, size[KC:], np.ones(2)])

        def scaled(
            z: np.ndarray, scale=scale, x=x, mask=mask, order=order
        ) -> tuple[float, np.ndarray]:
            value, grad = _objective(z * scale, x, mask, order, l2)
            return value, grad * scale

        result = minimize(scaled, start / scale, jac=True, method="L-BFGS-B")
        if not result.success:
            log.warning("%s: the fit did not converge (%s)", group, result.message)
        theta = result.x * scale
        theta[:KC][~keep[:KC]] = 0.0
        theta[KC:K][~keep[KC:]] = 0.0
        theta[K : K + KL][~keep[KC:]] = 0.0
        params[group], counts[group] = theta, len(members)
    days = [r.day for r in races if r.day is not None]
    return Model(params, counts, min(days, default=None), max(days, default=None))


# --- training data -----------------------------------------------------------------------


def recent_start(data_dir: Path, days: int) -> date | None:
    """First day of the latest `days` days of collected data (None without data)."""
    files = sorted((data_dir / "tables" / "entries").glob("*/*.csv"))
    return date.fromisoformat(files[-1].stem) - timedelta(days=days - 1) if files else None


def _adjustment(history: History, row: dict[str, str], day: date) -> float:
    return history.correct(
        row["racer_id"], _num(row["score"]), row["class"], day, exclude_venue=row["venue_code"]
    ).adjustment


def load_races(
    data_dir: Path,
    start: date | None = None,
    end: date | None = None,
    *,
    history: History | None = None,
    ratings: dict[date, dict[str, float]] | None = None,
    debuts: Debuts | None = None,
) -> list[Race]:
    """Collected races of start <= day < end with a full card and at least three placed.

    `history` fills the correction of the scores and `ratings` (Monday -> racer_id -> rating,
    from the races before that Monday) the ratings and the form in the meeting; the features
    are 0 without them. `debuts` raises the ratings of the men who have just made their debut.
    """
    meetings = form.Meetings()
    out = []
    for path in sorted((data_dir / "tables" / "entries").glob("*/*.csv")):
        day = date.fromisoformat(path.stem)
        if end and day >= end:
            continue
        early = start is not None and day < start  # read for the form in its meetings only
        if early and (ratings is None or (start - day).days > form.LONGEST):
            continue
        held = read_rows(table_path(data_dir, "meetings", day))
        meetings.open(day, held)
        races: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
        for r in read_rows(path):
            races[(r["venue_code"], r["race_no"])].append(r)
        before = {m["venue_code"]: meetings.earlier(m["venue_code"]) for m in held}
        before = {venue: (days, list(run)) for venue, (days, run) in before.items()}
        for (venue, _), rows in races.items():
            meetings.add(venue, form.places_of(rows))
        if early:
            continue
        classes = {
            (r["venue_code"], r["race_no"]): r["race_class"]
            for r in read_rows(table_path(data_dir, "races", day))
        }
        grades = {m["venue_code"]: m["grade"] for m in held}
        rating_of = (ratings or {}).get(rating.monday(day), {})
        forms = {
            venue: form.totals(run, rating_of) if rating_of else {}
            for venue, (_, run) in before.items()
        }
        formations: dict[tuple[str, str], dict[int, dict[str, Any]]] = defaultdict(dict)
        for r in read_rows(table_path(data_dir, "lines", day)):
            formations[(r["venue_code"], r["race_no"])][int(r["car_no"])] = {
                "line_no": int(r["line_no"]),
                "line_pos": int(r["line_pos"]),
                "line_size": int(r["line_size"]),
            }  # close_gaps works out the contests from the shared places
        for key in sorted(races, key=lambda k: (k[0], int(k[1]))):
            group = group_of(classes.get(key))
            riders = [r for r in races[key] if not is_scratched(r)]
            if group is None or len(riders) < 3 or any(r["score"] == "" for r in riders):
                continue
            scratched = {int(r["car_no"]) for r in races[key] if is_scratched(r)}
            placed = sorted(
                (int(r["finish_pos"]), int(r["car_no"]), i)
                for i, r in enumerate(riders)
                if r["finish_pos"]
            )
            if len(placed) < 3:
                continue
            guessed = group != "L" and key not in formations
            if group == "L":
                by_car = {}  # no lines in girls' keirin
            elif not guessed:
                by_car = close_gaps(formations[key], scratched)
            else:
                by_car = _by_car(guess_formation([_guess_input(r) for r in riders]))
            order = tuple(i for _, _, i in placed[:3])
            took_back = [i for i, r in enumerate(riders) if "B" in (r.get("bh") or "")]
            cards, rise = [], np.zeros(len(riders))
            if debuts is not None and group != "L":
                rise = np.array(debuts.rises(riders, day))
            for r, up in zip(riders, rise, strict=True):
                so_far, fell = forms.get(key[0], {}).get(r["racer_id"], (0.0, 0.0))
                cards.append(
                    {
                        **r,
                        "adjustment": _adjustment(history, r, day) if history else None,
                        "rating": rating_of.get(r["racer_id"]),
                        "rise": up,
                        "form": so_far,
                        "fell": fell,
                    }
                )
            out.append(
                Race(
                    group,
                    feature_matrix(cards, by_car),
                    order,
                    day,
                    grades.get(key[0], ""),
                    classes[key],
                    before.get(key[0], (0, []))[0],
                    lines_of([int(r["car_no"]) for r in riders], by_car),
                    took_back[0] if len(took_back) == 1 else None,
                    guessed,
                    rise,
                    tuple(r["racer_id"] for r in riders),
                )
            )
    return out


def load_rated_races(
    data_dir: Path,
    start: date,
    end: date,
    history: History | None = None,
    debuts: Debuts | None = None,
) -> tuple[list[Race], dict[date, dict[str, float]]]:
    """The races of start <= day < end with every feature filled, and the weekly ratings
    they read (up to those of `end`, for the races to come)."""
    if history is None:
        history = History.from_tables(data_dir, since=window_start(start))
    if debuts is None:
        debuts = Debuts.from_tables(data_dir)
    ratings = rating.weekly(data_dir, start, end)
    races = load_races(data_dir, start, end, history=history, ratings=ratings, debuts=debuts)
    return races, ratings


# --- evaluation ----------------------------------------------------------------------------

WIN_EDGES = (0.0, 0.05, 0.1, 0.2, 0.3, 0.45, 1.0)
TOP3_EDGES = (0.0, 0.2, 0.35, 0.5, 0.65, 0.8, 1.0)


@dataclass(frozen=True)
class Bin:
    lo: float
    hi: float
    n: int
    predicted: float  # mean predicted probability
    observed: float  # share that happened


@dataclass(frozen=True)
class Evaluation:
    races: int
    log_loss: float  # mean -log P(winner)
    brier_win: float  # mean over riders of (P(win) - won)^2
    brier_top2: float
    brier_top3: float
    win_bins: list[Bin]
    top3_bins: list[Bin]


def _bins(p: np.ndarray, y: np.ndarray, edges: tuple[float, ...]) -> list[Bin]:
    out = []
    for lo, hi in zip(edges, edges[1:], strict=False):
        inside = (p >= lo) & ((p < hi) if hi < 1 else (p <= hi))
        if inside.any():
            out.append(
                Bin(lo, hi, int(inside.sum()), float(p[inside].mean()), float(y[inside].mean()))
            )
    return out


def evaluate(model: Model, races: list[Race]) -> dict[str, Evaluation]:
    """Scores per group and over all races ("all"); races of groups without a model are skipped."""
    parts: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for race in races:
        p = model.probabilities(race.group, race.x, None if race.guessed else race.lines)
        if p is None:
            continue
        won, top2, top3 = (np.zeros(len(race.x)) for _ in range(3))
        won[race.order[0]] = 1
        top2[list(race.order[:2])] = 1
        top3[list(race.order[:3])] = 1
        for group in (race.group, "all"):
            part = parts[group]
            part["loss"].append(-math.log(max(p[race.order[0], 0], 1e-12)))
            part["p1"].append(p[:, 0])
            part["y1"].append(won)
            part["p2"].append(p[:, 1])
            part["y2"].append(top2)
            part["p3"].append(p[:, 2])
            part["y3"].append(top3)
    result = {}
    for group, part in parts.items():
        p1, y1 = np.concatenate(part["p1"]), np.concatenate(part["y1"])
        p2, y2 = np.concatenate(part["p2"]), np.concatenate(part["y2"])
        p3, y3 = np.concatenate(part["p3"]), np.concatenate(part["y3"])
        result[group] = Evaluation(
            races=len(part["loss"]),
            log_loss=float(np.mean(part["loss"])),
            brier_win=float(np.mean((p1 - y1) ** 2)),
            brier_top2=float(np.mean((p2 - y2) ** 2)),
            brier_top3=float(np.mean((p3 - y3) ** 2)),
            win_bins=_bins(p1, y1, WIN_EDGES),
            top3_bins=_bins(p3, y3, TOP3_EDGES),
        )
    return result


# --- comparing feature sets on later days ----------------------------------------------

PRACTICAL_LOG_LOSS = 0.002  # per race; fixed before measuring (docs/prediction.md)


def variants(
    candidates: dict[str, tuple[str, ...]] | None = None, base: tuple[str, ...] | None = None
) -> dict[str, tuple[str, ...]]:
    """The base model ("base": no candidate group) and every combination of candidate
    groups added to it."""
    candidates = CANDIDATES if candidates is None else candidates
    base = BASE_FEATURES if base is None else base
    out = {"base": base}
    for r in range(1, len(candidates) + 1):
        for combo in itertools.combinations(candidates, r):
            out["+".join(combo)] = base + tuple(f for g in combo for f in candidates[g])
    return out


def two_lines_of_seven(x: np.ndarray) -> bool:
    """Seven riders with exactly two lines of two or more riders."""
    col = {name: i for i, name in enumerate(FEATURES)}
    behind = x[:, [col["second"], col["third_plus"], col["solo"]]].any(axis=1)
    return len(x) == 7 and int((~behind).sum()) == 2


def cells_of(x: np.ndarray) -> list[str]:
    """Each rider's place in the line, read back from the feature matrix: head / second /
    third with the line size (4: four or more), fourth_plus, solo, contested (the riders
    who share a place) and head_contested (the head they fight behind)."""
    col = {name: i for i, name in enumerate(FEATURES)}

    def sized(row: np.ndarray, name: str, column: str, least: int) -> str:
        return f"{name}_{min(int(round(row[col[column]])) + least, 4)}"

    out = []
    for row in x:
        if row[col["contested"]] > 0.5:
            out.append("contested")
        elif row[col["solo"]] > 0.5:
            out.append("solo")
        elif row[col["head_contested"]] > 0.5:
            out.append("head_contested")
        elif row[col["fourth_plus"]] > 0.5:
            out.append("fourth_plus")
        elif row[col["third_plus"]] > 0.5:
            out.append(sized(row, "third", "third_size", 3))
        elif row[col["second"]] > 0.5:
            out.append(sized(row, "second", "second_size", 2))
        else:
            out.append(sized(row, "head", "head_size", 2))
    return out


@dataclass(frozen=True)
class Scored:
    """A race predicted by every variant, each fitted on earlier days only."""

    race: Race
    probs: dict[str, np.ndarray]  # variant -> (riders, 3): win, top 2, top 3


def _predict_block(
    train: list[Race], test: list[Race], columns: dict[str, tuple[str, ...]], min_races: int
) -> list[Scored]:
    models: dict[str, Model] = {}
    for name, c in columns.items():  # the later variants start from the first one's weights
        first = next(iter(models.values()), None)
        models[name] = fit(train, min_races=min_races, columns=c, init=first)
    return [
        Scored(
            race, {n: expected_places(m.params[race.group], race.x)[0] for n, m in models.items()}
        )
        for race in test
        if all(race.group in m.params for m in models.values())
    ]


def walk_forward(
    races: list[Race],
    start: date,
    end: date,
    *,
    columns: dict[str, tuple[str, ...]],
    days: int = TRAINING_DAYS,
    step: int = 14,
    groups: tuple[str, ...] = ("A", "S"),
    min_races: int = MIN_RACES,
    jobs: int = 1,
) -> list[Scored]:
    """Predicts the races of start <= day < end in blocks of `step` days; every block uses
    models fitted on the `days` days before it (`jobs` blocks at a time). Races of a group
    some variant has no model for are left out."""
    dated = [r for r in races if r.day is not None and r.group in groups]
    blocks = []
    block = start
    while block < end:
        following = min(block + timedelta(days=step), end)
        train = [r for r in dated if block - timedelta(days=days) <= r.day < block]
        blocks.append((train, [r for r in dated if block <= r.day < following]))
        block = following
    if jobs == 1:
        parts = [_predict_block(train, test, columns, min_races) for train, test in blocks]
    else:
        with ProcessPoolExecutor(jobs) as pool:
            waiting = [
                pool.submit(_predict_block, train, test, columns, min_races)
                for train, test in blocks
            ]
            parts = [w.result() for w in waiting]
    return [s for part in parts for s in part]


def _race_scores(scored: Scored, names: list[str]) -> list[float]:
    """Per variant: -log P(winner) and the squared errors of win / top 2 / top 3 summed
    over the riders; then the number of riders."""
    n = len(scored.race.x)
    hit = np.zeros((n, 3))
    hit[scored.race.order[0], 0] = 1
    hit[list(scored.race.order[:2]), 1] = 1
    hit[list(scored.race.order[:3]), 2] = 1
    row = []
    for name in names:
        p = scored.probs[name]
        row.append(-math.log(max(p[scored.race.order[0], 0], 1e-12)))
        row.extend(((p - hit) ** 2).sum(axis=0))
    return [*row, float(n)]


def _measures(totals: np.ndarray, races: Any, names: list[str]) -> dict[str, dict[str, Any]]:
    """variant -> log_loss / brier_win / brier_top2 / brier_top3 from column sums."""
    riders = totals[..., -1]
    out = {}
    for k, name in enumerate(names):
        out[name] = {"log_loss": totals[..., 4 * k] / races} | {
            f"brier_{place}": totals[..., 4 * k + 1 + j] / riders
            for j, place in enumerate(("win", "top2", "top3"))
        }
    return out


def decide_feature(
    value: float,
    ci: tuple[float, float],
    halves: tuple[float, float],
    by_group: tuple[float, ...],
    practical: float = PRACTICAL_LOG_LOSS,
) -> str:
    """入れる / 入れない / 保留 for a change of the win log loss (negative: better).

    入れない first when the interval lies inside +-practical (negligible) or above 0
    (worse). 入れる needs an interval below 0, a point estimate of at least `practical`,
    both halves better and no group worse.
    """
    lo, hi = ci
    if (-practical < lo and hi < practical) or lo > 0:
        return "入れない"
    better = hi < 0 and value <= -practical
    if better and all(h < 0 for h in halves) and all(g <= 0 for g in by_group):
        return "入れる"
    return "保留"


def compare(
    scored: list[Scored],
    *,
    base: str = "base",
    new_from: date | None = None,
    segments: dict[str, np.ndarray] | None = None,
    n_boot: int = 2000,
    seed: int = 0,
) -> dict[str, Any]:
    """How the variants score the same races, against `base` (aggregates only).

    Intervals resample races (paired across variants); the halves split at the median
    race day. A candidate group is judged by `decide_feature` on the men's win log loss
    of base + that group alone; "adopted" is the variant made of the groups to add.
    `new_from` adds the races from that day on as a segment, `segments` more masks.
    """
    names = list(scored[0].probs)
    table = np.array([_race_scores(s, names) for s in scored])
    days = np.array([s.race.day.toordinal() for s in scored])
    group = np.array([s.race.group for s in scored])
    field = np.array([len(s.race.x) for s in scored])
    cells = [cells_of(s.race.x) for s in scored]
    masks = {
        "men": np.ones(len(scored), bool),
        "A": group == "A",
        "S": group == "S",
        "S7": (group == "S") & (field == 7),
        "S9": (group == "S") & (field == 9),
        "contested": np.array(["contested" in c for c in cells]),
        "two_lines7": np.array([two_lines_of_seven(s.race.x) for s in scored]),
    }
    if new_from is not None:
        masks["new"] = days >= new_from.toordinal()
    masks |= segments or {}
    rng = np.random.default_rng(seed)

    def differences(rows: np.ndarray) -> dict[str, dict[str, dict[str, Any]]]:
        """variant -> measure -> change against base (value, ci95, halves)."""
        part, n = table[rows], int(rows.sum())
        if n == 0:
            return {}
        early = days[rows] <= np.median(days[rows])
        whole = _measures(part.sum(axis=0), n, names)
        halves = [
            _measures(part[half].sum(axis=0), int(half.sum()), names) if half.any() else None
            for half in (early, ~early)
        ]
        boots = []
        for _ in range(0, n_boot, 250):  # in chunks: the weights are (replicates, races)
            w = rng.multinomial(n, np.full(n, 1 / n), size=min(250, n_boot))
            boots.append(w @ part)
        boot = _measures(np.concatenate(boots)[:n_boot], n, names) if n_boot else None
        out = {}
        for name in names:
            out[name] = {}
            for measure in whole[name]:
                entry: dict[str, Any] = {
                    "value": round(float(whole[name][measure]), 5),
                    "change": round(float(whole[name][measure] - whole[base][measure]), 5),
                }
                if name != base:
                    if boot is not None:
                        diff = boot[name][measure] - boot[base][measure]
                        entry["ci95"] = [
                            round(float(q), 5) for q in np.quantile(diff, [0.025, 0.975])
                        ]
                    entry["halves"] = [
                        None if h is None else round(float(h[name][measure] - h[base][measure]), 5)
                        for h in halves
                    ]
                out[name][measure] = entry
        return out

    by_segment = {segment: differences(mask) for segment, mask in masks.items()}
    decisions, adopted = {}, []
    for candidate in CANDIDATES:
        if candidate not in names:
            continue
        men = by_segment["men"][candidate]["log_loss"]
        by_group = tuple(
            by_segment[g][candidate]["log_loss"]["change"] for g in ("A", "S") if by_segment[g]
        )
        halves = tuple(h for h in men["halves"] if h is not None)
        verdict = (
            decide_feature(men["change"], tuple(men["ci95"]), halves, by_group)
            if "ci95" in men and len(halves) == 2
            else "保留"
        )
        decisions[candidate] = {
            "change": men["change"],
            "ci95": men.get("ci95"),
            "halves": men["halves"],
            "by_group": dict(zip(("A", "S"), by_group, strict=False)),
            "decision": verdict,
        }
        if verdict == "入れる":
            adopted.append(candidate)
    adopted_name = "+".join(adopted) if adopted else base

    def residuals(name: str, rows: np.ndarray) -> dict[str, dict[str, Any]]:
        """cell -> riders and the mean of (happened - predicted) for the win and the top 3."""
        sums: dict[str, np.ndarray] = defaultdict(lambda: np.zeros(3))
        for i in np.flatnonzero(rows):
            s = scored[i]
            p = s.probs[name]
            for k, cell in enumerate(cells[i]):
                won, top3 = k == s.race.order[0], k in s.race.order[:3]
                sums[cell] += (1.0, won - p[k, 0], top3 - p[k, 2])
        return {
            cell: {
                "riders": int(v[0]),
                "win": round(float(v[1] / v[0]), 4),
                "top3": round(float(v[2] / v[0]), 4),
            }
            for cell, v in sorted(sums.items())
        }

    def calibration(name: str) -> dict[str, list[dict[str, Any]]]:
        p1 = np.concatenate([s.probs[name][:, 0] for s in scored])
        p3 = np.concatenate([s.probs[name][:, 2] for s in scored])
        y1 = np.concatenate([np.arange(len(s.race.x)) == s.race.order[0] for s in scored])
        y3 = np.concatenate([np.isin(np.arange(len(s.race.x)), s.race.order[:3]) for s in scored])
        return {
            place: [
                {"from": b.lo, "to": b.hi, "riders": b.n,
                 "predicted": round(b.predicted, 4), "observed": round(b.observed, 4)}
                for b in _bins(p, y.astype(float), edges)
            ]
            for place, p, y, edges in (("win", p1, y1, WIN_EDGES), ("top3", p3, y3, TOP3_EDGES))
        }  # fmt: skip

    shown = list(dict.fromkeys([base, adopted_name, names[-1]]))  # base, adopted, everything
    return {
        "races": {segment: int(mask.sum()) for segment, mask in masks.items()},
        "practical": PRACTICAL_LOG_LOSS,
        "decisions": decisions,
        "adopted": adopted_name,
        "variants": by_segment,
        "residuals": {
            name: {g: residuals(name, masks[g]) for g in ("men", "A", "S")} for name in shown
        },
        "calibration": {name: calibration(name) for name in shown},
    }


# --- predicting a race card ------------------------------------------------------------


@dataclass(frozen=True)
class LineChance:
    places: tuple[tuple[int, ...], ...]  # car numbers by place (two or more: contested)
    lead: float | None  # chance to take the B (None: the model does not say)
    win: float  # ... that the winner comes from the line
    first_two: float | None  # ... that it takes the 1st and the 2nd (None for one rider)


@dataclass(frozen=True)
class Prediction:
    group: str
    cars: list[int]
    probs: np.ndarray  # (riders, 3): win, top 2, top 3
    by_car: dict[int, dict[str, Any]]  # line positions used (every rider)
    guessed: bool  # the formation was guessed from the regions
    scratched: list[int]
    no_score: list[int]  # riders without a score (counted 3 below the lowest)
    lines: tuple[LineChance, ...] = ()  # the men's, once the formation is published
    new: tuple[int, ...] = ()  # riders whose rating was raised after their debut (debut.py)


def _line_chances(cars: list[int], where: Lines, seen: LineChances) -> tuple[LineChance, ...]:
    out = []
    for k in range(len(seen.win)):
        places: dict[int, list[int]] = defaultdict(list)
        for car, line, pos in zip(cars, where.line, where.pos, strict=True):
            if line == k:
                places[int(pos)].append(car)
        alone = sum(len(p) for p in places.values()) == 1
        out.append(
            LineChance(
                tuple(tuple(sorted(places[pos])) for pos in sorted(places)),
                None if np.isnan(seen.lead[k]) else float(seen.lead[k]),
                float(seen.win[k]),
                None if alone else float(seen.first_two[k]),
            )
        )
    return tuple(out)


def predict_race(
    model: Model,
    race_class: str | None,
    rows: list[dict[str, Any]],
    by_car: dict[int, dict[str, Any]] | None,
    day: date | None = None,
    earlier: list[form.Places] | None = None,
) -> Prediction | None:
    """Probabilities for a race card; None when the race's group has no model.

    `day` picks the ratings of the riders (default: the latest ones of the model) and
    `earlier` holds the races of the meeting before that day (form.py; none on the first).
    """
    group = group_of(race_class)
    if group is None or group not in model.params:
        return None
    ratings = model.ratings_on(day)
    forms = form.totals(earlier or [], ratings)
    riders = []
    for r in rows:
        if not is_scratched(r):
            so_far, fell = forms.get(r.get("racer_id"), (0.0, 0.0))
            rated = ratings.get(r.get("racer_id"))
            riders.append({**r, "rating": rated, "form": so_far, "fell": fell})
    if model.debuts is not None and group != "L":
        rises = model.debuts.rises(riders, day)
        riders = [{**r, "rise": up} for r, up in zip(riders, rises, strict=True)]
    if len(riders) < 2:
        return None
    scratched = sorted(int(r["car_no"]) for r in rows if is_scratched(r))
    cars = [int(r["car_no"]) for r in riders]
    if group == "L":
        lines, guessed = {}, False  # no lines in girls' keirin
    elif by_car:
        lines, guessed = close_gaps({int(c): v for c, v in by_car.items()}, set(scratched)), False
    else:
        lines, guessed = _by_car(guess_formation([_guess_input(r) for r in riders])), True
    lines = _alone(lines, cars)
    x, chances = feature_matrix(riders, lines), ()
    if group in model.linked and not guessed and len(riders) >= 3:
        where = lines_of(cars, lines)
        seen = model.linked[group].race(x, where)
        probs, chances = seen.places, _line_chances(cars, where, seen)
    else:
        probs = model.probabilities(group, x)
    no_score = [c for c, r in zip(cars, riders, strict=True) if not (_num(r.get("score")) or 0) > 0]
    new = tuple(c for c, r in zip(cars, riders, strict=True) if r.get("rise"))
    return Prediction(group, cars, probs, lines, guessed, scratched, no_score, chances, new)
