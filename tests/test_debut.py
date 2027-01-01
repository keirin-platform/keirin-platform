import json
from dataclasses import replace
from datetime import date, timedelta

import numpy as np
import pytest
from test_linkage import COL, features, members, write_meetings
from test_predict import full_card, params, write_day
from test_strength import FIRST

from keirin import cli, debut, debut_eval, linkage, predict
from keirin.debut import RISE, SPAN, Debuts
from keirin.predict import Race

DAY = date(2026, 7, 1)


def racer(car: int, number: int, term: str, place: int | None = 1, score: float = 75.0, **more):
    return full_card(car, score, place, racer_id=f"{number:06d}", term=term, **more)


def test_a_race_of_one_class_of_the_school():
    assert debut.is_own(["129"] * 7)
    assert not debut.is_own(["129"] * 6 + ["127"])
    assert not debut.is_own([""] * 7)  # not known
    assert not debut.is_own(["129"] * 2)


def write_debut(data_dir, ordinary_days: int) -> None:
    """Riders 1-3 race one another in May; rider 1 joins riders 11 and 12 in July, without a
    place on the second day. Riders 11-13 are of one class that nobody entered."""
    may = date(2026, 5, 1)
    new = [racer(c, c, "129", c) for c in (1, 2, 3)]
    blank = [racer(c, c + 10, "", c) for c in (1, 2, 3)]
    write_day(data_dir, may, {("11", 1): ("Ａ級男ア予", new), ("11", 2): ("Ａ級一般", blank)})
    for k in range(ordinary_days):
        place = None if k == 1 else 1
        rows = [racer(1, 1, "129", place), racer(2, 11, "90", 2), racer(3, 12, "95", 3)]
        write_day(data_dir, DAY + timedelta(days=k), {("11", 1): ("Ａ級チ予選", rows)})


def test_the_ordinary_races_of_a_new_rider_are_counted(tmp_path):
    write_debut(tmp_path, ordinary_days=SPAN + 3)
    debuts = Debuts.from_tables(tmp_path)
    days = [DAY + timedelta(days=k) for k in range(SPAN + 3)]
    # neither the races among themselves, nor the day itself, nor one without a place
    assert [debuts.ordinary("000001", d) for d in days[:5]] == [0, 1, 1, 2, 3]
    assert debuts.ordinary("000001", days[-1]) == debuts.ordinary("000001") == SPAN
    assert debuts.rise("000001", days[0]) == RISE
    assert debuts.rise("000001", days[1]) == pytest.approx(RISE * (1 - 1 / SPAN))
    assert debuts.rise("000001", days[-1]) == 0
    assert debuts.rise("000002") == RISE  # no ordinary race yet
    assert debuts.rise("000001", date(2026, 5, 1)) == 0  # not known to be new before that day
    for known in ("000011", "000012", "999999", "", None):
        assert debuts.rise(known, days[0]) == 0


def test_nobody_is_raised_in_a_race_among_their_own_class(tmp_path):
    write_debut(tmp_path, ordinary_days=3)
    debuts = Debuts.from_tables(tmp_path)
    new, known = racer(1, 2, "129"), racer(2, 11, "90")
    day = DAY + timedelta(days=3)
    assert debuts.rises([new, known, known], day) == [RISE, 0, 0]
    own = [racer(1, 2, "129"), racer(2, 3, "129"), racer(3, 4, "129")]  # car 3 in his first race
    assert [debuts.rise(r["racer_id"], day) for r in own] == [RISE, RISE, 0]
    assert debuts.rises(own, day) == [0, 0, 0]
    assert debuts.rises([{**r, "term": None} for r in own], day) == [RISE, RISE, 0]


def test_the_prediction_raises_the_new_men(tmp_path):
    """The same features from a card of the viewer as from the tables."""
    write_debut(tmp_path, ordinary_days=2)
    day = DAY + timedelta(days=2)
    rows = [racer(1, 1, "129", 1), racer(2, 11, "90", 2), racer(3, 12, "95", 3)]
    write_day(tmp_path, day, {("11", 1): ("Ａ級チ予選", rows), ("11", 2): ("Ｌ級ガ予１", rows)})
    week = {date(2026, 6, 29): {"000001": 0.0, "000011": 0.0, "000012": 0.0}}
    debuts = Debuts.from_tables(tmp_path)
    man, girl = predict.load_races(tmp_path, day, ratings=week, debuts=debuts)
    weights = {g: params(b_rating=1.0, t2=1.0, t3=1.0) for g in ("A", "L")}
    model = predict.Model(weights, {}, None, None, week, debuts=debuts)
    card = [{**r, "term": int(r["term"])} for r in rows]  # numbers on a live card
    for name, race in (("Ａ級チ予選", man), ("Ｌ級ガ予１", girl)):
        found = predict.predict_race(model, name, card, None, day)
        np.testing.assert_allclose(
            found.probs, predict.race_probabilities(weights["A"], race.x), atol=1e-12
        )
    up = np.exp(RISE * (1 - 1 / SPAN))  # one race with a place in two days
    assert predict.predict_race(model, "Ａ級チ予選", card, None, day).probs[0, 0] == pytest.approx(
        up / (up + 2)
    )
    assert girl.x[:, COL["rating"]].tolist() == [0, 0, 0]
    shown = [
        predict.predict_race(model, n, card, None, day).new for n in ("Ａ級一般", "Ｌ級ガ予１")
    ]
    assert shown == [(1,), ()]


def test_the_model_of_the_viewer_knows_the_new_men(tmp_path):
    write_meetings(tmp_path, days=12)
    new = [racer(c, 900 + c, "129", c) for c in (1, 2, 3)]
    write_day(tmp_path, FIRST - timedelta(days=30), {("11", 1): ("Ａ級男ア予", new)})
    model = linkage.fit_recent(tmp_path, days=12)
    assert model.debuts.rise("000901", FIRST + timedelta(days=12)) == RISE
    assert model.debuts.rise("000001", FIRST + timedelta(days=12)) == 0


def test_no_tables(tmp_path):
    assert Debuts.from_tables(tmp_path).rise("000001", DAY) == 0


def line_rows(race_no: int, *where: tuple[int, int, int, int]) -> list[dict]:
    return [
        {"venue_code": "11", "race_no": race_no, "car_no": c, "line_no": ln, "line_pos": lp,
         "line_size": ls, "contested": False, "formation": "-", "source": "keirin.jp"}
        for c, ln, lp, ls in where
    ]  # fmt: skip


def test_load_races_raises_the_ratings_of_the_new_men(tmp_path):
    write_debut(tmp_path, ordinary_days=0)
    men = [racer(1, 1, "129", 1), racer(2, 11, "90", 2), racer(3, 12, "95", 3),
           racer(4, 13, "99", 4)]  # fmt: skip
    girls = [racer(1, 2, "130", 1), racer(2, 14, "90", 2), racer(3, 15, "95", 3)]
    formation = line_rows(1, (1, 1, 1, 3), (2, 1, 2, 3), (3, 1, 3, 3), (4, 2, 1, 1))
    races = {("11", 1): ("Ａ級チ予選", men), ("11", 2): ("Ｌ級ガ予１", girls)}
    write_day(tmp_path, DAY, races, formation)
    ratings = {date(2026, 6, 29): {"000001": -0.5, "000011": -2.0, "000012": -1.0}}
    options = {"start": DAY, "ratings": ratings}
    debuts = Debuts.from_tables(tmp_path)
    raised, girl = predict.load_races(tmp_path, **options, debuts=debuts)
    plain, same = predict.load_races(tmp_path, **options)
    strength = np.array([-0.5 + RISE, -2, -1, -2])
    np.testing.assert_allclose(raised.x[:, COL["rating"]], strength - strength.mean())
    head = raised.x[0, COL["rating"]]
    assert raised.x[1, COL["second_x_head_rating"]] == head
    assert raised.x[2, COL["third_x_head_rating"]] == head
    assert raised.rise.tolist() == [RISE, 0, 0, 0] and raised.riders[0] == "000001"
    np.testing.assert_array_equal(girl.x, same.x)  # the girls are left as they are
    assert not girl.rise.any() and not plain.rise.any()
    # taking the rise out again, or putting it in, is the same as loading without or with it
    np.testing.assert_allclose(debut_eval.with_rise(raised, plain.rise).x, plain.x, atol=1e-12)
    np.testing.assert_allclose(debut_eval.with_rise(plain, raised.rise).x, raised.x, atol=1e-12)
    assert debut_eval.has_new(raised) and not debut_eval.has_new(plain)


def simulate(n: int, *, gain: float, seed: int = 0) -> list[Race]:
    """Races on the rating alone; every other one has a new leader, who is better than his
    rating by `gain` times the rise the model gives him. The new men come in the last days."""
    rng, out = np.random.default_rng(seed), []
    for k in range(n):
        where = members(*[(3, 2, 2), (3, 3, 1), (4, 2, 1), (2, 2, 2, 1)][k % 4])
        rating, rise = rng.normal(0, 1, 7), np.zeros(7)
        if k >= n * 0.6 and k % 2:
            rise[0] = RISE * (1 - (k // 2 % SPAN) / SPAN)
        order = np.argsort(-(rating + gain * rise + rng.gumbel(size=7)))[:3]
        shown = rating + rise - rise.mean() - rating.mean()
        x = features(where, rating=shown)
        for head in np.flatnonzero((where.pos == 1) & (where.size > 1)):
            mine = where.line == where.line[head]
            x[mine & (where.pos == 2), COL["second_x_head_rating"]] = shown[head]
            x[mine & (where.pos > 2), COL["third_x_head_rating"]] = shown[head]
        day = FIRST + timedelta(days=k * 60 // n)
        ids = tuple(f"{k % 40 if i == 0 else 100 + i:06d}" for i in range(7))
        out.append(Race("A", x, tuple(int(i) for i in order), day, race_class="Ａ級チ予選",
                        lines=where, lead=0, rise=rise, riders=ids))  # fmt: skip
    return out


OPTIONS = {"days": 45, "step": 15, "min_races": 50, "jobs": 1, "score": debut_eval._score_block}
START, END = FIRST + timedelta(days=45), FIRST + timedelta(days=60)


def test_new_riders_better_than_their_ratings_are_found():
    scored = linkage.walk_forward(simulate(1600, gain=1.0), START, END, **OPTIONS)
    result = debut_eval.summarise(scored, new_from=None, n_boot=300)
    decision = result["decision"]
    assert decision["decision"] == "入れる" and decision["worse"] == []
    assert decision["change"] < -0.03 and decision["ci95"][1] < 0
    assert result["by_rider"]["ci95"][1] < 0 and result["by_rider"]["riders"] == 20
    found = {k: v["shuffled"]["log_loss"]["change"] for k, v in result["against_now"].items() if v}
    assert found["new_riders"] > 0  # the rise of somebody else does not help
    assert result["races"]["new_riders"] == result["races"]["without"] == 200
    assert sum(b["riders"] for b in result["by_starts"]) == 200
    first = result["by_starts"][0]["win"]
    assert first["seen"] > first["now"] + 0.05
    assert abs(first["seen"] - first["raised"]) < first["seen"] - first["now"]
    assert result["lead"]["new_riders"]["races"] == 200
    above = result["above_the_chance"]
    assert above["decision"] == "正の効果" and above["riders"] == 20 and above["starts"] == 200
    win, starts = above["now"]["win"], result["by_starts"]
    for key in ("now", "seen"):  # the same numbers as by the starts, in one
        total = sum(b["riders"] * b["win"][key] for b in starts) / 200
        assert win["said" if key == "now" else "seen"] == pytest.approx(total, abs=1e-3)
    assert win["above"] == pytest.approx(win["seen"] - win["said"], abs=1e-3)
    assert win["ci95"][0] < win["above"] < win["ci95"][1]
    assert min(win["halves"]) < win["above"] < max(win["halves"])
    low, high = above["win_ci95_by_rider"]
    assert low < win["above"] < high


def test_new_riders_as_good_as_their_ratings_are_left_alone():
    scored = linkage.walk_forward(simulate(1600, gain=0.0), START, END, **OPTIONS)
    result = debut_eval.summarise(scored, new_from=None, n_boot=300)
    assert result["decision"]["decision"] == "入れない" and result["decision"]["change"] > 0.03
    above = result["above_the_chance"]
    assert above["decision"] != "正の効果" and abs(above["now"]["win"]["above"]) < 0.06
    # nobody's score says anything here: everyone has the same chance
    assert above["score"]["win"]["said"] == pytest.approx(1 / 7, abs=0.01)


def test_the_rises_are_dealt_to_the_others():
    rng = np.random.default_rng(0)
    for r in simulate(60, gain=0.0)[40:]:
        other = debut_eval.shuffled(r, rng)
        assert sorted(other) == sorted(r.rise) and not (other * r.rise).any()
        x = debut_eval.with_rise(r, other).x
        assert x[:, COL["rating"]].sum() == pytest.approx(0, abs=1e-9)
    alone = replace(r, rise=np.ones(7))  # everybody is new: nobody to give them to
    assert not debut_eval.shuffled(alone, rng).any() and not debut_eval.has_new(alone)


def entry(change: float, low: float, high: float, halves=(-0.05, -0.05)) -> dict:
    return {"change": change, "ci95": [low, high], "halves": list(halves)}


@pytest.mark.parametrize(
    ("new", "worse", "expected"),
    [
        (entry(-0.05, -0.07, -0.03), None, "入れる"),
        (entry(-0.05, -0.07, -0.03, (-0.11, 0.01)), None, "保留"),  # one half only
        (entry(-0.015, -0.028, -0.002), None, "保留"),  # better, by less than it takes
        (entry(-0.05, -0.11, 0.01), None, "保留"),
        (entry(-0.005, -0.015, 0.005), None, "入れない"),
        (entry(0.05, 0.02, 0.08), None, "入れない"),
        (entry(-0.05, -0.07, -0.03), ("without", "log_loss"), "保留"),
        (entry(-0.05, -0.07, -0.03), ("new_riders", "brier_top3"), "保留"),
    ],
)
def test_judge(new, worse, expected):
    even = entry(0.0, -0.001, 0.001)
    segments = {
        s: {"raised": {m: even for m in ("log_loss", "brier_top2", "brier_top3")}}
        for s in ("new_riders", "men", "A", "S", "without")
    }
    segments["new_riders"]["raised"] = {**segments["new_riders"]["raised"], "log_loss": new}
    if worse:
        segments[worse[0]]["raised"][worse[1]] = entry(0.002, 0.001, 0.003)
    found = debut_eval.judge(segments)
    assert found["decision"] == expected
    assert found["worse"] == ([":".join(worse)] if worse else [])


def test_the_result_of_a_race_does_not_reach_its_prediction():
    races = simulate(300, gain=1.0)
    swapped = [r if r.day < START else replace(r, order=r.order[::-1], lead=3) for r in races]
    first, again = (linkage.walk_forward(x, START, END, **OPTIONS) for x in (races, swapped))
    assert len(first) == len(again) > 50
    for a, b in zip(first, again, strict=True):
        for name in debut_eval.VARIANTS:
            np.testing.assert_array_equal(a.linked.scored.probs[name], b.linked.scored.probs[name])


def test_predict_debut_command(tmp_path, capsys):
    write_meetings(tmp_path, days=32, names=("Ａ級一般", "Ａ級チ予選"))
    day = [FIRST + timedelta(days=d) for d in range(32)]
    argv = ["predict-debut", "--date", day[20].isoformat(), "--to", day[31].isoformat(),
            "--days", "20", "--step", "6", "--min-races", "50", "--boot", "100", "--jobs", "2",
            "--data-dir", str(tmp_path)]  # fmt: skip
    with pytest.raises(ValueError, match="no race with a new rider"):
        cli.main(argv)
    new = [racer(c, 900 + c, "129", c) for c in (1, 2, 3)]
    write_day(tmp_path, FIRST - timedelta(days=30), {("11", 1): ("Ａ級男ア予", new)})
    where = [(c, *line) for c, line in enumerate(
        [(1, 1, 3), (1, 2, 3), (1, 3, 3), (2, 1, 2), (2, 2, 2), (3, 1, 2), (3, 2, 2)], start=1
    )]  # fmt: skip
    for k in range(22, 30):
        rows = [racer(c, c, "90", c, bh="B" if c == 1 else "") for c in range(1, 8)]
        rows[0] = racer(1, 901 + k % 2, "129", 1, bh="B")
        write_day(tmp_path, day[k], {("11", 1): ("Ａ級チ予選", rows)}, line_rows(1, *where))
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    result = json.loads(out)
    assert "00090" not in out  # aggregates only
    assert (result["rise"], result["span"]) == (RISE, SPAN)
    assert result["races"]["new_riders"] == 8 and result["by_rider"]["riders"] == 2
    assert result["decision"]["decision"] in ("入れる", "入れない", "保留")
    assert [b["starts"] for b in result["by_starts"]] == [[0, 2], [3, 5]]
    assert result["lead"]["new_riders"]["races"] == 8
