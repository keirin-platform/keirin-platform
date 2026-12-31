import json
from datetime import date, timedelta

import numpy as np
import pytest
from test_predict import full_card, write_day

from keirin import front, predict
from keirin.front import Field, Run

TRUTH = np.array(
    [0, -1.0, -1.5, -2.0, -2.0, -2.0, -2.0, 0, -0.5, -1.0, -2.0, -2.0, -2.0, -2.0, -2.0, -1.0, 1.5]
)


def window_start(day: date) -> date:
    at = day.year * 12 + day.month - 4
    return date(at // 12, at % 12 + 1, 1)


def simulate(days=600, riders=60, seed=0):
    """Meetings of one day, one every fifth day for each rider; one rider of a race takes the S
    by TRUTH. A card counts the S of this month and the three before."""
    rng = np.random.default_rng(seed)
    likes = rng.integers(0, 5, riders)  # S from before the first day
    taken = {r: [date(2024, 12, 1)] * int(likes[r]) for r in range(riders)}
    fields = []
    for d in range(days):
        day = date(2025, 1, 1) + timedelta(days=d)
        group = np.array([r for r in range(riders) if r % 5 == d % 5])
        who = rng.permutation(group)[: 7 if d % 3 else 9]
        counts = [sum(window_start(day) <= t < day for t in taken[r]) for r in who]
        runs = tuple(
            Run(f"r{r}", c + 1, float(s)) for c, (r, s) in enumerate(zip(who, counts, strict=True))
        )
        fields.append(Field(day, f"v{d}", runs))
        p = front.chances(front.Starts(fields[-1:]), TRUTH)[0][: len(who)]
        taken[int(rng.choice(who, p=p))].append(day)
    return front.Starts(fields)


@pytest.fixture(scope="module")
def simulated():
    return simulate()


def test_chances_and_rule_agree_with_the_prediction():
    rng = np.random.default_rng(1)
    fields = []
    for size in (7, 9, 8, 5):
        for _ in range(20):
            cars = sorted(rng.choice(np.arange(1, size + 1), size=size - 1, replace=False))
            runs = tuple(Run("x", int(c), float(rng.integers(0, 9))) for c in cars)
            fields.append(Field(date(2026, 1, 1), "11", runs))
    starts = front.Starts(fields)
    p, named = front.chances(starts, front.constants()), front.rule(starts)
    for i, race in enumerate(fields):
        cars, counts = [r.car for r in race.runs], [r.starts for r in race.runs]
        np.testing.assert_allclose(p[i, : len(cars)], predict.front_chances(cars, counts))
        assert p[i, len(cars) :].sum() == 0
        assert named[i].argmax() == predict.front_rider(cars, counts) and named[i].sum() == 1


def rides(*stays):
    """One rider: (first day, venue, races, S, B, H on the card, B taken in the meeting)."""
    out = []
    for first, venue, races, s, b, h, backs in stays:
        for k in range(races):
            run = Run("a", 1, s, b, h, back=k < backs)
            out.append(Field(first + timedelta(days=k), venue, (run,)))
    return out


def test_meetings_count_the_s_between_two_cards_of_a_month():
    fields = rides(
        (date(2026, 4, 1), "11", 3, 5, 2, 1, 1),  # 5 -> 7: two S; B 2 -> 3 as in the results
        (date(2026, 4, 10), "22", 2, 7, 3, 1, 0),  # 7 -> 7: none
        (date(2026, 4, 20), "11", 3, 7, 3, 1, 0),  # the next card is of May: unknown
        (date(2026, 5, 2), "31", 3, 4, 3, 1, 0),
    )
    meetings, seen = front.meetings_of(front.Starts(fields))
    assert seen == {"pairs": 2, "too_close": 0, "back_or_home_differ": 0, "impossible_s": 0}
    assert list(meetings.taken) == [2, 0]
    assert [date.fromordinal(d).day for d in meetings.first] == [1, 10]
    assert [date.fromordinal(d).day for d in meetings.last] == [3, 11]
    assert [sorted(row.indices // front.WIDTH) for row in meetings.races] == [[0, 1, 2], [3, 4]]


def test_meetings_leave_out_the_cards_that_cannot_be_trusted():
    def seen(*later):
        first = (date(2026, 4, 1), "11", 3, 5, 2, 1, 1)
        meetings, counts = front.meetings_of(front.Starts(rides(first, later)))
        return len(meetings), [k for k, v in counts.items() if v and k != "pairs"]

    assert seen(date(2026, 4, 7), "22", 3, 6, 3, 1, 0) == (1, [])
    assert seen(date(2026, 4, 6), "22", 3, 6, 3, 1, 0) == (0, ["too_close"])
    assert seen(date(2026, 4, 9), "22", 3, 6, 2, 1, 0) == (0, ["back_or_home_differ"])
    assert seen(date(2026, 4, 9), "22", 3, 6, 3, 2, 0) == (0, ["back_or_home_differ"])
    assert seen(date(2026, 4, 9), "22", 3, 4, 3, 1, 0) == (0, ["impossible_s"])
    assert seen(date(2026, 4, 9), "22", 3, 9, 3, 1, 0) == (0, ["impossible_s"])


def test_loss_gradient_matches_finite_differences(simulated):
    meetings = front.meetings_of(simulated)[0].take(np.arange(40))
    index, back = front._car_index(simulated), meetings.races.T.tocsr()
    w = np.random.default_rng(2).normal(scale=0.5, size=front.N_WEIGHTS)
    grad = front._loss(w, simulated, index, meetings, back)[1]
    for k in range(front.N_WEIGHTS):
        step = np.zeros(front.N_WEIGHTS)
        step[k] = 1e-5
        up, down = (front._loss(w + s, simulated, index, meetings, back)[0] for s in (step, -step))
        assert grad[k] == pytest.approx((up - down) / 2e-5, abs=1e-5)


def test_fit_recovers_the_simulated_weights():
    slopes, second = [], []
    for seed in range(4):  # the mean of a few fits: a bias would stay, the noise does not
        starts = simulate(seed=seed)
        meetings, seen = front.meetings_of(starts)
        assert seen["back_or_home_differ"] == seen["impossible_s"] == 0
        w = front.fit_front(starts, meetings)
        assert w[0] == 0 and w[7] == 0
        slopes.append(w[-1])
        second.append(w[1])
    assert np.mean(slopes) == pytest.approx(1.5, abs=0.15)
    assert np.mean(second) == pytest.approx(-1.0, abs=0.3)
    right = front.accuracy(front.chances(starts, w), meetings)
    assert right["squared_error"] < front.accuracy(front.rule(starts), meetings)["squared_error"]
    assert right["slope"] == pytest.approx(1.0, abs=0.2)
    assert right["taken_per_expected"] == pytest.approx(1.0, abs=0.1)
    assert sum(b["races"] for b in right["s_per_race"]) == meetings.races.sum()


def test_front_model_command(tmp_path, capsys):
    from keirin import cli

    for week in range(10):
        rows = [full_card(c, 80.0, c, start=week if c == 2 else 1) for c in range(1, 8)]
        rows[6]["notes"] = "(欠場)"
        girls = [full_card(c, 50.0, c, racer_id=f"9{c:05d}") for c in range(1, 8)]
        races = {("11", 1): ("Ａ級一般", rows), ("11", 2): ("Ｌ級ガ予", girls)}
        write_day(tmp_path, date(2026, 1, 1) + timedelta(days=7 * week), races)
    args = ["front-model", "--check-from", "2026-02-01", "--check-to", "2026-03-31", "--jobs", "1",
            "--data-dir", str(tmp_path)]  # fmt: skip
    assert cli.main([*args, "--to", "2026-01-31"]) == 0
    out = capsys.readouterr().out
    result = json.loads(out)
    # six riders (no girls, not the scratched one); weeks followed by another in the month:
    # 4 of January's 5, 3 of February's 4, none of March's 1
    assert result["fitted"]["meetings"] == 24 and result["check"]["meetings"] == 18
    assert result["meetings"]["pairs"] == result["meetings"]["used"] == 42
    ways = {"rule", "chance_in_use", "chance_fitted"}
    assert set(result["check"]) == {"meetings"} | ways
    assert "テスト" not in out and "000001" not in out  # aggregates only
    assert cli.main([*args[:-1], str(tmp_path / "none"), "--to", "2026-01-31"]) == 1
