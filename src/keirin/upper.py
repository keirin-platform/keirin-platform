"""Finals and 特選・選抜 in the men's prediction. See docs/prediction.md.

Two questions, judged apart on later days (`keirin predict-upper`):

- upper: do the places in the line weigh differently in these races? (ADDED)
- final link: by how much is the link of linkage.py to be multiplied in a 決勝? One number,
  the one that suits the orders of the finals best.

Neither was adopted on 2027-01-01, so the model of the viewer knows nothing of them; they are
kept to be asked again on later races.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from unicodedata import normalize

import numpy as np

from keirin import linkage, predict, research, strength
from keirin.linkage import Linked, LinkedRace
from keirin.predict import FEATURES, Race

# Decided before the evaluation (docs/prediction.md)
PRACTICAL = 0.001  # of the win log loss of the men
LINK_PRACTICAL = 0.12  # of the multiplier: about 0.05 pairs a race, as in LAW-001
SCALES = np.round(np.arange(0.5, 1.505, 0.05), 2)  # multipliers tried


ADDED = ("second_upper", "third_upper", "solo_upper")
PLACES = [FEATURES.index(f) for f in ("second", "third_plus", "solo")]  # what ADDED repeats
NAMES = ("特選", "選抜", "特秀")


def is_final(race_class: str) -> bool:
    """決勝 (not 準決勝)."""
    name = normalize("NFKC", race_class)
    return "決勝" in name and "準決" not in name


def is_upper(race_class: str) -> bool:
    """決勝, 特選, 選抜 or 特秀."""
    name = normalize("NFKC", race_class)
    return is_final(name) or (any(n in name for n in NAMES) and "予" not in name)


@dataclass(frozen=True)
class UpperRace:
    linked: LinkedRace
    link_loss: dict[str, np.ndarray] | None  # finals: loss of the order, by variant and SCALES


def _marked(races: list[Race], marks: list[bool]) -> list[Race]:
    """The races with the columns of ADDED: 番手, 3番手 or further back and 単騎 if marked."""
    return [
        replace(r, x=np.hstack([r.x, r.x[:, PLACES] * mark]))
        for r, mark in zip(races, marks, strict=True)
    ]


def versions(races: list[Race], rng: np.random.Generator) -> dict[str, list[Race]]:
    """The races of one class as every variant reads them: without the mark, with the mark
    dealt out at random (it should then say nothing), and with the mark of the race."""
    marks = [is_upper(r.race_class) for r in races]
    return {
        "now": _marked(races, [False] * len(races)),
        "shuffled": _marked(races, [bool(m) for m in rng.permutation(marks)]),
        "upper": _marked(races, marks),
    }


def scaled(model: Linked, scale: float) -> Linked:
    """The model with the link (not the lead) multiplied."""
    order = replace(model.order, second=scale * model.order.second, third=scale * model.order.third)
    return replace(model, order=order)


def link_losses(model: Linked, races: list[Race]) -> np.ndarray:
    """(races, SCALES): -log of the chance of the order seen."""
    b = linkage.pack([(r.x, r.lines) for r in races])
    rows, order = np.arange(len(races)), np.array([r.order[:3] for r in races])
    chances = [scaled(model, s).orders(b)[rows, *order.T] for s in SCALES]
    return -np.log(np.maximum(np.stack(chances, axis=1), 1e-12))


def _score_block(train: list[Race], test: list[Race], min_races: int) -> list[UpperRace]:
    out = []
    for group in ("A", "S"):
        members, today = [[r for r in part if r.group == group] for part in (train, test)]
        if len(members) < min_races or not today:
            continue
        rng = np.random.default_rng(today[0].day.toordinal())
        learned, asked = versions(members, rng), versions(today, rng)
        models = {n: linkage.fit(races, link=True, lead=True) for n, races in learned.items()}
        packed = {n: linkage.pack([(r.x, r.lines) for r in races]) for n, races in asked.items()}
        orders = {n: m.orders(packed[n]) for n, m in models.items()}
        finals = [i for i, r in enumerate(today) if is_final(r.race_class)]
        losses: dict[int, dict[str, np.ndarray]] = {i: {} for i in finals}
        for name in ("now", "upper") if finals else ():
            found = link_losses(models[name], [asked[name][i] for i in finals])
            for i, loss in zip(finals, found, strict=True):
                losses[i][name] = loss
        leads = models["upper"].leads(packed["upper"])
        scored = linkage.linked_races(asked["upper"], packed["upper"], orders, leads)
        out += [UpperRace(s, losses.get(i)) for i, s in enumerate(scored)]
    return out


def best_scale(loss: np.ndarray) -> np.ndarray:
    """(..., SCALES) -> the multiplier with the least loss, between the ones tried (the curve is
    smooth: the lowest point of the parabola through the least three)."""
    at = np.clip(loss.argmin(axis=-1), 1, len(SCALES) - 2)[..., None]
    low, mid, high = (np.take_along_axis(loss, at + k, axis=-1)[..., 0] for k in (-1, 0, 1))
    step = SCALES[1] - SCALES[0]
    bend = low - 2 * mid + high
    shift = np.where(bend > 0, (low - high) / (2 * np.where(bend > 0, bend, 1)), 0)
    return np.clip(SCALES[at[..., 0]] + step * shift, SCALES[0], SCALES[-1])


def decide_link(value: float, ci: tuple[float, float], halves: tuple[float, ...]) -> str:
    """入れる / 入れない / 保留 for a weaker link in the finals."""
    lo, hi = ci
    if (1 - LINK_PRACTICAL < lo and hi < 1 + LINK_PRACTICAL) or lo > 1:
        return "入れない"
    if hi < 1 and value <= 1 - LINK_PRACTICAL and len(halves) == 2 and max(halves) < 1:
        return "入れる"
    return "保留"


def final_link(races: list[UpperRace], variant: str, *, n_boot: int) -> dict[str, Any]:
    """The multiplier of the link that suits the finals best under `variant`."""
    finals = [r for r in races if r.link_loss is not None]
    if not finals:
        return {}
    loss = np.array([r.link_loss[variant] for r in finals])
    days = np.array([r.linked.scored.race.day.toordinal() for r in finals])
    group = np.array([r.linked.scored.race.group for r in finals])
    rng, n = np.random.default_rng(0), len(loss)
    boot = best_scale(rng.multinomial(n, np.full(n, 1 / n), size=n_boot) @ loss / n)
    ci = tuple(float(q) for q in np.quantile(boot, [0.025, 0.975]))
    value, early = float(best_scale(loss.mean(axis=0))), days <= np.median(days)
    halves = tuple(float(best_scale(loss[h].mean(axis=0))) for h in (early, ~early) if h.any())
    one = int(np.flatnonzero(SCALES == 1.0)[0])
    return {
        "finals": n,
        "scale": round(value, 3),
        "ci95": [round(v, 3) for v in ci],
        "halves": [round(v, 3) for v in halves],
        "by_group": {
            g: round(float(best_scale(loss[group == g].mean(axis=0))), 3)
            for g in ("A", "S")
            if (group == g).any()
        },
        "practical": LINK_PRACTICAL,
        "gain": round(float(loss[:, one].mean() - loss.mean(axis=0).min()), 5),
        "decision": decide_link(value, ci, halves),
    }


def position_wins(races: list[LinkedRace], *, n_boot: int) -> dict[str, Any]:
    """Wins of the leaders and of the 番手 minus the chances given to them, per race."""
    out: dict[str, Any] = {"races": len(races)}
    for name in races[0].scored.probs:
        above = {"head": [], "second": []}
        for r in races:
            where, p = r.scored.race.lines, r.scored.probs[name][:, 0].copy()
            p[r.scored.race.order[0]] -= 1
            above["head"].append(-p[(where.pos == 1) & (where.size > 1)].sum())
            above["second"].append(-p[where.pos == 2].sum())
        out[name] = {
            k: {
                "per_race": round(float(np.mean(v)), 4),
                "ci95": [round(q, 4) for q in research.bootstrap_ci(np.array(v), n_boot=n_boot)],
            }
            for k, v in above.items()
        }
    return out


def summarise(races: list[UpperRace], *, new_from: date | None, n_boot: int) -> dict[str, Any]:
    linked = [r.linked for r in races]
    men = [r.scored.race for r in linked]
    upper = np.array([is_upper(r.race_class) for r in men])
    final = np.array([is_final(r.race_class) for r in men])
    segments = strength.form_segments(men) | {
        "upper": upper,
        "special": upper & ~final,
        "others": ~upper,
        "challenge": np.array(
            [r.group == "A" and "チ" in normalize("NFKC", r.race_class) for r in men]
        ),
    }
    compared = predict.compare(
        [r.scored for r in linked],
        base="now",
        new_from=new_from,
        segments=segments,
        n_boot=n_boot,
    )
    judged = linkage.judge(compared["variants"], "upper", "log_loss", PRACTICAL)
    kept = "upper" if judged["decision"] == "入れる" else "now"
    group = np.array([r.group for r in men])
    parts = {"men": np.ones(len(men), bool), "A": group == "A", "S": group == "S"} | {
        k: segments[k] for k in ("upper", "finals", "special", "others", "challenge")
    }
    split = {k: [linked[i] for i in np.flatnonzero(m)] for k, m in parts.items() if m.any()}
    return {
        "races": compared["races"],
        "decisions": {
            "upper": judged,
            "final_link": {"against": kept, **final_link(races, kept, n_boot=n_boot)},
        },
        "final_link": {v: final_link(races, v, n_boot=n_boot) for v in ("now", "upper")},
        "against_now": compared["variants"],
        "position_wins": {k: position_wins(v, n_boot=n_boot) for k, v in split.items()},
        "linked": {k: linkage.linked_measures(v, "now", n_boot) for k, v in split.items()},
        "pairs": {k: linkage.pair_measures(v, n_boot) for k, v in split.items()},
        "lead": {k: linkage.lead_measures(split[k]) for k in ("men", "A", "S") if k in split},
        "calibration": compared["calibration"],
    }


def upper_summary(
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
    scored = linkage.walk_forward(
        races, test[0], end, days=days, step=step, min_races=min_races, jobs=jobs,
        score=_score_block,
    )  # fmt: skip
    if not scored:
        raise ValueError("no race could be predicted from the days before")
    return summarise(scored, new_from=new_from, n_boot=n_boot)
