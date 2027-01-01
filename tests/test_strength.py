import json
from datetime import date, timedelta

import numpy as np
import pytest
from test_predict import COL, dated, full_card, matrix, params, simulate, write_day, write_debut_of

from keirin import cli, predict, storage, strength
from keirin.predict import Race

FIRST = date(2026, 3, 2)  # a Monday


def write_races(data_dir, days: int, per_day: int = 4, riders: int = 28, seed: int = 0) -> None:
    """A級 races of seven whose card score is a poor guess of the strength behind the orders."""
    rng = np.random.default_rng(seed)
    truth = rng.normal(0, 1.2, riders)
    for d in range(days):
        races = {}
        for no in range(1, per_day + 1):
            field = rng.choice(riders, 7, replace=False)
            finish = np.argsort(np.argsort(-(truth[field] + rng.gumbel(size=7)))) + 1
            races[("11", no)] = (
                "Ａ級一般",
                [
                    full_card(
                        car, round(85 + float(rng.normal(truth[i], 3)), 2), int(place),
                        racer_id=f"{i + 1:06d}", prefecture=("東京", "大阪", "福岡")[i % 3],
                    )
                    for car, (i, place) in enumerate(zip(field, finish, strict=True), start=1)
                ],
            )  # fmt: skip
        write_day(data_dir, FIRST + timedelta(days=d), races)


def test_weekly_ratings_read_only_the_races_before_the_monday(tmp_path, tmp_path_factory):
    write_races(tmp_path, days=21)
    second, third = FIRST + timedelta(days=7), FIRST + timedelta(days=14)
    fits, average = strength.weekly_ratings(
        tmp_path, second + timedelta(days=2), third + timedelta(days=3), jobs=1
    )
    assert list(fits) == list(average) == [second, third]
    assert set(fits[second]) == set(average[second]) and fits[second] != average[second]

    shorter = tmp_path_factory.mktemp("shorter")
    write_races(shorter, days=7)  # the same first week and nothing after it
    [again, _] = strength.weekly_ratings(shorter, second, second + timedelta(days=1), jobs=1)
    for rider, value in again[second].items():
        assert fits[second][rider] == pytest.approx(value, abs=1e-3)


def test_load_races_in_chunks_is_the_same_as_at_once(tmp_path, monkeypatch):
    write_races(tmp_path, days=12)
    end = FIRST + timedelta(days=12)
    weekly = {FIRST + timedelta(days=7): {f"{i:06d}": i / 10 for i in range(1, 29)}}
    ratings = [weekly, {}]  # no ratings for the first week
    [whole, _] = strength.load_races(tmp_path, FIRST, end, ratings, jobs=1)
    monkeypatch.setattr(strength, "CHUNK_DAYS", 5)
    [parts, without] = strength.load_races(tmp_path, FIRST, end, ratings, jobs=2)
    assert len(whole) == len(parts) == len(without) == 48
    for a, b, c in zip(whole, parts, without, strict=True):
        np.testing.assert_allclose(a.x, b.x)
        assert (a.day, a.order) == (b.day, b.order) == (c.day, c.order)
        assert not c.x[:, COL["rating"]].any()
    for r in parts:
        assert r.x[:, COL["rating"]].any() == (r.day >= FIRST + timedelta(days=7))


def change(value, ci, halves=(-0.003, -0.003)):
    return {"log_loss": {"value": 1.4, "change": value, "ci95": list(ci), "halves": list(halves)}}


@pytest.mark.parametrize(
    ("men", "a", "s", "check", "expected"),
    [
        ((-0.003, (-0.004, -0.002)), (-0.004, 0.0), (-0.004, 0.002), None, "入れる"),
        # S級 a little worse, but its interval holds 0: not a reason to leave it out
        ((-0.003, (-0.004, -0.002)), (-0.005, -0.003), (-0.001, 0.003), None, "入れる"),
        ((-0.003, (-0.004, -0.002)), (-0.005, -0.003), (0.001, 0.003), None, "保留"),
        ((-0.003, (-0.004, -0.002)), (-0.004, 0.0), (-0.004, 0.002), -0.001, "入れる"),
        ((-0.003, (-0.004, -0.002)), (-0.004, 0.0), (-0.004, 0.002), 0.001, "保留"),
        ((-0.001, (-0.0015, -0.0005)), (-0.004, 0.0), (-0.004, 0.0), -0.001, "入れない"),
        ((-0.003, (-0.007, 0.001)), (-0.004, 0.0), (-0.004, 0.0), -0.001, "保留"),
    ],
)
def test_judge(men, a, s, check, expected):
    by_segment = {
        "men": {"v": change(*men)},
        "A": {"v": change(-0.002, a)},
        "S": {"v": change(-0.002, s)},
    }
    result = strength.judge(by_segment, "v", 0.002, check)
    assert result["decision"] == expected and result["check"] == check


def test_segments_of():
    def race(adjust, grade, day):
        return predict.Scored(Race("A", matrix(3, adjust=adjust), (0, 1, 2), day, grade), {})

    parts = strength.segments_of(
        [race([2, -1, -1], "G3", date(2026, 7, 5)), race([0, 0, 0], "F2", date(2026, 5, 5))]
    )
    assert {k: v.tolist() for k, v in parts.items()} == {
        "moved": [True, False], "not_moved": [False, True], "g3_up": [True, False],
        "f1": [False, False], "f2": [False, True],
        "first_months": [True, False], "other_months": [False, True],
    }  # fmt: skip


@pytest.mark.parametrize(
    ("truth", "decisions", "against"),
    [
        ({"b_adjust": 1.0, "b_rating": 1.0}, ("入れる", "入れる"), "adjust"),
        ({"b_adjust": 1.0}, ("入れる", "入れない"), "adjust"),  # nothing left for the rating
        ({"b_rating": 1.0}, ("入れない", "入れる"), "base"),
    ],
)
def test_summarise_judges_the_rating_on_top_of_the_correction(
    truth, decisions, against, monkeypatch
):
    monkeypatch.setattr(strength, "PRACTICAL", {"adjust": 0.02, "rating": 0.02})
    races = dated(simulate(params(b_score=0.5, **truth), races=1500, field=7), FIRST, per_day=50)
    options = {"days": 14, "step": 8, "min_races": 100, "jobs": 1}
    scored = strength.score_races(
        races, races, FIRST + timedelta(days=14), FIRST + timedelta(days=30), **options
    )
    assert len(scored) == 800
    result = strength.summarise(scored, scored[:300], new_from=None, n_boot=200)
    judged = result["decisions"]
    assert (judged["adjust"]["decision"], judged["rating"]["decision"]) == decisions
    assert judged["rating"]["against"] == against
    assert list(result["calibration"]) == ["base", "adjust+rating"]
    # the same values stand for the average opponents here, so the same change comes out
    men = result["against_adjust"]["men"]
    assert men[strength.AVERAGE]["log_loss"]["change"] == pytest.approx(
        men["adjust+rating"]["log_loss"]["change"], abs=1e-3
    )


def test_predict_strength_command(tmp_path, capsys):
    write_races(tmp_path, days=42, per_day=8)
    day = [(FIRST + timedelta(days=d)).isoformat() for d in range(42)]
    argv = ["predict-strength", "--check-from", day[21], "--check-to", day[27],
            "--date", day[28], "--to", day[41], "--days", "21", "--step", "7",
            "--min-races", "50", "--boot", "100", "--jobs", "2",
            "--data-dir", str(tmp_path)]  # fmt: skip
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    result = json.loads(out)
    assert result["races"]["men"] == 8 * 14 and result["check_races"]["men"] == 8 * 7
    assert set(result["against_base"]["men"]) == {
        "base", "adjust", "rating", "adjust+rating", "adjust+average",
    }  # fmt: skip
    # nobody changed class; the card says little about the strength, the results before do
    adjust = result["against_base"]["men"]["adjust"]["log_loss"]
    assert adjust["change"] == pytest.approx(0, abs=5e-4)  # where the fits stop
    assert result["decisions"]["adjust"]["decision"] == "入れない"
    assert result["decisions"]["rating"]["against"] == "base"
    assert result["against_base"]["men"]["rating"]["log_loss"]["change"] < -0.05
    assert "000001" not in out  # aggregates only


def write_meetings(data_dir, meetings: int, seed: int = 0) -> None:
    """Two-day meetings of A級 riders of equal strength, each with a form that lasts the
    meeting: only the first day tells who will do well on the second."""
    rng = np.random.default_rng(seed)
    for m in range(meetings):
        riders = rng.permutation(np.arange(1, 71))
        form = dict(zip(riders, rng.normal(0, 1.5, len(riders)), strict=True))
        for k in range(2):
            day = FIRST + timedelta(days=2 * m + k)
            key = {"date": day.isoformat(), "venue_code": "11"}
            entries = []
            for no, field in enumerate(rng.permutation(riders).reshape(10, 7), start=1):
                luck = [-form[i] + rng.gumbel() for i in field]
                finish = np.argsort(np.argsort(luck)) + 1
                entries += [
                    {**key, "race_no": no, **full_card(car, 85.0, int(p), racer_id=f"{i:06d}")}
                    for car, (i, p) in enumerate(zip(field, finish, strict=True), start=1)
                ]
            races = [
                {**key, "race_no": no, "race_class": "Ａ級決勝" if k else "Ａ級予選", "entries": 7}
                for no in range(1, 11)
            ]
            label = {"day_label": ("初日", "最終日")[k], "grade": "F2"}
            storage.write_tables(
                data_dir, day, {"meetings": [{**key, **label}], "races": races, "entries": entries}
            )


def test_predict_form_command(tmp_path, capsys):
    write_meetings(tmp_path, meetings=20)
    write_debut_of(tmp_path, "000001", FIRST - timedelta(days=30))
    day = [(FIRST + timedelta(days=d)).isoformat() for d in range(40)]
    argv = ["predict-form", "--date", day[24], "--to", day[39], "--days", "24", "--step", "8",
            "--min-races", "50", "--boot", "100", "--jobs", "2",
            "--data-dir", str(tmp_path)]  # fmt: skip
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    result = json.loads(out)
    assert "girls" not in result and "000001" not in out
    men = result["men"]
    assert men["races"]["men"] == 160 and men["races"]["later_days"] == men["races"]["finals"] == 80
    assert men["races"]["semifinals"] == men["races"]["third_day_on"] == 0
    change = {s: v["form"]["log_loss"]["change"] for s, v in men["variants"].items() if v}
    assert men["decision"]["decision"] == "入れる" and change["later_days"] < -0.1
    assert change["first_day"] == pytest.approx(0, abs=0.02)  # nothing to read yet
    effect = men["effect"]["all"]["later_days"]
    assert effect["races"] == 80 and men["effect"]["S"] == {}
    assert effect["win"]["decision"] == "正の効果" and effect["win"]["difference"] > 0.1
    # one race a day has the rider whose score still counts his race of January
    settled = men["effect_without_new_riders"]
    assert settled["all"]["later_days"]["races"] == settled["A"]["later_days"]["races"] == 72
    assert settled["all"]["later_days"]["win"]["decision"] == "正の効果" and settled["S"] == {}


def test_form_effect_compares_the_two_ends_of_the_race():
    def race(form_values, order, earlier=1, day=0):
        x = np.zeros((len(form_values), len(predict.FEATURES)))
        x[:, predict.FEATURES.index("form")] = form_values
        probs = np.tile([0.25, 0.5, 0.75], (len(form_values), 1))
        r = predict.Race("A", x, order, FIRST + timedelta(days=day), earlier=earlier)
        return predict.Scored(r, {"base": probs})

    scored = [
        race([0.5, 0.0, -0.1, -0.4], (0, 1, 2)),  # best wins, worst is fourth
        race([0.4, 0.4, 0.0, -0.8], (1, 3, 2), day=9),  # two best: the mean of 1st and 4th
        race([0.0, 0.0, 0.0, 0.0], (0, 1, 2)),  # nothing to tell them apart
        race([0.5, 0.0, -0.1, -0.4], (0, 1, 2), earlier=0),
    ]
    out = strength.form_effect(scored, n_boot=50)["later_days"]
    assert out["races"] == 2
    assert (out["win"]["best"], out["win"]["worst"]) == (0.5, -0.25)
    assert out["win"]["difference"] == 0.75 and out["win"]["halves"] == [1.0, 0.5]
    assert (out["top3"]["best"], out["top3"]["worst"]) == (0.0, -0.25)
    assert strength.form_effect(scored[2:], n_boot=50) == {}
