import json
from datetime import date, timedelta

import numpy as np
import pytest

from keirin import cli, storage, weather

DAY = date(2026, 6, 1)


def rider(car, score, finish_pos, **fields):
    return {
        "car_no": car, "racer_id": f"{990000 + car}", "racer_name": "テスト", "class": "A1",
        "style": "追", "score": score, "finish": str(finish_pos or ""),
        "finish_pos": finish_pos or "", "kimarite": "差し" if finish_pos == 1 else "", "notes": "",
        **fields,
    }  # fmt: skip


def seven(**changes):
    """Cars 1..7 finishing in car order; changes: c3={"finish_pos": ""} and so on."""
    return [rider(c, 90 - c, c) | changes.get(f"c{c}", {}) for c in range(1, 8)]


def write_day(data_dir, day, races, titles=None):
    """races: {(venue, race_no): (race_class, weather, wind, [riders])}"""
    keys = {"date": day.isoformat()}
    storage.write_tables(
        data_dir,
        day,
        {
            "meetings": [
                keys | {"venue_code": v, "title": (titles or {}).get(v, "杯"), "time_slot": "day"}
                for v in sorted({v for v, _ in races})
            ],
            "races": [
                keys | {"venue_code": v, "race_no": n, "race_class": c, "weather": w,
                        "wind_speed": s, "start_time": "10:45", "entries": len(rows)}
                for (v, n), (c, w, s, rows) in races.items()
            ],
            "entries": [
                keys | {"venue_code": v, "race_no": n} | r
                for (v, n), (_, _, _, rows) in races.items()
                for r in rows
            ],
        },
    )  # fmt: skip


def load(tmp_path, days=1):
    return weather.load_starts(tmp_path, DAY, DAY + timedelta(days=days))


# --- loading ----------------------------------------------------------------------------


def test_load_reads_the_weather_the_places_and_the_winning_move(tmp_path):
    riders = seven(c1={"kimarite": "逃げ"}, c7={"finish_pos": "", "notes": "落車棄権"})
    write_day(tmp_path, DAY, {("11", 1): ("Ａ級予選", "雨", 3.0, riders)})
    s = load(tmp_path)
    assert len(s) == 7
    assert s.rain.all() and s.strong_wind.all() and not s.snow.any()
    assert s.group.tolist() == ["A"] * 7 and s.field.tolist() == [7] * 7
    assert s.rank.tolist() == [1, 2, 3, 4, 5, 6, 7]
    assert s.place.tolist() == [1, 2, 3, 4, 5, 6, 7]  # no place counts as last
    assert s.placed.tolist() == [True] * 6 + [False]
    assert s.winner_move.tolist() == ["逃げ"] * 7


def test_load_reads_the_programme(tmp_path):
    names = {1: "Ａ級チ予選", 2: "Ａ級予選", 3: "Ｓ級予選", 4: "Ｌ級ガ予"}
    write_day(tmp_path, DAY, {("11", n): (c, "晴", 0.0, seven()) for n, c in names.items()})
    s = load(tmp_path)
    assert s.programme[::7].tolist() == ["A3", "A", "S", "L"]
    assert s.group[::7].tolist() == ["A", "A", "S", "L"]
    assert set(s.time_slot) == {"day"} and set(s.hour) == {10}


def test_load_leaves_out_what_the_design_excludes(tmp_path):
    ok = ("Ａ級予選", "晴", 0.0, seven())
    no_score = seven(c2={"score": ""})
    unfinished = seven(**{f"c{c}": {"finish_pos": ""} for c in range(3, 8)})
    write_day(
        tmp_path,
        DAY,
        {
            ("11", 1): ok,
            ("22", 1): ok,  # indoor
            ("81", 1): ok,  # indoor
            ("11", 2): ("Ａ級予選", "", "", seven()),  # cancelled: no weather
            ("11", 3): ("Ａ級予選", "晴", 0.0, no_score),
            ("11", 4): ("Ａ級予選", "晴", 0.0, unfinished),  # fewer than three placed
            ("11", 5): ("Ａ級予選", "晴", 0.0, seven()[:4]),
        },
    )
    s = load(tmp_path)
    assert len(s) == 7 and s.race.tolist() == [0] * 7


def test_load_leaves_scratched_riders_out_of_the_field_and_the_ranks(tmp_path):
    riders = seven(c1={"finish_pos": "", "notes": "欠場"})
    write_day(tmp_path, DAY, {("11", 1): ("Ａ級予選", "晴", 0.0, riders)})
    s = load(tmp_path)
    assert s.field.tolist() == [6] * 6 and s.rank.tolist() == [1, 2, 3, 4, 5, 6]


def test_load_groups_days_into_meetings(tmp_path):
    race = ("Ａ級予選", "晴", 0.0, seven())
    for i, title in enumerate(["杯", "杯", "賞"]):
        write_day(tmp_path, DAY + timedelta(days=i), {("11", 1): race}, {"11": title})
    write_day(tmp_path, DAY + timedelta(days=5), {("11", 1): race}, {"11": "賞"})
    s = load(tmp_path, days=6)
    assert s.meeting[::7].tolist() == [0, 0, 1, 2]
    assert s.meeting_day[::7].tolist() == [0, 1, 0, 0]


# --- synthetic data ---------------------------------------------------------------------


def simulated(rider_sd=0.0, style_effect=0.0, seed=0, riders=150):
    """Three-day meetings at four venues for three years; rain falls on whole days."""
    rng = np.random.default_rng(seed)
    effect = rng.normal(0, rider_sd, riders)
    style = np.array(["逃", "追"])[np.arange(riders) % 2]
    effect = effect + np.where(style == "逃", style_effect, 0.0)
    cols = {k: [] for k in ("day", "venue", "meeting", "meeting_day", "slot", "race", "rider")}
    rain, meeting, race = [], 0, 0
    for week in range(156):
        for venue in range(4):
            field = rng.permutation(riders)[:28]
            for d in range(3):
                wet = rng.random() < 0.15
                order = rng.permutation(field)
                for n in range(4):
                    for r in order[n * 7 : n * 7 + 7]:
                        values = (date(2024, 1, 1).toordinal() + week * 7 + d, venue, meeting, d,
                                  n * 3, race, r)  # fmt: skip
                        for k, v in zip(cols, values, strict=True):
                            cols[k].append(v)
                        rain.append(wet)
                    race += 1
            meeting += 1
    a = {k: np.array(v) for k, v in cols.items()}
    n = len(rain)
    rain = np.array(rain)
    residual = rng.normal(0, 1.85, n) + rain * effect[a["rider"]]
    return weather.Starts(
        **a, group=np.full(n, "A"), field=np.full(n, 7), rank=np.ones(n, int),
        style=style[a["rider"]], place=np.full(n, 4.0), placed=np.ones(n, bool), rain=rain,
        snow=np.zeros(n, bool), wind=np.zeros(n), winner_move=np.full(n, "差し"),
        programme=np.full(n, "A"), time_slot=np.full(n, "day"), hour=np.full(n, 10),
    ), residual  # fmt: skip


def test_shuffles_exchange_whole_meetings_of_the_same_venue_season_and_length():
    s, _ = simulated()
    keys = weather.meeting_strata(s)
    shuffles = list(weather.shuffles(keys, 5, np.random.default_rng(0)))
    assert len(shuffles) == 5
    for p in shuffles:
        assert sorted(p) == list(range(len(keys)))
        assert all(keys[i] == keys[j] for i, j in enumerate(p))
        assert (p != np.arange(len(keys))).mean() > 0.8


def test_rider_test_finds_individual_differences():
    s, residual = simulated(rider_sd=0.6)
    t = weather.rider_test(s, residual, s.rain, n_perm=200)
    assert t["p"] < 0.01
    assert t["sd"] == pytest.approx(0.6, abs=0.15)
    assert t["sd_upper"] > 0.6 - 0.1


def test_rider_test_without_differences_bounds_them():
    s, residual = simulated(rider_sd=0.0, style_effect=0.0)
    t = weather.rider_test(s, residual, s.rain, n_perm=200)
    assert t["p"] > 0.05
    assert t["sd"] < 0.2 and t["sd_upper"] < 0.45


def test_an_effect_common_to_everyone_is_not_an_individual_difference():
    s, residual = simulated()
    common = weather.rider_test(s, residual + s.rain * 1.0, s.rain, n_perm=200)
    assert common["p"] > 0.05
    assert common["mean_difference"] == pytest.approx(1.0, abs=0.1)


def test_groups_take_out_what_the_style_explains():
    s, residual = simulated(style_effect=1.0)
    assert weather.rider_test(s, residual, s.rain, n_perm=200)["p"] < 0.01
    by_style = weather.rider_test(s, residual, s.rain, n_perm=200, by_style=True)
    assert by_style["p"] > 0.05


def test_rider_test_ignores_riders_with_few_starts():
    s, residual = simulated()
    keep = np.isin(s.rider, [0, 1, 2])
    few = np.zeros(len(s), bool)
    few[np.flatnonzero(s.rain & (s.rider == 0))[:4]] = True  # four wet starts: not enough
    rain = np.where(s.rider == 0, few, s.rain)
    t = weather.rider_test(s.take(keep), residual[keep], rain[keep], n_perm=20)
    assert t["riders"] == 2


@pytest.mark.parametrize(
    ("upper", "ps", "expected"),
    [
        (0.15, (0.001, 0.001, 0.001), "実質的な個人差なし"),  # looked at first
        (0.30, (0.001, 0.01, 0.04), "個人差あり"),
        (0.30, (0.001, 0.01, 0.20), "保留"),
        (0.30, (0.50, 0.50, 0.50), "保留"),
    ],
)
def test_decide_individual(upper, ps, expected):
    assert weather.decide_individual(upper, ps) == expected


def test_individual_summary_allows_riders_who_appear_in_one_half_only():
    s, _ = simulated(rider_sd=0.6)
    first = s.day <= np.median(s.day)
    keep = ~(first & (s.rider >= 140))  # the last riders start in the second half
    s, first = s.take(keep), first[keep]
    result = weather.individual_summary(s, s.rain, first, n_perm=20)
    assert result["split_half"]["riders"] <= 140
    assert result["first_half"]["riders"] < result["second_half"]["riders"]


def test_the_test_statistic_matches_a_direct_calculation():
    """The sparse matrices must give what a plain loop over the riders gives."""
    s, residual = simulated(rider_sd=0.6, riders=60)
    t = weather.rider_test(s, residual, s.rain, n_perm=20, columns=True)
    diff, used = t["columns"]
    for r in range(60):
        wet, dry = (residual[(s.rider == r) & k] for k in (s.rain, ~s.rain))
        assert used[r, 0] == (len(wet) >= 5 and len(dry) >= 5)
        if used[r, 0]:
            assert diff[r, 0] == pytest.approx(wet.mean() - dry.mean(), abs=1e-4)


# --- averages ---------------------------------------------------------------------------


def test_adjusted_difference_compares_within_a_stratum():
    """The windy venue has fewer 逃げ wins; the wind itself changes nothing."""
    rng = np.random.default_rng(1)
    meeting = np.repeat(np.arange(600), 20)
    venue = meeting % 2
    z = rng.random(len(meeting)) < np.where(venue == 1, 0.5, 0.05)
    y = (rng.random(len(meeting)) < np.where(venue == 1, 0.1, 0.4)).astype(float)
    first = meeting < 300
    assert y[z].mean() - y[~z].mean() < -0.1
    d = weather.adjusted_difference(y, z, venue, meeting, first, n_boot=300)
    assert d["ci95"][0] < 0 < d["ci95"][1] and abs(d["difference"]) < 0.03


def test_adjusted_difference_finds_an_effect():
    rng = np.random.default_rng(2)
    meeting = np.repeat(np.arange(600), 20)
    z = rng.random(len(meeting)) < 0.2
    y = (rng.random(len(meeting)) < 0.3 + 0.1 * z).astype(float)
    d = weather.adjusted_difference(y, z, meeting % 3, meeting, meeting < 300, n_boot=300)
    assert d["difference"] == pytest.approx(0.1, abs=0.03) and d["ci95"][0] > 0
    assert d["first_half"] > 0 and d["second_half"] > 0
    assert d["cases"] == int(z.sum())


def test_the_bootstrap_resamples_meetings():
    """Outcomes that repeat within a meeting must widen the interval."""
    rng = np.random.default_rng(3)
    meeting = np.repeat(np.arange(200), 30)
    z = np.repeat(rng.random(200) < 0.3, 30)
    y = np.repeat((rng.random(200) < 0.3).astype(float), 30)
    zero = np.zeros(len(y), int)
    clustered = weather.adjusted_difference(y, z, zero, meeting, meeting < 100, n_boot=300)
    single = weather.adjusted_difference(y, z, zero, np.arange(len(y)), meeting < 100, n_boot=300)
    width = [d["ci95"][1] - d["ci95"][0] for d in (clustered, single)]
    assert width[0] > 3 * width[1]


# --- the command ------------------------------------------------------------------------


def test_cli_weather_prints_aggregates_only(tmp_path, capsys):
    rng = np.random.default_rng(5)
    for i in range(24):
        day = DAY + timedelta(days=i)
        races = {}
        for venue in ("11", "12"):
            for n in range(1, 4):
                order = rng.permutation(7) + 1
                rows = [rider(c, 90 - c, int(order[c - 1])) for c in range(1, 8)]
                sky = "雨" if (i + int(venue)) % 3 == 0 else "晴"
                races[(venue, n)] = ("Ａ級予選", sky, float(rng.integers(0, 5)), rows)
        write_day(tmp_path, day, races, {"11": f"杯{i // 3}", "12": f"杯{i // 3}"})
    last = (DAY + timedelta(days=23)).isoformat()
    argv = ["weather", "--date", DAY.isoformat(), "--to", last, "--data-dir", str(tmp_path)]
    assert cli.main([*argv, "--boot", "20"]) == 0
    text = capsys.readouterr().out
    result = json.loads(text)
    assert set(result["individual"]) == {"rain", "strong_wind"}
    assert set(result["averages"]["decisions"]) == {
        "rain_nige_win", "rain_top_scorer_win", "strong_wind_nige_win",
        "strong_wind_top_scorer_win",
    }  # fmt: skip
    checks = result["averages"]["reference"]["strong_wind_nige_win"]
    assert {"same_programme_and_hour", "same_meeting"} <= set(checks)
    assert set(result["individual"]["rain"]["reference"]) == {
        "within_class_and_style", "top3", "without_unplaced", "without_snow",
    }  # fmt: skip
    assert result["counts"]["races"] == 24 * 6
    assert "99000" not in text and "テスト" not in text
