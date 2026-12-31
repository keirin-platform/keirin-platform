"""The comparison of the rating with the race score, on made-up races with a known answer."""

from datetime import date, timedelta

import numpy as np
import pytest

from keirin import rating, rating_eval, storage
from keirin.cli import main
from keirin.rating import RaceOrder
from keirin.rating_eval import Setting

FLAT = Setting(float("inf"), None, (2.0, 1.0))


def write_day(data_dir, day, races, *, label="初日", venue="11", grade="F2"):
    """races: [[(racer_id, class, score, finish_pos), ...], ...]"""
    key = {"date": day.isoformat(), "venue_code": venue}
    entries = [
        {**key, "race_no": n, "car_no": car, "racer_id": r, "racer_name": "テスト"}
        | {"class": c, "score": s, "finish_pos": f}
        for n, race in enumerate(races, 1)
        for car, (r, c, s, f) in enumerate(race, 1)
    ]
    meeting = {**key, "venue_name": "架空", "grade": grade, "day_label": label}
    storage.write_tables(data_dir, day, {"entries": entries, "meetings": [meeting]})


def test_meetings_start_on_their_first_day(tmp_path):
    first = date(2026, 5, 1)
    race = [[("A", "S1", 100.0, 1), ("B", "S1", 99.0, 2)]]
    for k, label in enumerate(["初日", "2日目", "最終日", "初日", "2日目"]):
        write_day(tmp_path, first + timedelta(days=k), race, label=label)
    starts = rating_eval.meeting_starts(tmp_path, first + timedelta(days=2), first.replace(day=5))
    assert starts[("2026-05-03", "11")] == first  # it began before the days asked for
    assert starts[("2026-05-05", "11")] == date(2026, 5, 4)  # a new meeting the next day


def test_the_rating_does_not_see_the_meeting_it_is_compared_in(tmp_path):
    # B beats A on the first two days of the meeting; before it, A always beat B.
    race = [[("A", "S1", 100.0, 1), ("B", "S1", 99.0, 2)]]
    upset = [[("A", "S1", 100.0, 2), ("B", "S1", 99.0, 1)]]
    write_day(tmp_path, date(2026, 5, 1), race)
    for k, label in enumerate(["初日", "2日目", "最終日"]):
        write_day(tmp_path, date(2026, 5, 10 + k), upset, label=label)
    table = rating.order_table(rating.load_orders(tmp_path))
    cards = rating_eval.load_cards(tmp_path, date(2026, 5, 10), date(2026, 5, 12), table.ids)
    days = np.unique(np.concatenate([cards.start, cards.day]))
    [(theta, _)] = rating_eval.fit_days(table, list(days), [FLAT], jobs=1)
    a = cards.rider == table.ids.index("A")
    b = cards.rider == table.ids.index("B")
    before = rating_eval.values_on(cards, days, theta)
    live = rating_eval.values_on(cards, days, theta, cards.day)
    assert (before[a] > before[b]).all()
    assert np.ptp(before[a]) == 0  # the same value on all three days, like the score
    assert live[a][2] < live[b][2]


def test_average_opponents_lose_only_who_was_beaten():
    day = date(2026, 5, 1)
    duel = [RaceOrder(day, ("STRONG", "WEAK"), ("S", "S"))] * 30
    for rider, opponent in (("X", "STRONG"), ("Y", "WEAK")):
        duel += [
            RaceOrder(day, (rider, opponent), ("S", "S")),
            RaceOrder(day, (opponent, rider), ("S", "S")),
        ]
    table = rating.order_table(duel)
    fitted = rating.fit(table, date(2026, 6, 1), **FLAT.options())
    simple = dict(zip(table.ids, rating_eval.against_average(table, fitted, FLAT), strict=True))
    assert fitted.theta["X"] > fitted.theta["Y"] + 0.5
    assert simple["X"] == pytest.approx(simple["Y"])
    assert simple["STRONG"] > simple["X"] > simple["WEAK"]


def test_average_opponents_equal_the_rating_when_all_are_equal():
    # Everybody beats everybody once: all are average, so nothing is lost.
    day, ids = date(2026, 5, 1), "ABCD"
    orders = [RaceOrder(day, (a, b), ("S", "S")) for a in ids for b in ids if a != b]
    table = rating.order_table(orders)
    fitted = rating.fit(table, date(2026, 6, 1), **FLAT.options())
    simple = rating_eval.against_average(table, fitted, FLAT)
    assert simple == pytest.approx([fitted.theta[r] for r in table.ids], abs=1e-3)


def test_hits_count_pairs_and_skip_dead_heats():
    value = np.array([[3.0, 2.0, 2.0, 9.0]])
    finish = np.array([[1, 2, 2, 0]])  # a dead heat for 2nd, and a rider without a place
    ok = np.array([[True, True, True, False]])
    assert rating_eval.pairs_of(finish, ok).tolist() == [2.0]
    assert rating_eval.hits(value, finish, ok).tolist() == [2.0]
    assert rating_eval.hits(-value, finish, ok).tolist() == [0.0]
    assert rating_eval.hits(np.zeros((1, 4)), finish, ok).tolist() == [1.0]  # half of each pair


def test_a_score_of_zero_is_no_score(tmp_path):
    day = date(2026, 5, 1)
    write_day(tmp_path, day, [[("A", "S1", 0.0, 1), ("B", "S1", 99.0, 2), ("C", "S1", 98.0, 3)]])
    cards = rating_eval.load_cards(tmp_path, day, day, ["A", "B", "C"])
    assert np.isnan(cards.official[0, 0]) and np.isnan(cards.corrected[0, 0])
    ok = np.isfinite(cards.official)
    assert rating_eval.pairs_of(cards.finish, ok).tolist() == [1.0]  # only B and C


def result(diff, lo, hi, halves=None):
    return {"difference": diff, "ci95": [lo, hi], "halves": halves or [diff, diff]}


def test_verdict_follows_the_rule():
    good, bad_part = result(0.008, 0.006, 0.010), result(-0.004, -0.007, -0.001)
    assert rating_eval.verdict(good, [good, good]) == "足す"
    assert rating_eval.verdict(good, [good, bad_part]) == "保留"
    assert rating_eval.verdict(result(0.008, 0.006, 0.01, [0.02, -0.001]), []) == "保留"
    assert rating_eval.verdict(result(0.004, 0.002, 0.006), []) == "保留"
    assert rating_eval.verdict(result(0.002, 0.001, 0.004), []) == "足さない"
    assert rating_eval.verdict(result(-0.009, -0.011, -0.007), []) == "足さない"
    assert rating_eval.decide_column(["足す", "足す"]) == "足す"
    assert rating_eval.decide_column(["足す", "保留"]) == "保留"
    assert rating_eval.decide_column(["足す", "足さない"]) == "足さない"


@pytest.fixture(scope="module")
def season(tmp_path_factory):
    """Five months of races: the finishing order follows a strength the scores know badly."""
    data_dir = tmp_path_factory.mktemp("season")
    rng = np.random.default_rng(1)
    riders = [f"s{i:02}" for i in range(28)] + [f"g{i:02}" for i in range(14)]
    strength = dict(zip(riders, rng.normal(0, 1.2, len(riders)), strict=True))
    score = {r: 100 + 3 * (v + rng.normal(0, 2.0)) for r, v in strength.items()}
    day, first = date(2026, 1, 1), date(2026, 1, 1)
    while day < first + timedelta(days=150):
        races = []
        for pool in (riders[:28], riders[28:]):
            for field in np.array_split(rng.permutation(pool), len(pool) // 7):
                noise = {r: strength[r] + rng.gumbel() for r in field}
                place = {r: k for k, r in enumerate(sorted(field, key=lambda r: -noise[r]), 1)}
                kind = "S1" if field[0][0] == "s" else "L1"
                races.append([(r, kind, round(score[r], 2), place[r]) for r in field])
        label = ["初日", "2日目", "最終日"][(day - first).days % 3]
        write_day(data_dir, day, races, label=label)
        day += timedelta(days=1)
    return data_dir


def test_summary_finds_a_rating_that_knows_more(season):
    out = rating_eval.rating_eval_summary(
        season,
        tune=(date(2026, 3, 2), date(2026, 3, 31)),
        test=(date(2026, 4, 1), date(2026, 5, 30)),
        settings=[Setting(30.0, 3, (2.0, 1.0)), FLAT],
        n_boot=200,
    )
    assert out["setting"]["half_life"] is None  # strengths never change here
    assert [s["half_life"] for s in out["settings_tried"]] == [30.0, None]
    men = out["男子"]
    assert men["decision"] == "足す"
    assert men["all"]["races"] == 60 * 4
    assert men["all"]["rate"]["rating"] > men["all"]["rate"]["corrected"] + 0.03
    assert men["all"]["corrected_vs_official"]["difference"] == 0  # nobody changed class
    assert men["winner"]["win_loss"]["rating"] < men["winner"]["win_loss"]["corrected"]
    assert men["blend_weight_of_rating"] > 0.5
    assert men["groups"]["開催の初日"]["races"] + men["groups"]["開催の2日目以降"]["races"] == 240
    assert "A級" not in men["groups"]
    assert out["ガールズ"]["all"]["races"] == 60 * 2
    assert "s0" not in str(out)  # aggregates only


def test_command_prints_json(season, capsys):
    args = ["rating-eval", "--tune-from", "2026-03-20", "--tune-to", "2026-03-31"]
    args += ["--date", "2026-05-01", "--to", "2026-05-12", "--jobs", "1", "--boot", "20"]
    assert main([*args, "--data-dir", str(season)]) == 0
    assert '"decision"' in capsys.readouterr().out
