import json
from datetime import date, timedelta

import numpy as np
import pytest
from test_debut import racer
from test_predict import params, write_day
from test_research import formation_rows

from keirin import career, cli, predict
from keirin.career import Lead
from keirin.newcomers import Newcomers

A3, A12 = "チャレンジ", "A級1・2班"
SUMMER, AUTUMN = date(2025, 7, 1), date(2026, 12, 1)


@pytest.mark.parametrize(
    "term, day, year",
    [
        ("125", date(2024, 5, 1), 1),
        ("125", date(2025, 4, 30), 1),
        ("125", date(2025, 7, 1), 2),
        ("125", date(2026, 5, 1), 3),
        ("127", date(2025, 7, 1), 1),
        ("129", date(2026, 12, 1), 1),
        ("123", date(2026, 12, 1), 4),
        ("121", date(2026, 12, 1), 5),
        ("", date(2026, 12, 1), None),  # riders from abroad have no class
    ],
)
def test_the_year_of_a_career(term, day, year):
    assert career.career_year(term, day) == year


# --- from the tables to the leaders ----------------------------------------------------------


def write_races(data_dir, day: date, formation: str = "12/34/5") -> None:
    """Car 1 (class 125) leads at the back and car 2 passes him; car 3 is a veteran of 40."""

    def men(race: int, **back) -> list[dict]:
        places = {1: 2, 2: 1, 3: 3, 4: 4, 5: 5}
        terms = {1: "125", 2: "99", 3: "90", 4: "111", 5: ""}
        ages = {1: 22, 3: 40}
        return [
            racer(
                c, 10 * race + c, terms[c], places[c], age=ages.get(c, 30), **back.get(f"c{c}", {})
            )
            for c in places
        ]

    # the new man of race 4 does not even start
    new = [*men(4, c1={"bh": "B"})[:4], racer(5, 1, "127", None, notes="欠場")]
    races = {
        ("11", 1): ("Ａ級チ予選", men(1, c1={"bh": "HB"})),
        ("11", 2): ("Ａ級一般", men(2, c4={"bh": "B"})),  # a second led at the back
        ("11", 3): ("Ｓ級一般", men(3, c1={"bh": "B"})),
        ("11", 4): ("Ａ級チ予選", new),
        ("11", 5): ("Ｌ級ガ予", men(5, c1={"bh": "B"})),
    }
    write_day(data_dir, day, races, [
        r for n in range(1, 6) for r in formation_rows("11", n, formation)
    ])  # fmt: skip


def write_debut_of_127(data_dir) -> None:
    opening, debut = date(2025, 1, 5), date(2025, 5, 2)
    write_day(data_dir, opening, {("11", 1): ("Ａ級一般", [racer(c, 90 + c, str(80 + c), c)
                                                         for c in (1, 2, 3)])})  # fmt: skip
    own = [racer(c, c, "127", c) for c in (1, 2, 3)]
    write_day(data_dir, debut, {("11", 1): ("Ａ級男ア予", own)})


def leads_of(data_dir, day: date) -> tuple[list[Lead], dict[str, int]]:
    model = predict.Model({g: params() for g in "ASL"}, {}, None, None)
    new = Newcomers.from_tables(data_dir)
    return career.load_leads(data_dir, day, day + timedelta(days=1), model, new)


def test_the_leaders_of_the_races_without_new_riders(tmp_path):
    write_debut_of_127(tmp_path)
    write_races(tmp_path, SUMMER)
    leads, counts = leads_of(tmp_path, SUMMER)
    assert counts == {"races": 3, "left_out": 1}  # race 4, for the man who did not start
    assert [(x.group, x.year, x.age, x.back) for x in leads] == [
        (A3, 2, 22, True), (A3, 20, 40, False),
        (A12, 2, 22, False), (A12, 20, 40, False),
        ("S級", 2, 22, True), ("S級", 20, 40, False),
    ]  # fmt: skip
    first = leads[0]
    assert (first.won, first.second_won) == (False, True)
    assert first.expected == pytest.approx(0.2)  # five riders of the same score
    assert first.race == leads[1].race != leads[2].race
    assert [x.rider for x in leads[:3]] == ["000011", "000013", "000021"]


def test_a_contested_line_does_not_count_at_the_back(tmp_path):
    write_debut_of_127(tmp_path)
    write_races(tmp_path, SUMMER, formation="1(23)/45")
    leads, _ = leads_of(tmp_path, SUMMER)
    assert [(x.year, x.back) for x in leads[:2]] == [(2, False), (9, False)]
    assert leads[0].second_won is False  # nobody is the second of a contested line


def test_a_long_period_is_read_in_parts(tmp_path):
    write_debut_of_127(tmp_path)
    days = [SUMMER + timedelta(days=k) for k in (-1, 0, 29, 30, 45, 46)]
    for day in days:
        write_races(tmp_path, day)
    periods = [(SUMMER, days[4]), (days[5], days[5])]
    read = [
        career.load_periods(tmp_path, periods, days=3, min_races=1, jobs=jobs) for jobs in (1, 2)
    ]
    assert read[0] == read[1]
    (long, about), (short, _) = read[0]
    assert sorted({x.race[0] for x in long}) == days[1:5] and len({x.race for x in long}) == 12
    assert about["from"] == "2025-07-01" and about["to"] == "2025-08-15"
    assert (about["races"], about["left_out"]) == (12, 4)
    assert {x.race[0] for x in short} == {days[5]}


# --- the figures ------------------------------------------------------------------------------


def lead(year, won, second, *, group=A3, age=24, rider="r", race=0, back=True, expected=0.3):
    return Lead(group, year, age, rider, race, back, won, second, expected)


def many(n: int, year, wins: int, seconds: int, **fields) -> list[Lead]:
    """`n` lines, a leader of his own each: the first `wins` won by him, then by his second."""
    return [
        lead(year, i < wins, wins <= i < wins + seconds, rider=f"{year}-{i}",
             race=(year, fields.get("group"), i), **fields)
        for i in range(n)
    ]  # fmt: skip


def season(**more) -> list[Lead]:
    return [
        *many(40, 1, 24, 6), *many(60, 2, 30, 12), *many(100, 3, 30, 30, age=27),
        *many(100, 9, 25, 40, age=35),
        *many(50, 1, 25, 10, group=A12), *many(200, 9, 40, 70, group=A12, age=30),
    ]  # fmt: skip


def test_the_difference_by_the_career_of_the_leader():
    other_period = [*many(50, 2, 30, 10), *many(100, 9, 30, 30)]
    result = career.career_summary([season(), other_period], n_boot=200)
    young = result["back_line"][A3]["2年以内"]
    assert young["lines"] == 150 and young["leaders"] == 100  # fifty lead in both
    assert young["lines_by_period"] == [100, 50]
    assert young["head_win"] == pytest.approx(84 / 150, abs=1e-4)
    assert young["second_win"] == pytest.approx(28 / 150, abs=1e-4)
    assert young["value"] == pytest.approx(-56 / 150, abs=1e-4)
    assert young["by_period"] == [pytest.approx(-0.36), pytest.approx(-0.4)]
    assert young["ci95"][0] < young["value"] < young["ci95"][1] < 0
    assert young["decision"] == "負の効果" and young["practical"] == 0.03
    others = result["back_line"][A3]["そのほか"]
    assert others["lines"] == 300 and others["by_period"] == [pytest.approx(0.075), 0.0]
    bands = result["bands"][A3]
    assert [bands[b]["lines"] for b in ("1年目", "2年目", "3〜4年目", "5年目以降")] == [
        40, 110, 100, 200,
    ]  # fmt: skip
    ages = result["others_by_age"][A3]
    assert ages["27歳以下"]["lines"] == 200 and ages["28歳以上"]["lines"] == 100
    assert result["back_line"]["S級"]["2年以内"]["lines"] == 0
    assert result["back_line"]["S級"]["2年以内"]["decision"] == "保留"


def test_lines_that_did_not_lead_at_the_back_count_in_the_excess_only():
    result = career.career_summary([many(200, 1, 100, 0, back=False)], n_boot=500)
    assert result["back_line"][A3]["2年以内"]["lines"] == 0
    excess = result["excess"][A3]["1年目"]
    assert excess["rides"] == 200 and excess["win"] == 0.5
    assert excess["expected"] == pytest.approx(0.3)
    assert excess["value"] == pytest.approx(0.2)
    assert excess["ci95"][0] == pytest.approx(0.2 - 1.96 * 0.5 / 200**0.5, abs=0.03)


def test_an_unknown_career_is_among_the_others():
    result = career.career_summary([many(10, None, 5, 2)], n_boot=10)
    assert result["back_line"][A3]["そのほか"]["lines"] == 10
    assert all(band["lines"] == 0 for band in result["bands"][A3].values())


def test_the_interval_by_rider_is_wider_when_a_rider_leads_often():
    one_each = many(200, 1, 100, 50)
    ten_each = [
        lead(1, i < 100, 100 <= i < 150, rider=f"r{i // 10}", race=i) for i in range(200)
    ]  # the ten lines of a rider all end the same way
    narrow, wide = (
        career.career_summary([x], n_boot=500)["back_line"][A3]["2年以内"]
        for x in (one_each, ten_each)
    )
    assert wide["ci95"] == narrow["ci95"]  # by race: who leads does not matter
    width = [np.diff(c["ci95_by_rider"])[0] for c in (narrow, wide)]
    assert width[1] > 2 * width[0]


def test_shuffled_careers_show_no_difference():
    result = career.career_summary([season()], n_boot=400)["shuffled"][A3]
    assert result["gap"] == pytest.approx(-0.36 - 0.075)
    assert result["mean"] == pytest.approx(0, abs=0.02)
    assert result["range95"][0] < 0 < result["range95"][1] and result["range95"][0] > -0.25
    assert result["share_as_large"] == 0


MINUS, PLUS, NONE, OPEN = "負の効果", "正の効果", "実質的な差なし", "保留"


@pytest.mark.parametrize(
    "a3, a12, a12_others, verdict",
    [
        (MINUS, MINUS, PLUS, "法則にする"),
        (MINUS, MINUS, NONE, "法則にする"),
        (MINUS, MINUS, OPEN, "法則にする"),
        (MINUS, MINUS, MINUS, "候補のまま"),
        (MINUS, OPEN, PLUS, "チャレンジだけ法則にする"),
        (MINUS, NONE, MINUS, "チャレンジだけ法則にする"),
        (OPEN, MINUS, PLUS, "A級1・2班だけ法則にする"),
        (NONE, PLUS, PLUS, "否定する"),
        (NONE, NONE, MINUS, "否定する"),
        (OPEN, NONE, PLUS, "候補のまま"),
    ],
)
def test_what_becomes_of_the_candidate(a3, a12, a12_others, verdict):
    assert career.verdict(a3, a12, a12_others) == verdict


def test_the_verdict_comes_from_the_decisions():
    result = career.career_summary([season(), season()], n_boot=200)
    decisions = result["back_line"]
    assert decisions[A12]["2年以内"]["decision"] == MINUS
    assert decisions[A12]["そのほか"]["decision"] == PLUS
    assert result["verdict"] == "法則にする"


# --- the command ------------------------------------------------------------------------------


def test_cli_young_leaders_prints_aggregates_only(tmp_path, capsys):
    write_debut_of_127(tmp_path)
    for day in (SUMMER, date(2026, 3, 1), AUTUMN):
        write_races(tmp_path, day - timedelta(days=1))  # to fit the score-only model
        write_races(tmp_path, day)
    args = ["young-leaders", "--period", "2025-07-01:2025-07-01", "--period",
            "2026-12-01:2026-12-01", "--found", "2026-03-01:2026-03-01", "--days", "3",
            "--min-races", "1", "--boot", "20", "--data-dir", str(tmp_path)]  # fmt: skip
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "000011" not in out and "テスト" not in out and "NaN" not in out
    result = json.loads(out)
    assert [(p["from"], p["to"]) for p in result["periods"]] == [
        ("2025-07-01", "2025-07-01"), ("2026-12-01", "2026-12-01"),
    ]  # fmt: skip
    assert [p["left_out"] for p in result["periods"]] == [1, 1]
    assert result["periods"][0]["model"]["fitted_on"] == ["2025-06-30", "2025-06-30"]
    # class 125: the second year in July 2025, the third in December 2026
    assert result["back_line"][A3]["2年以内"]["lines_by_period"] == [1, 0]
    assert result["back_line"][A3]["そのほか"]["lines_by_period"] == [0, 1]
    assert result["with_found"][A3]["2年以内"]["lines"] == 2
    assert "decision" not in result["with_found"][A3]["2年以内"]


def test_cli_young_leaders_needs_races_to_learn_from(tmp_path):
    write_debut_of_127(tmp_path)
    write_races(tmp_path, SUMMER)
    args = ["young-leaders", "--period", "2025-07-01:2025-07-01", "--days", "3"]
    assert cli.main([*args, "--min-races", "1", "--data-dir", str(tmp_path)]) == 1
