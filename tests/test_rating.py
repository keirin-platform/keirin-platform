from datetime import date, timedelta

import numpy as np
import pytest
from test_score import write_entries

from keirin import rating
from keirin.rating import RaceOrder, fit, load_orders, monday, weekly

AS_OF = date(2026, 6, 1)


def simulate(strengths: dict[str, float], races: int, field: int, seed: int = 0):
    """Plackett–Luce samples: each place drawn among the remaining riders ∝ exp(strength)."""
    rng = np.random.default_rng(seed)
    ids = list(strengths)
    orders = []
    for k in range(races):
        riders = list(rng.choice(ids, size=field, replace=False))
        finish = []
        while riders:
            w = np.exp([strengths[r] for r in riders])
            pick = rng.choice(len(riders), p=w / w.sum())
            finish.append(riders.pop(pick))
        day = AS_OF - timedelta(days=1 + k % 60)
        orders.append(RaceOrder(day, tuple(finish), tuple("S" for _ in finish)))
    return orders


def test_recovers_strength_order():
    truth = {f"r{i}": s for i, s in enumerate([1.5, 1.0, 0.6, 0.3, 0.0, -0.3, -0.7, -1.2, -1.5])}
    ratings = fit(simulate(truth, races=800, field=7), AS_OF, half_life=1e9)
    fitted = [ratings.theta[r] for r in truth]
    assert np.corrcoef(fitted, list(truth.values()))[0, 1] > 0.97
    assert max(ratings.theta, key=ratings.theta.get) == "r0"
    assert min(ratings.theta, key=ratings.theta.get) == "r8"


def test_beating_strong_riders_counts_more():
    # X and Y both win 1 of their 2 races, but X's opponent is much stronger.
    orders = [RaceOrder(AS_OF - timedelta(days=1), ("STRONG", "WEAK"), ("S", "S"))] * 30
    orders += [
        RaceOrder(AS_OF - timedelta(days=2), ("X", "STRONG"), ("S", "S")),
        RaceOrder(AS_OF - timedelta(days=2), ("STRONG", "X"), ("S", "S")),
        RaceOrder(AS_OF - timedelta(days=2), ("Y", "WEAK"), ("S", "S")),
        RaceOrder(AS_OF - timedelta(days=2), ("WEAK", "Y"), ("S", "S")),
    ]
    ratings = fit(orders, AS_OF)
    assert ratings.theta["X"] > ratings.theta["Y"]


def test_recent_races_weigh_more():
    old = [RaceOrder(AS_OF - timedelta(days=300), ("A", "B"), ("S", "S"))] * 20
    recent = [RaceOrder(AS_OF - timedelta(days=5), ("B", "A"), ("S", "S"))] * 10
    short = fit(old + recent, AS_OF, half_life=30)
    assert short.theta["B"] > short.theta["A"]
    flat = fit(old + recent, AS_OF, half_life=1e9)
    assert flat.theta["A"] > flat.theta["B"]  # 20 wins vs 10 when age does not matter
    assert short.weight["A"] == pytest.approx(20 * 0.5**10 + 10 * 0.5 ** (5 / 30))


def test_races_on_or_after_as_of_are_ignored():
    orders = [
        RaceOrder(AS_OF - timedelta(days=1), ("A", "B"), ("S", "S")),
        RaceOrder(AS_OF, ("C", "A"), ("S", "S")),
    ]
    ratings = fit(orders, AS_OF)
    assert set(ratings.theta) == {"A", "B"}
    assert fit([], AS_OF).theta == {}


def test_calibration_maps_theta_to_score_per_pool():
    ratings = rating.Ratings(
        AS_OF,
        theta={f"m{i}": i / 10 for i in range(12)} | {f"l{i}": i / 10 for i in range(12)},
        weight={f"{p}{i}": 10.0 for p in "ml" for i in range(12)},
        tier={f"m{i}": "S" for i in range(12)} | {f"l{i}": "L" for i in range(12)},
    )
    reference = {f"m{i}": 90 + 20 * (i / 10) for i in range(12)} | {
        f"l{i}": 50 + 5 * (i / 10) for i in range(12)
    }
    maps = ratings.calibration(reference)
    assert maps["men"] == pytest.approx((90.0, 20.0))
    assert maps["L"] == pytest.approx((50.0, 5.0))
    assert ratings.score_equivalent("m5", maps) == pytest.approx(100.0)
    assert ratings.score_equivalent("unknown", maps) is None


def test_load_orders_from_tables(tmp_path):
    write_entries(
        tmp_path,
        date(2026, 5, 1),
        [
            {"racer_id": "B", "car_no": 1, "class": "S2", "finish_pos": 2},
            {"racer_id": "A", "car_no": 2, "class": "S1", "finish_pos": 1},
            {"racer_id": "C", "car_no": 3, "class": "S2", "finish_pos": ""},  # 失格
            {"racer_id": "D", "car_no": 1, "class": "A1", "finish_pos": 1, "race_no": 2},
        ],
    )
    orders = load_orders(tmp_path)
    assert orders == [RaceOrder(date(2026, 5, 1), ("A", "B"), ("S", "S"))]  # race 2: 1 rider


def test_the_last_picks_can_be_left_out():
    # Same first three, but the riders behind them finish in the opposite order.
    day = AS_OF - timedelta(days=1)
    orders = [RaceOrder(day, tuple("ABCDE"), ("S",) * 5)] * 3 + [
        RaceOrder(day, tuple("ABCED"), ("S",) * 5)
    ]
    top3 = fit(orders, AS_OF, places=3).theta
    assert top3["D"] == pytest.approx(top3["E"], abs=1e-4)
    assert top3["A"] > top3["B"] > top3["C"] > top3["D"]
    assert fit(orders, AS_OF, places=None).theta["D"] > top3["D"] + 0.01


def test_a_dead_heat_is_a_draw(tmp_path):
    rows = [
        {"racer_id": "A", "car_no": 1, "class": "S1", "finish_pos": 1},
        {"racer_id": "B", "car_no": 2, "class": "S1", "finish_pos": 1},
        {"racer_id": "C", "car_no": 3, "class": "S1", "finish_pos": 3},
        {"racer_id": "D", "car_no": 4, "class": "S1", "finish_pos": 3},
    ]
    write_entries(tmp_path, date(2026, 5, 1), rows)
    orders = load_orders(tmp_path)
    assert orders[0].tied == (False, True, False, True)
    theta = fit(orders, AS_OF).theta
    assert theta["A"] == pytest.approx(theta["B"], abs=1e-4)
    assert theta["C"] == pytest.approx(theta["D"], abs=1e-4)
    assert theta["A"] > theta["C"]


def test_fit_finds_the_maximum_of_the_posterior():
    truth = {f"r{i}": 0.3 * i for i in range(8)}
    orders = simulate(truth, races=60, field=5)
    fitted = fit(orders, AS_OF, half_life=90.0, prior=(3.0, 2.0))

    def log_posterior(theta):
        total = sum(2.0 * v - 2.0 * np.exp(v) for v in theta.values())
        for o in orders:
            w = 0.5 ** ((AS_OF - o.date).days / 90.0)
            for k in range(len(o.order) - 1):
                field = sum(np.exp(theta[r]) for r in o.order[k:])
                total += w * (theta[o.order[k]] - np.log(field))
        return total

    best = log_posterior(fitted.theta)
    for r in truth:
        for step in (-0.02, 0.02):
            assert log_posterior(fitted.theta | {r: fitted.theta[r] + step}) < best


def test_a_table_of_orders_gives_the_same_fit():
    orders = simulate({f"r{i}": 0.2 * i for i in range(9)}, races=50, field=7)
    a, b = fit(orders, AS_OF), fit(rating.order_table(orders), AS_OF, init={"r0": 1.0})
    assert a.theta == pytest.approx(b.theta, abs=1e-3)
    assert a.weight == pytest.approx(b.weight)


def test_monday():
    assert monday(date(2026, 9, 7)) == date(2026, 9, 7)
    assert monday(date(2026, 9, 13)) == date(2026, 9, 7)


def test_weekly_reads_only_the_races_before_each_monday(tmp_path):
    day = date(2026, 9, 1)  # a Tuesday
    for k in range(20):  # rider 1 wins until 9/13, rider 2 from 9/14 on
        later = day + timedelta(days=k) >= date(2026, 9, 14)
        write_entries(tmp_path, day + timedelta(days=k), [
            {"racer_id": "000001", "race_no": 1, "finish_pos": 2 if later else 1, "class": "A1"},
            {"racer_id": "000002", "race_no": 1, "finish_pos": 1 if later else 2, "class": "A1"},
        ])  # fmt: skip
    out = weekly(tmp_path, date(2026, 9, 9), date(2026, 9, 21))
    assert list(out) == [date(2026, 9, 7), date(2026, 9, 14), date(2026, 9, 21)]
    orders = load_orders(tmp_path)
    for as_of, theta in out.items():
        alone = fit([o for o in orders if o.date < as_of], as_of).theta
        assert theta == pytest.approx(alone, abs=0.02)  # it stops early, see `weekly`
    lead = [t["000001"] - t["000002"] for t in out.values()]
    assert lead[1] > lead[0] > 0 and lead[2] < lead[1]


def test_weekly_reads_no_race_older_than_the_history(tmp_path, monkeypatch):
    monkeypatch.setattr(rating, "HISTORY_DAYS", 30)
    for day in (date(2026, 7, 1), date(2026, 9, 1)):
        write_entries(tmp_path, day, [
            {"racer_id": f"{day.month:06d}", "race_no": 1, "finish_pos": 1, "class": "A1"},
            {"racer_id": "000002", "race_no": 1, "finish_pos": 2, "class": "A1"},
        ])  # fmt: skip
    [theta] = weekly(tmp_path, date(2026, 9, 7), date(2026, 9, 8)).values()
    assert set(theta) == {"000009", "000002"}
