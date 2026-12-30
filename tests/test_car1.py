import csv
import json
from datetime import date, timedelta

import numpy as np
import pytest

from keirin import car1, cli, lines, storage, youtube

DAY = date(2026, 6, 1)


def rider(car, score, finish_pos, **fields):
    return {
        "car_no": car, "racer_id": f"{990000 + car}", "racer_name": "テスト", "class": "A1",
        "prev_class": "A1", "prefecture": "福岡", "style": "追", "score": score, "back": 0,
        "start": 0, "finish": str(finish_pos or ""), "finish_pos": finish_pos or "", "notes": "",
        **fields,
    }  # fmt: skip


def seven(**changes):
    """Cars 1..7 finishing in car order; changes: c3={"finish_pos": ""} and so on."""
    return [rider(c, 90 - c, c) | changes.get(f"c{c}", {}) for c in range(1, 8)]


def write_day(data_dir, day, races, slots=None, formations=None):
    """races: {(venue, race_no): (race_class, [riders])}; formations: {key: {car: (line, pos)}}"""
    keys = {"date": day.isoformat()}
    tables = {
        "meetings": [
            keys | {"venue_code": v, "title": "杯", "time_slot": (slots or {}).get(v, "day")}
            for v in sorted({v for v, _ in races})
        ],
        "races": [
            keys | {"venue_code": v, "race_no": n, "race_class": c, "entries": len(rows)}
            for (v, n), (c, rows) in races.items()
        ],
        "entries": [
            keys | {"venue_code": v, "race_no": n} | r
            for (v, n), (_, rows) in races.items()
            for r in rows
        ],
    }
    storage.write_tables(data_dir, day, tables)
    if formations:
        path = storage.table_path(data_dir, "lines", day)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=lines.COLUMNS)
            writer.writeheader()
            for (v, n), cars in formations.items():
                for car, (line, pos) in cars.items():
                    place = {"car_no": car, "line_no": line, "line_pos": pos}
                    writer.writerow(keys | {"venue_code": v, "race_no": n} | place)


def load(tmp_path, days=1):
    return car1.load_races(tmp_path, DAY, DAY + timedelta(days=days))


def simulate(races, *, car1_effect=0.0, home_effect=0.0, home_in_car1=0.1, seed=0):
    """7-car races whose winner follows a conditional logit; home riders gather in car 1."""
    rng = np.random.default_rng(seed)
    n = races
    car = np.tile(np.arange(1, 8), (n, 1))
    score = 90 + rng.normal(0, 3, (n, 7))
    home = rng.random((n, 7)) < 0.05
    home[:, 0] = rng.random(n) < home_in_car1
    size = rng.integers(1, 4, (n, 7))
    utility = 0.25 * score + home_effect * home + car1_effect * (car == 1)
    order = np.argsort(-(utility + rng.gumbel(size=(n, 7))), axis=1)
    place = np.empty((n, 7), int)
    np.put_along_axis(place, order, np.arange(1, 8), axis=1)
    return car1.Races(
        day=DAY.toordinal() + np.arange(n) * 100 // n,
        group=rng.choice(["A", "A3", "S"], n),
        kind=rng.choice(["heat", "semi", "final", "pick", "other"], n),
        cars=np.full(n, 7),
        has_lines=np.arange(n) % 2 == 0,
        active=np.ones((n, 7), bool),
        car=car,
        score=score,
        home=home,
        style=rng.choice(["逃", "両", "追"], (n, 7)),
        back=rng.integers(0, 10, (n, 7)).astype(float),
        start=rng.integers(0, 10, (n, 7)).astype(float),
        same_region=rng.integers(1, 4, (n, 7)),
        changed=rng.random((n, 7)) < 0.2,
        rider=rng.integers(0, 200, (n, 7)),
        place=place,
        line_pos=np.minimum(size, rng.integers(1, 4, (n, 7))),
        line_size=size,
    )


# --- loading ----------------------------------------------------------------------------


def test_every_venue_has_a_prefecture_spelled_like_the_regions():
    assert set(lines.VENUE_PREFECTURE) == set(youtube.CHANNELS)
    assert set(lines.VENUE_PREFECTURE.values()) <= set(lines.REGIONS)


def test_load_reads_the_card(tmp_path):
    rows = seven(
        c1={"prefecture": "北海道", "style": "逃", "back": 4, "start": 3},
        c2={"prefecture": "青森", "prev_class": "S2"},
        c7={"finish_pos": "", "notes": "落車棄権"},
    )
    formation = {("11", 1): {1: (1, 1), 2: (1, 2), 3: (2, 1)}}
    write_day(tmp_path, DAY, {("11", 1): ("Ａ級チ準決", rows)}, formations=formation)
    r = load(tmp_path)
    assert len(r) == 1
    assert r.group.tolist() == ["A3"] and r.kind.tolist() == ["semi"] and r.cars.tolist() == [7]
    assert r.active[0].sum() == 7
    assert r.car[0, :7].tolist() == [1, 2, 3, 4, 5, 6, 7]
    assert r.home[0, :7].tolist() == [True] + [False] * 6
    assert r.same_region[0, :7].tolist() == [2, 2, 5, 5, 5, 5, 5]
    assert r.changed[0, :7].tolist() == [False, True] + [False] * 5
    assert r.place[0, :7].tolist() == [1, 2, 3, 4, 5, 6, 0]
    assert r.back[0, 0] == 4 and r.start[0, 0] == 3
    assert r.has_lines[0]
    assert r.line_pos[0, :4].tolist() == [1, 2, 1, 1]  # not in the formation: alone
    assert r.line_size[0, :4].tolist() == [2, 2, 1, 1]


def test_load_leaves_out_what_the_design_excludes(tmp_path):
    ok = ("Ａ級予選", seven())
    unplaced = seven(**{f"c{c}": {"finish_pos": ""} for c in range(3, 8)})
    write_day(
        tmp_path,
        DAY,
        {
            ("11", 1): ok,
            ("12", 1): ok,  # midnight
            ("11", 2): ("Ａ級予選", seven(c2={"score": ""})),
            ("11", 3): ("Ａ級予選", unplaced),
            ("11", 4): ("Ａ級予選", seven()[:5]),  # neither 7 nor 9 cars
        },
        slots={"12": "midnight"},
    )
    assert len(load(tmp_path)) == 1


@pytest.mark.parametrize(
    ("race_class", "kind"),
    [("Ｓ級準決勝", "semi"), ("Ａ級決勝", "final"), ("Ａ級特予選", "heat"), ("Ａ級初特選", "pick"),
     ("Ｓ級選抜", "pick"), ("Ａ級一般", "other")],
)  # fmt: skip
def test_kind_of(race_class, kind):
    assert car1.kind_of(race_class) == kind


def test_top_scorer_ignores_the_scratched_and_needs_one_top(tmp_path):
    scratched = seven(c1={"finish_pos": "", "notes": "欠場"})
    tied = seven(c2={"score": 89})
    write_day(tmp_path, DAY, {("11", 1): ("Ａ級予選", scratched), ("11", 2): ("Ａ級予選", tied)})
    r = load(tmp_path)
    races, top = car1.top_scorers(r)
    assert len(races) == 1
    assert races.car[0, top[0]] == 2


# --- the effect -------------------------------------------------------------------------


def test_home_riders_gathered_in_car1_do_not_pass_for_an_effect():
    r = simulate(40000, home_effect=1.5, home_in_car1=0.4, seed=1)
    raw = car1.top_effect(r, level="raw", n_boot=200)
    card = car1.top_effect(r, level="card", n_boot=200)
    assert raw["effect"] > 0.05 and raw["ci95"][0] > 0.03
    assert abs(card["effect"]) < 0.015 and card["ci95"][0] < 0 < card["ci95"][1]
    assert card["expected_gap"] == pytest.approx(raw["effect"], abs=0.015)
    everyone = car1.field_effect(r, level="card", n_boot=200)
    assert abs(everyone["effect"]) < 0.008


def test_no_lines_at_all_leaves_an_effect_on_hold():
    r = simulate(500, seed=8)
    none = r.take(~r.has_lines)
    assert car1.top_effect(none, level="lines", n_boot=20) == {"races": 0, "car1_races": 0}
    assert car1.field_effect(none, level="lines", n_boot=20) == {"races": 0}
    main = {"ci95": [0.02, 0.05], "first_half": 0.03, "second_half": 0.04}
    assert car1.decide_with_lines(main, {"races": 0}, 0.03) == "保留"
    assert car1.decide_with_lines({"races": 0}, {"races": 0}, 0.03) == "保留"


def test_a_real_effect_is_found_in_the_right_size():
    r = simulate(40000, car1_effect=0.4, home_effect=1.0, home_in_car1=0.3, seed=2)
    truth = simulate(150000, car1_effect=0.4, seed=3)  # car 1 is random with respect to scores
    races, top = car1.top_scorers(truth)
    rows = np.arange(len(races))
    won, first = races.place[rows, top] == 1, races.car[rows, top] == 1
    expected = won[first].mean() - won[~first].mean()
    card = car1.top_effect(r, level="card", n_boot=200)
    assert card["effect"] == pytest.approx(expected, abs=0.02)
    assert card["ci95"][0] > 0
    assert card["first_half"] > 0 and card["second_half"] > 0
    assert car1.field_effect(r, level="card", n_boot=200)["ci95"][0] > 0.03
    within = car1.within_rider(r, n_boot=200)
    assert within["ci95"][0] > 0.02


def test_raw_level_is_the_plain_difference():
    r = simulate(3000, car1_effect=0.3, seed=4)
    races, top = car1.top_scorers(r)
    rows = np.arange(len(races))
    won, first = races.place[rows, top] == 1, races.car[rows, top] == 1
    raw = car1.top_effect(r, level="raw", n_boot=20)
    assert raw["effect"] == pytest.approx(won[first].mean() - won[~first].mean(), abs=1e-4)
    assert raw["car1_races"] == first.sum() and raw["races"] == len(races)


@pytest.mark.parametrize("kind", ["top", "field"])
def test_one_step_bootstrap_matches_a_full_refit(kind):
    r = simulate(4000, car1_effect=0.3, home_effect=0.5, seed=5)
    model = car1.top_model(r, "card") if kind == "top" else car1.field_model(r, "card")
    beta = car1.solve(model)
    rng = np.random.default_rng(0)
    picks = [rng.integers(0, model.races, model.races) for _ in range(5)]
    weights = np.array([np.bincount(p, minlength=model.races) for p in picks], float)
    quick = car1.resampled_effects(model, beta, weights)
    full = []
    for pick in picks:
        again = model.take(pick)
        full.append(again.effect(car1.solve(again)[None], np.ones((1, again.races)))[0])
    spread = np.std(full)
    assert np.abs(quick - np.array(full)).max() < 0.05 * spread + 2e-4


def test_lines_level_uses_only_races_with_lines():
    r = simulate(2000, seed=6)
    assert car1.top_effect(r, level="lines", n_boot=20)["races"] == 1000


@pytest.mark.parametrize(
    ("ci", "lines_ci", "decision"),
    [((-0.01, 0.01), (0.001, 0.02), "実質的な差なし"), ((0.02, 0.04), (0.01, 0.05), "正の効果"),
     ((0.02, 0.04), (-0.01, 0.05), "保留"), ((-0.04, -0.02), (0.01, 0.03), "保留"),
     ((-0.01, 0.04), (0.01, 0.03), "保留")],
)  # fmt: skip
def test_an_effect_must_hold_with_the_lines(ci, lines_ci, decision):
    middle = sum(ci) / 2
    main = {"ci95": list(ci), "first_half": middle, "second_half": middle}
    assert car1.decide_with_lines(main, {"ci95": list(lines_ci)}, 0.03) == decision


# --- the command ------------------------------------------------------------------------


def test_cli_car1_prints_aggregates_only(tmp_path, capsys):
    rng = np.random.default_rng(7)
    for i in range(40):
        races, formations = {}, {}
        for n in range(1, 9):
            size = 9 if n == 8 else 7
            order = rng.permutation(size) + 1
            scores = 80 + rng.permutation(size) + rng.random(size).round(2)
            name = "Ｌ級ガ予" if n == 7 else ("Ａ級予選", "Ｓ級決勝", "Ａ級チ予選")[n % 3]
            races[("11", n)] = (
                name,
                [rider(c, scores[c - 1], int(order[c - 1])) for c in range(1, size + 1)],
            )
            if name[0] != "Ｌ":
                formations[("11", n)] = {c: ((c + 1) // 2, 2 - c % 2) for c in range(1, size + 1)}
        write_day(tmp_path, DAY + timedelta(days=i), races, formations=formations)
    last = (DAY + timedelta(days=39)).isoformat()
    argv = ["car1", "--date", DAY.isoformat(), "--to", last, "--data-dir", str(tmp_path)]
    assert cli.main([*argv, "--boot", "20"]) == 0
    text = capsys.readouterr().out
    result = json.loads(text)
    assert result["primary"]["card"]["races"] == 40 * 6
    assert {"decision", "practical", "card", "lines"} <= set(result["primary"])
    assert {"decision", "practical", "card", "lines"} <= set(result["secondary"])
    assert {
        "raw", "score", "unseen", "top3", "by_group", "by_car", "within_rider", "nine_cars",
        "girls",
    } <= set(result["reference"])  # fmt: skip
    assert "99000" not in text and "テスト" not in text
