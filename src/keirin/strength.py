"""Do the corrected score, the rating and the form in the meeting make the prediction better?
See docs/prediction.md.

The model of 2026 read the official score. Two groups of features are tried on top of it
(`predict.STRENGTHS`, adopted on 2027-01-01): the correction of the score for class changes,
then the rating of who beat whom. The rating is judged on top of the correction once that is
adopted, so it gets no credit for what the corrected score already says. Every model is fitted
on the days before the races it predicts, and a race only reads the ratings of its Monday
(`rating.monday`).

`form_summary` then tries how the riders did earlier in the meeting (form.py, `predict.FORM`)
on top of the model that has both, for the men and for the girls apart (adopted for both on
2027-01-01).

Every output is an aggregate: no rider ids or names leave this module.
"""

from __future__ import annotations

import math
from concurrent.futures import ProcessPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from unicodedata import normalize

import numpy as np

from keirin import predict, rating, rating_eval
from keirin.debut import Debuts
from keirin.newcomers import Newcomers
from keirin.predict import CARD_AND_LINES, FEATURES, FORM, STRENGTHS, Race, Scored
from keirin.research import bootstrap_ci, decide
from keirin.score import History, window_start

# Win log loss per race; decided before the evaluation (docs/prediction.md)
PRACTICAL = {"adjust": 0.001, "rating": 0.002, "form": 0.001}
FORM_PRACTICAL = 0.03  # of the difference in wins between the best and the worst form
VARIANTS = predict.variants(STRENGTHS, CARD_AND_LINES)  # base, adjust, rating, adjust+rating
WITH_FORM = {  # base, form
    "men": predict.variants(FORM, CARD_AND_LINES + tuple(f for g in STRENGTHS.values() for f in g)),
    "girls": predict.variants(FORM, CARD_AND_LINES),
}
AVERAGE = "adjust+average"  # adjust+rating with every opponent taken as the average of the tier
TOP_GRADES = ("GP", "G1", "G2", "G3")
TERM_MONTHS = (1, 2, 3, 7, 8, 9)  # the score window still holds races of the term before
CHUNK_DAYS = 30

Weekly = dict[date, dict[str, float]]


def weekly_ratings(
    data_dir: Path, start: date, end: date, *, jobs: int, average: bool = True
) -> tuple[Weekly, Weekly]:
    """Monday -> rider -> rating for the races of start <= day < end, and the same with every
    opponent taken as an average rider of the tier (no riders without `average`)."""
    table = rating.order_table(rating.load_orders(data_dir))
    first, last = rating.monday(start), rating.monday(end - timedelta(days=1))
    days = list(range(first.toordinal(), last.toordinal() + 1, 7))
    setting = rating_eval.Setting(
        rating.DEFAULT_HALF_LIFE, rating.DEFAULT_PLACES, rating.DEFAULT_PRIOR
    )
    [fits] = rating_eval.fit_days(table, days, [setting], jobs=jobs, average=average)
    return tuple(
        {
            date.fromordinal(day): {
                r: float(v) for r, v in zip(table.ids, row, strict=True) if np.isfinite(v)
            }
            for day, row in zip(days, values, strict=True)
        }
        for values in fits
    )


def _load(
    data_dir: Path, start: date, end: date, ratings: list[Weekly], debuts: Debuts | None
) -> list[list[Race]]:
    history = History.from_tables(data_dir, since=window_start(start))
    return [
        predict.load_races(
            data_dir, start=start, end=end, history=history, ratings=weekly, debuts=debuts
        )
        for weekly in ratings
    ]


def load_races(
    data_dir: Path,
    start: date,
    end: date,
    ratings: list[Weekly],
    *,
    jobs: int,
) -> list[list[Race]]:
    """The races of start <= day < end, once per set of ratings (in the same order), with the
    ratings of the new men raised as the prediction does (debut.py)."""
    chunks, debuts = [], Debuts.from_tables(data_dir)
    while start < end:
        following = min(start + timedelta(days=CHUNK_DAYS), end)
        mondays = (rating.monday(start), following)
        chunks.append(
            (start, following, [{m: v for m, v in w.items() if mondays[0] <= m < mondays[1]}
                                for w in ratings], debuts)
        )  # fmt: skip
        start = following
    if jobs == 1:
        parts = [_load(data_dir, *chunk) for chunk in chunks]
    else:
        with ProcessPoolExecutor(jobs) as pool:
            parts = [f.result() for f in [pool.submit(_load, data_dir, *c) for c in chunks]]
    return [[race for part in parts for race in part[k]] for k in range(len(ratings))]


def score_races(
    races: list[Race],
    average: list[Race],
    start: date,
    end: date,
    *,
    days: int,
    step: int,
    min_races: int,
    jobs: int,
) -> list[Scored]:
    """The races of start <= day < end predicted by every variant and by AVERAGE."""
    options = {"days": days, "step": step, "min_races": min_races, "jobs": jobs}
    scored = predict.walk_forward(races, start, end, columns=VARIANTS, **options)
    other = predict.walk_forward(
        average, start, end, columns={AVERAGE: VARIANTS["adjust+rating"]}, **options
    )
    out = []
    for a, b in zip(scored, other, strict=True):
        if (a.race.day, a.race.order) != (b.race.day, b.race.order):
            raise ValueError("the two sets of races differ")
        out.append(Scored(a.race, b.probs | a.probs))  # adjust+rating last: it is calibrated
    return out


def segments_of(scored: list[Scored]) -> dict[str, np.ndarray]:
    """Races to look at apart (never judged)."""
    at = FEATURES.index("adjust")
    moved = np.array([bool(np.ptp(s.race.x[:, at]) > 0) for s in scored])
    grade = np.array([s.race.grade for s in scored])
    month = np.array([s.race.day.month for s in scored])
    top, early = np.isin(grade, TOP_GRADES), np.isin(month, TERM_MONTHS)
    return {
        "moved": moved,
        "not_moved": ~moved,
        "g3_up": top,
        "f1": grade == "F1",
        "f2": grade == "F2",
        "first_months": early,
        "other_months": ~early,
    }


def judge(
    by_segment: dict[str, dict[str, Any]], variant: str, practical: float, check: float | None
) -> dict[str, Any]:
    """入れる / 入れない / 保留 for `variant` (the rule in docs/prediction.md).

    Unlike `predict.compare`, a class counts as worse only when its whole interval is;
    `check` is the change on other days, which must be an improvement as well.
    """
    men = by_segment["men"][variant]["log_loss"]
    groups = {g: by_segment[g][variant]["log_loss"] for g in ("A", "S") if by_segment[g]}
    decision = predict.decide_feature(
        men["change"],
        tuple(men["ci95"]),
        tuple(men["halves"]),
        tuple(g["ci95"][0] for g in groups.values()),
        practical,
    )
    if decision == "入れる" and check is not None and check >= 0:
        decision = "保留"
    return {**men, "practical": practical, "by_group": groups, "check": check, "decision": decision}


def summarise(
    scored: list[Scored], early: list[Scored], *, new_from: date | None, n_boot: int
) -> dict[str, Any]:
    """The two decisions, and every variant against the model of today and the correction."""
    options = {"new_from": new_from, "n_boot": n_boot}
    segments = segments_of(scored)
    base = predict.compare(scored, base="base", segments=segments, **options)
    checked = predict.compare(early, base="base", segments=segments_of(early), n_boot=n_boot)
    over = predict.compare(scored, base="adjust", segments=segments, **options)
    adjust = judge(
        base["variants"],
        "adjust",
        PRACTICAL["adjust"],
        checked["variants"]["men"]["adjust"]["log_loss"]["change"],
    )
    # The rating is judged on top of the correction when the correction is in.
    accepted = adjust["decision"] == "入れる"
    against, variant = ("adjust", "adjust+rating") if accepted else ("base", "rating")
    rated = judge((over if accepted else base)["variants"], variant, PRACTICAL["rating"], None)
    return {
        "races": base["races"],
        "check_races": checked["races"],
        "decisions": {"adjust": adjust, "rating": {"against": against, **rated}},
        "against_base": base["variants"],
        "against_adjust": {
            segment: {v: values[v] for v in ("adjust+rating", AVERAGE) if v in values}
            for segment, values in over["variants"].items()
        },
        "check": checked["variants"],
        "calibration": base["calibration"],
    }


def form_segments(races: list[Race]) -> dict[str, np.ndarray]:
    """Races to look at apart (never judged)."""
    names = [normalize("NFKC", r.race_class) for r in races]
    semi = np.array(["準決" in n for n in names])
    earlier, at = np.array([r.earlier for r in races]), FEATURES.index("fell")
    return {
        "first_day": earlier == 0,
        "later_days": earlier > 0,
        "second_day": earlier == 1,
        "third_day_on": earlier > 1,
        "semifinals": semi,
        "finals": np.array(["決勝" in n for n in names]) & ~semi,
        "after_a_fall": np.array([bool(r.x[:, at].any()) for r in races]),
        "g3_up": np.isin([r.grade for r in races], TOP_GRADES),
    }


def form_effect(scored: list[Scored], *, n_boot: int) -> dict[str, Any]:
    """By how much the rider with the best form of the race beats the probability of the model
    that does not know the form, minus the same for the rider with the worst form."""
    at, rows, days = FEATURES.index("form"), [], []
    for s in scored:
        so_far = s.race.x[:, at]
        if s.race.earlier == 0 or np.ptp(so_far) < 1e-9:
            continue
        place = np.full(len(so_far), 9)
        place[list(s.race.order)] = (1, 2, 3)
        above = np.stack([place == 1, place <= 3]) - s.probs["base"][:, [0, 2]].T
        ends = (np.isclose(so_far, so_far.max()), np.isclose(so_far, so_far.min()))
        rows.append([above[k, end].mean() for k in (0, 1) for end in ends])
        days.append((s.race.day.toordinal(), s.race.earlier))
    if not rows:
        return {}
    value, day = np.array(rows), np.array(days)
    out = {}
    earlier = day[:, 1]
    parts = {"later_days": earlier > 0, "second_day": earlier == 1, "third_day_on": earlier > 1}
    for name, part in parts.items():
        if not part.any():
            continue
        v, early = value[part], day[part, 0] <= np.median(day[part, 0])
        out[name] = {"races": int(part.sum())}
        for k, measure in enumerate(("win", "top3")):
            best, worst = v[:, 2 * k], v[:, 2 * k + 1]
            gap = best - worst
            ci = bootstrap_ci(gap, n_boot=n_boot)
            halves = tuple(float(gap[h].mean()) if h.any() else math.nan for h in (early, ~early))
            out[name][measure] = {
                "best": round(float(best.mean()), 4),
                "worst": round(float(worst.mean()), 4),
                "difference": round(float(gap.mean()), 4),
                "ci95": [round(q, 4) for q in ci],
                "halves": [round(h, 4) for h in halves],
            }
            if measure == "win":
                out[name][measure]["decision"] = decide(ci, halves, FORM_PRACTICAL)
    return out


def form_summary(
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
    ratings, _ = weekly_ratings(data_dir, first, end, jobs=jobs, average=False)
    [races] = load_races(data_dir, first, end, [ratings], jobs=jobs)
    new = Newcomers.from_tables(data_dir)
    out = {}
    for name, groups in (("men", ("A", "S")), ("girls", ("L",))):
        scored = predict.walk_forward(
            races, test[0], end, columns=WITH_FORM[name], groups=groups,
            days=days, step=step, min_races=min_races, jobs=jobs,
        )  # fmt: skip
        if not scored:
            continue
        segments = form_segments([s.race for s in scored])
        compared = predict.compare(scored, new_from=new_from, segments=segments, n_boot=n_boot)
        settled = [s for s in scored if not new.among(s.race.riders, s.race.day)]
        out[name] = {
            "races": compared["races"],
            "decision": judge(compared["variants"], "form", PRACTICAL["form"], None),
            "variants": compared["variants"],
            "calibration": compared["calibration"],
            **{
                key: {
                    label: form_effect([s for s in part if s.race.group in members], n_boot=n_boot)
                    for label, members in {"all": groups, **{g: (g,) for g in groups}}.items()
                }
                for key, part in (("effect", scored), ("effect_without_new_riders", settled))
            },
        }
    if not out:
        raise ValueError("no race could be predicted from the days before")
    return out


def strength_summary(
    data_dir: Path,
    *,
    test: tuple[date, date],
    check: tuple[date, date],
    days: int,
    step: int,
    min_races: int,
    jobs: int,
    n_boot: int,
    new_from: date | None = None,
) -> dict[str, Any]:
    """`test` and `check` are (first day, last day), both predicted from the `days` before."""
    first = min(test[0], check[0]) - timedelta(days=days)
    end = max(test[1], check[1]) + timedelta(days=1)
    ratings = weekly_ratings(data_dir, first, end, jobs=jobs)
    races, average = load_races(data_dir, first, end, list(ratings), jobs=jobs)
    parts = [
        score_races(
            races, average, start, last + timedelta(days=1),
            days=days, step=step, min_races=min_races, jobs=jobs,
        )
        for start, last in (test, check)
    ]  # fmt: skip
    if not all(parts):
        raise ValueError("no race could be predicted from the days before")
    return summarise(*parts, new_from=new_from, n_boot=n_boot)
