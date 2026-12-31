import csv
import math
from datetime import date, timedelta

import numpy as np
import pytest

from keirin import lines, predict, storage
from keirin.predict import CARD_FEATURES, FEATURES, LINE_FEATURES, Model, Race

K = len(FEATURES)
COL = {name: i for i, name in enumerate(FEATURES)}
LN2 = math.log(2)


def params(**values: float) -> np.ndarray:
    """A parameter vector: b_<card feature>, g1_<line feature>, g23_<line feature>, t2, t3."""
    p = np.zeros(K + len(LINE_FEATURES) + 2)
    for name, value in values.items():
        kind, _, feature = name.partition("_")
        if kind == "b":
            p[CARD_FEATURES.index(feature)] = value
        elif kind == "g1":
            p[len(CARD_FEATURES) + LINE_FEATURES.index(feature)] = value
        elif kind == "g23":
            p[K + LINE_FEATURES.index(feature)] = value
        elif name == "t2":
            p[-2] = math.log(value)
        elif name == "t3":
            p[-1] = math.log(value)
    return p


def matrix(n: int, **columns: list[float]) -> np.ndarray:
    x = np.zeros((n, K))
    for name, values in columns.items():
        x[:, COL[name]] = values
    return x


# --- features --------------------------------------------------------------------------


def card(car, **fields):
    base = {
        "car_no": car, "score": None, "win_rate": None, "top2_rate": None, "top3_rate": None,
        "style": "", "back": None, "home": None, "start": None, "nige": None, "makuri": None,
        "sashi": None, "mark": None, "age": None, "prev_class": "", "prefecture": "",
        "notes": "",
    }  # fmt: skip
    return {**base, **fields}


@pytest.fixture
def plain_front(monkeypatch):
    """The chance to take the S is proportional to 1 + the S count, whatever the car."""
    monkeypatch.setattr(predict, "START_CARS", {7: (0.0,) * 7, 9: (0.0,) * 9})
    monkeypatch.setattr(predict, "START_COUNT", 1.0)


def test_group_of_race_class():
    assert [predict.group_of(c) for c in ("Ａ級一般", "Ｓ級特選", "Ｌ級ガ予", "", None)] == [
        "A", "S", "L", None, None,
    ]  # fmt: skip


def test_feature_matrix_card_features(plain_front):
    riders = [
        card(1, score=90.0, win_rate=20.0, top2_rate=40.0, top3_rate=50.0, style="逃",
             back=3, home=1, start=0, nige=2, makuri=1, sashi=0, mark=0, age=30,
             prev_class="S2"),
        card(2, score=87.0, win_rate=10.0, top2_rate=20.0, top3_rate=30.0, style="追",
             back=0, home=0, start=1, nige=0, makuri=0, sashi=1, mark=2, age=50,
             prev_class="A1"),
        card(3, style="両"),  # no card stats: imputed 3 points below the lowest score
    ]  # fmt: skip
    by_car = {
        1: {"line_no": 1, "line_pos": 1, "line_size": 2},
        2: {"line_no": 1, "line_pos": 2, "line_size": 2},
        3: {"line_no": 2, "line_pos": 1, "line_size": 1},
    }
    x = predict.feature_matrix(riders, by_car)
    log4, log2 = math.log(4), math.log(2)
    expected = [
        # score no  win  top2 top3 逃 両 back  home  start attack age  prevS adjust rating form fell
        [3.0, 0, 0.2, 0.4, 0.5, 1, 0, log4, log2, 0.0, log4, -1.0, 1, 0, 0, 0, 0,
         # 2nd 3rd+ solo 2nd*head 3rd*head head_size head_chaser
         0, 0, 0, 0.0, 0.0, 0, 0,
         # 2nd_size 3rd_size 4th+ contested head_contested 2nd*head_back
         0, 0, 0, 0, 0, 0.0,
         # front_line front_two front_two_lead (S counts 0 / 1 / 0: 1 + 2 of 4)
         # 2nd/3rd*head_adjust 2nd/3rd*head_rating 2nd/3rd*head_form
         0.75, 0, 0, 0, 0, 0, 0, 0, 0],
        [0.0, 0, 0.1, 0.2, 0.3, 0, 0, 0.0, 0.0, log2, -log4, 1.0, 0, 0, 0, 0, 0,
         1, 0, 0, 3.0, 0.0, 0, 0,
         0, 0, 0, 0, 0, log4,  # behind a head with three B
         0.75, 0, 0, 0, 0, 0, 0, 0, 0],
        [-3.0, 1, 0.0, 0.0, 0.0, 0, 1, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0, 0, 0, 0,
         0, 0, 1, 0.0, 0.0, 0, 0,
         0, 0, 0, 0, 0, 0.0,
         0, 0, 0, 0, 0, 0, 0, 0, 0],
    ]  # fmt: skip
    np.testing.assert_allclose(x, expected, atol=1e-9)


def test_feature_matrix_reads_csv_strings():
    riders = [
        card(1, score="90.0", win_rate="20.0", back="3", age="30", style="逃"),
        card(2, score="0.0", win_rate="", back="", age=""),  # 0.0 = no score yet
    ]
    x = predict.feature_matrix(riders, {})
    np.testing.assert_allclose(x[:, COL["score"]], [1.5, -1.5])
    np.testing.assert_allclose(x[:, COL["no_score"]], [0, 1])
    np.testing.assert_allclose(x[:, COL["win"]], [0.2, 0.0])
    np.testing.assert_allclose(x[:, COL["back"]], [math.log(4), 0.0])
    np.testing.assert_allclose(x[:, COL["age"]], [-1.0, 0.0])


def test_feature_matrix_line_features(plain_front):
    riders = [
        card(1, score=90.0, style="追"),
        card(2, score=88.0),
        card(3, score=86.0),
        card(4, score=84.0),
        card(5, score=82.0),  # not in the formation: alone
    ]
    by_car = {c: {"line_no": 1, "line_pos": c, "line_size": 4} for c in (1, 2, 3, 4)}
    x = predict.feature_matrix(riders, by_car)
    lines_part = x[:, len(CARD_FEATURES) : COL["second_x_head_adjust"]]
    # head score (centered) is 90 - 86 = 4; then the candidate features:
    # second_size, third_size, fourth_plus, contested, head_contested, second_x_head_back,
    # front_line, front_two, front_two_lead (nobody has an S: four of five)
    np.testing.assert_allclose(
        lines_part,
        [
            [0, 0, 0, 0, 0, 2, 1, 0, 0, 0, 0, 0, 0, 0.8, 0, 0],  # head of four, a chaser
            [1, 0, 0, 4, 0, 0, 0, 2, 0, 0, 0, 0, 0, 0.8, 0, 0],
            [0, 1, 0, 0, 4, 0, 0, 0, 1, 0, 0, 0, 0, 0.8, 0, 0],
            [0, 1, 0, 0, 4, 0, 0, 0, 0, 1, 0, 0, 0, 0.8, 0, 0],
            [0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
        ],
    )


def test_feature_matrix_strengths():
    riders = [
        card(1, score="90.0", adjustment=-4.0, rating=0.5),
        card(2, score="88.0", adjustment=0.0, rating=0.1),
        card(3, score="86.0", adjustment=0.0, rating=None),  # no rating yet: the lowest
        card(4, score="0.0", adjustment=9.0, rating=-0.3),  # no score, so nothing to correct
    ]
    by_car = {
        1: {"line_no": 1, "line_pos": 1, "line_size": 3},
        2: {"line_no": 1, "line_pos": 2, "line_size": 3},
        3: {"line_no": 1, "line_pos": 3, "line_size": 3},
    }
    x = predict.feature_matrix(riders, by_car)
    np.testing.assert_allclose(x[:, COL["adjust"]], [-3.0, 1.0, 1.0, 1.0])
    np.testing.assert_allclose(x[:, COL["rating"]], [0.5, 0.1, -0.3, -0.3])  # they average 0
    np.testing.assert_allclose(x[:, COL["second_x_head_adjust"]], [0, -3.0, 0, 0])
    np.testing.assert_allclose(x[:, COL["third_x_head_adjust"]], [0, 0, -3.0, 0])
    np.testing.assert_allclose(x[:, COL["second_x_head_rating"]], [0, 0.5, 0, 0], atol=1e-12)
    np.testing.assert_allclose(x[:, COL["third_x_head_rating"]], [0, 0, 0.5, 0], atol=1e-12)


def test_feature_matrix_form():
    riders = [
        card(1, score=90.0, form=0.5),
        card(2, score=88.0, form=-0.3, fell=1.0),
        card(3, score=86.0, form=0.1),
        card(4, score=84.0),  # nothing earlier in the meeting
    ]
    by_car = {c: {"line_no": 1, "line_pos": c, "line_size": 3} for c in (1, 2, 3)}
    x = predict.feature_matrix(riders, by_car)
    np.testing.assert_allclose(x[:, COL["form"]], [0.425, -0.375, 0.025, -0.075])
    np.testing.assert_allclose(x[:, COL["fell"]], [0, 1, 0, 0])
    np.testing.assert_allclose(x[:, COL["second_x_head_form"]], [0, 0.425, 0, 0])
    np.testing.assert_allclose(x[:, COL["third_x_head_form"]], [0, 0, 0.425, 0])


def test_feature_matrix_reads_the_better_of_two_contested_heads():
    riders = [
        card(1, score=90.0, rating=0.0),
        card(2, score=91.0, rating=1.0),
        card(3, score=86.0, rating=-1.0),
    ]
    by_car = {
        1: {"line_no": 1, "line_pos": 1, "line_size": 3, "contested": True},
        2: {"line_no": 1, "line_pos": 1, "line_size": 3, "contested": True},
        3: {"line_no": 1, "line_pos": 2, "line_size": 3},
    }
    x = predict.feature_matrix(riders, by_car)
    assert x[2, COL["second_x_head"]] == pytest.approx(2.0)
    assert x[2, COL["second_x_head_rating"]] == pytest.approx(1.0)


def test_front_rider_is_the_innermost_car_among_the_most_frequent_starters():
    assert predict.front_rider([1, 2, 3], [0, 5, 4]) == 1  # cars 2 and 3 are close: car 2
    assert predict.front_rider([1, 2, 3], [3, 5, 4]) == 0  # all within two: car 1
    assert predict.front_rider([1, 2, 3], [3, 5, 4], near=0) == 1  # the most S only
    assert predict.front_rider([1, 2, 3], [5, 5, 1], near=0) == 0  # a tie: the inner car
    assert predict.front_rider([7, 1, 3], [5, 4, 0]) == 1  # by car number, not by row
    assert predict.front_rider([], []) is None


def test_front_chances_weigh_the_car_and_the_s_count(monkeypatch):
    small = (0.0, -LN2, -LN2, 0.0, 0.0, 0.0, 0.0)
    monkeypatch.setattr(predict, "START_CARS", {7: small, 9: (0.0,) * 9})
    monkeypatch.setattr(predict, "START_COUNT", 1.0)
    # weights exp(car) * (1 + S): 1, 1/2 * 4 and 1/2 * 2
    np.testing.assert_allclose(predict.front_chances([1, 2, 3], [0, 3, 1]), [0.25, 0.5, 0.25])
    np.testing.assert_allclose(predict.front_chances([3, 1, 2], [1, 0, 3]), [0.25, 0.25, 0.5])
    # with car 8 or 9 in the race the other table applies (even here)
    np.testing.assert_allclose(predict.front_chances([1, 2, 9], [0, 3, 0]), [1 / 6, 4 / 6, 1 / 6])
    assert predict.front_chances([], []).shape == (0,)


def test_front_chances_favour_car_1_at_the_same_count():
    p = predict.front_chances([1, 2, 3, 4, 5, 6, 7], [3] * 7)
    assert p.sum() == pytest.approx(1.0) and p[0] > 0.4 and p[0] == max(p)


def test_feature_matrix_shares_the_front_among_the_lines(plain_front):
    front = [COL["front_line"], COL["front_two"], COL["front_two_lead"]]

    def columns(starts, backs, by_car):
        riders = [card(c, score=80.0, start=starts.get(c, 0), back=backs.get(c, 0))
                  for c in range(1, 8)]  # fmt: skip
        return predict.feature_matrix(riders, predict.close_gaps(by_car, set()))[:, front]

    two = {c: {"line_no": 1 + (c > 3), "line_pos": c - 3 * (c > 3)} for c in range(1, 7)}
    # 123 weigh 1 + 1 + 1, 456 weigh 1 + 4 + 1 and car 7, alone, weighs 1; 4 has more B than 1
    x = columns({5: 3}, {4: 5, 1: 1}, two)
    np.testing.assert_allclose(x[:3], [[0.3, 0.3, 0]] * 3)
    np.testing.assert_allclose(x[3:6], [[0.6, 0.6, 0.6]] * 3)
    np.testing.assert_allclose(x[6], 0)  # a rider alone gets nothing
    # the rider alone is the likeliest: the lines keep their own chances
    x = columns({7: 13}, {4: 1, 1: 5}, two)
    np.testing.assert_allclose(x[:3], [[0.15, 0.15, 0.15]] * 3)
    np.testing.assert_allclose(x[3:6], [[0.15, 0.15, 0]] * 3)
    # as many B on both sides: neither line leads
    np.testing.assert_allclose(columns({}, {4: 2, 1: 2}, two)[:6, 2], 0)
    # three lines: only the chance itself
    three = {c: {"line_no": (c + 1) // 2, "line_pos": 2 - c % 2} for c in range(1, 7)}
    np.testing.assert_allclose(columns({}, {1: 5}, three)[:6], [[2 / 7, 0, 0]] * 6)
    # riders missing from the formation are alone
    x = columns({}, {}, {c: v for c, v in two.items() if c < 3})
    np.testing.assert_allclose(x, [[2 / 7, 0, 0]] * 2 + [[0, 0, 0]] * 5)


def test_two_lines_of_seven():
    def x(sizes):
        by_car, car = {}, 0
        for line_no, size in enumerate(sizes, start=1):
            for pos in range(1, size + 1):
                car += 1
                by_car[car] = {"line_no": line_no, "line_pos": pos}
        riders = [card(c, score=80.0) for c in range(1, car + 1)]
        return predict.feature_matrix(riders, predict.close_gaps(by_car, set()))

    assert predict.two_lines_of_seven(x([4, 3])) and predict.two_lines_of_seven(x([3, 2, 1, 1]))
    assert not predict.two_lines_of_seven(x([3, 2, 2]))
    assert not predict.two_lines_of_seven(x([3, 3])) and not predict.two_lines_of_seven(x([5, 4]))


def test_feature_matrix_marks_a_contested_place():
    # 1(23)4 / 5: cars 2 and 3 fight for the place behind car 1
    riders = [card(c, score=90.0 - c, back=2 if c == 1 else 0) for c in (1, 2, 3, 4, 5)]
    by_car = predict.close_gaps(
        {
            1: {"line_no": 1, "line_pos": 1},
            2: {"line_no": 1, "line_pos": 2},
            3: {"line_no": 1, "line_pos": 2},
            4: {"line_no": 1, "line_pos": 3},
            5: {"line_no": 2, "line_pos": 1},
        },
        set(),
    )
    x = predict.feature_matrix(riders, by_car)
    np.testing.assert_allclose(x[:, COL["contested"]], [0, 1, 1, 0, 0])
    np.testing.assert_allclose(x[:, COL["head_contested"]], [1, 0, 0, 0, 0])
    np.testing.assert_allclose(x[:, COL["second_size"]], [0, 2, 2, 0, 0])  # a line of four
    np.testing.assert_allclose(x[:, COL["third_size"]], [0, 0, 0, 1, 0])
    np.testing.assert_allclose(x[:, COL["second_x_head_back"]], [0, math.log(3), math.log(3), 0, 0])
    assert predict.cells_of(x) == ["head_contested", "contested", "contested", "third_4", "solo"]


def test_cells_of_names_the_place_and_the_line_size():
    riders = [card(c, score=90.0 - c) for c in range(1, 10)]
    by_car = predict.close_gaps(
        {
            1: {"line_no": 1, "line_pos": 1}, 2: {"line_no": 1, "line_pos": 2},
            3: {"line_no": 2, "line_pos": 1}, 4: {"line_no": 2, "line_pos": 2},
            5: {"line_no": 2, "line_pos": 3}, 6: {"line_no": 2, "line_pos": 4},
            7: {"line_no": 2, "line_pos": 5}, 8: {"line_no": 3, "line_pos": 1},
        },
        set(),
    )  # fmt: skip
    assert predict.cells_of(predict.feature_matrix(riders, by_car)) == [
        "head_2", "second_2", "head_4", "second_4", "third_4", "fourth_plus", "fourth_plus",
        "solo", "solo",
    ]  # fmt: skip


# --- probabilities ---------------------------------------------------------------------


def test_probabilities_of_three_riders():
    x = matrix(3, score=[LN2, 0, 0])  # strengths 2 : 1 : 1
    p = predict.race_probabilities(params(b_score=1.0), x)
    np.testing.assert_allclose(p[:, 0], [0.5, 0.25, 0.25])
    np.testing.assert_allclose(p[:, 1], [5 / 6, 7 / 12, 7 / 12])
    np.testing.assert_allclose(p[:, 2], [1, 1, 1])


def test_probabilities_of_four_riders():
    x = matrix(4, score=[LN2, 0, 0, 0])
    p = predict.race_probabilities(params(b_score=1.0), x)
    np.testing.assert_allclose(p[:, 0], [0.4, 0.2, 0.2, 0.2])
    np.testing.assert_allclose(p[:, 2], [0.9, 0.7, 0.7, 0.7])


def test_second_stage_temperature_flattens_the_second_place():
    x = matrix(4, score=[LN2, 0, 0, 0])
    p = predict.race_probabilities(params(b_score=1.0, t2=0.5), x)
    # P(1 second) = 0.6 * sqrt(2) / (sqrt(2) + 2) instead of 0.6 * 2 / 4
    assert p[0, 1] == pytest.approx(0.4 + 0.6 * math.sqrt(2) / (math.sqrt(2) + 2))


def test_place_line_effects_do_not_change_the_win():
    x = matrix(4, third_plus=[0, 0, 0, 1])
    p = predict.race_probabilities(params(g23_third_plus=math.log(3)), x)
    np.testing.assert_allclose(p[:, 0], [0.25] * 4)
    # rider 4 misses the top 3 only if it is picked last: 0.75 * 2/5 * 1/4
    np.testing.assert_allclose(p[:, 2], [(3 - 0.925) / 3] * 3 + [0.925])


# --- fitting ---------------------------------------------------------------------------


def test_objective_gradient_matches_finite_differences():
    rng = np.random.default_rng(1)
    x = rng.normal(size=(6, 5, K))
    mask = np.ones((6, 5), bool)
    mask[0, 4] = mask[3, 3:] = False
    order = np.array([[0, 2, 1], [4, 3, -1], [1, 0, 2], [2, 1, 0], [3, 4, 2], [0, 1, 4]])
    theta = rng.normal(scale=0.3, size=K + len(LINE_FEATURES) + 2)
    _, grad = predict._objective(theta, x, mask, order, 1e-3)
    eps = 1e-6
    numeric = []
    for i in range(len(theta)):
        step = np.zeros_like(theta)
        step[i] = eps
        up, _ = predict._objective(theta + step, x, mask, order, 1e-3)
        down, _ = predict._objective(theta - step, x, mask, order, 1e-3)
        numeric.append((up - down) / (2 * eps))
    np.testing.assert_allclose(grad, numeric, rtol=1e-5, atol=1e-7)


def simulate(truth: np.ndarray, races: int, field: int, seed: int = 0) -> list[Race]:
    """Draws finishing orders from the model itself (stage by stage)."""
    kc, kl = len(CARD_FEATURES), len(LINE_FEATURES)
    beta, g1, g23 = truth[:kc], truth[kc:K], truth[K : K + kl]
    t2, t3 = np.exp(truth[-2:])
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(races):
        x = rng.normal(size=(field, K))
        u1, u23 = x @ np.concatenate([beta, g1]), x @ np.concatenate([beta, g23])
        left, order = list(range(field)), []
        for u in (u1, t2 * u23, t3 * u23):
            w = np.exp(u[left] - u[left].max())
            order.append(left.pop(rng.choice(len(left), p=w / w.sum())))
        out.append(Race("A", x, tuple(order), date(2026, 9, 1)))
    return out


def test_fit_recovers_the_simulated_effects():
    truth = params(b_score=1.0, b_win=-0.5, g23_second=0.8, t3=0.5)
    model = predict.fit(simulate(truth, races=1500, field=7))
    fitted = model.params["A"]
    assert fitted[CARD_FEATURES.index("score")] == pytest.approx(1.0, abs=0.12)
    assert fitted[CARD_FEATURES.index("win")] == pytest.approx(-0.5, abs=0.12)
    assert fitted[K + LINE_FEATURES.index("second")] == pytest.approx(0.8, abs=0.25)
    assert math.exp(fitted[-1]) == pytest.approx(0.5, abs=0.15)
    assert model.races == {"A": 1500}


def test_fit_skips_groups_with_too_few_races():
    truth = params(b_score=1.0)
    races = simulate(truth, races=150, field=7)
    races += [Race("L", r.x, r.order, r.day) for r in simulate(truth, races=20, field=7)]
    model = predict.fit(races, min_races=100)
    assert set(model.params) == {"A"}
    assert model.probabilities("L", races[0].x) is None


def test_fit_with_selected_columns_ignores_the_others():
    truth = params(b_score=1.0, b_win=1.0)
    model = predict.fit(simulate(truth, races=300, field=7), columns=("score",))
    fitted = model.params["A"]
    assert fitted[CARD_FEATURES.index("score")] > 0.5
    assert fitted[CARD_FEATURES.index("win")] == 0


def test_fit_uses_every_feature_unless_told_which():
    races = simulate(params(b_score=1.0, g1_second_size=1.0), races=600, field=7)
    at = len(CARD_FEATURES) + LINE_FEATURES.index("second_size")
    assert predict.fit(races).params["A"][at] == pytest.approx(1.0, abs=0.25)
    assert predict.fit(races, columns=predict.BASE_FEATURES).params["A"][at] == 0
    asked = predict.fit(races, columns=predict.variants()["size"])
    assert asked.params["A"][at] == pytest.approx(1.0, abs=0.25)


def test_fit_leaves_the_strengths_out_for_the_girls():
    races = simulate(params(b_score=1.0, b_rating=1.0, b_adjust=0.5), races=300, field=7)
    model = predict.fit(races + [Race("L", r.x, r.order, r.day) for r in races])
    at = [COL["rating"], COL["adjust"]]
    assert (model.params["A"][at] > 0.3).all() and not model.params["L"][at].any()
    line_part = [COL["second_x_head_rating"], COL["third_x_head_adjust"]]
    assert model.params["A"][line_part].any() and not model.params["L"][line_part].any()


def test_variants_are_the_base_and_every_combination_of_candidates():
    v = predict.variants()
    assert list(v) == [
        "base", "size", "contest", "lead", "start",
        "size+contest", "size+lead", "size+start", "contest+lead", "contest+start", "lead+start",
        "size+contest+lead", "size+contest+start", "size+lead+start", "contest+lead+start",
        "size+contest+lead+start",
    ]  # fmt: skip
    assert v["base"] == predict.BASE_FEATURES
    # with every group of lines: the men's model before the correction and the rating
    assert set(v["size+contest+lead+start"]) == set(predict.CARD_AND_LINES)
    form_part = {"form", "fell", "second_x_head_form", "third_x_head_form"}
    assert predict.DEFAULT_FEATURES == FEATURES
    assert set(predict.GIRLS_FEATURES) - set(predict.CARD_AND_LINES) == form_part
    assert set(FEATURES) - set(predict.CARD_AND_LINES) - form_part == {
        "adjust", "second_x_head_adjust", "third_x_head_adjust",
        "rating", "second_x_head_rating", "third_x_head_rating",
    }  # fmt: skip
    assert "second_size" not in v["base"] and "second" in v["base"]
    assert set(v["size+lead"]) - set(v["base"]) == {
        "second_size", "third_size", "fourth_plus", "second_x_head_back",
    }  # fmt: skip


# --- training data from the tables -----------------------------------------------------


def full_card(car, score, finish_pos, **fields):
    return {
        "car_no": car, "racer_id": f"{car:06d}", "racer_name": "テスト", "prefecture": "東京",
        "age": 30, "class": "A1", "prev_class": "A1", "style": "追", "score": score,
        "nige": 0, "makuri": 0, "sashi": 1, "mark": 1, "back": 0, "home": 0, "start": 0,
        "win_rate": 10, "top2_rate": 20, "top3_rate": 30, "finish": str(finish_pos or ""),
        "finish_pos": finish_pos or "", "notes": "", **fields,
    }  # fmt: skip


def write_day(data_dir, day, races, formations=()):
    """races: {(venue, race_no): (race_class, [entry rows])}; formations: lines table rows."""
    entries, race_rows = [], []
    for (venue, race_no), (race_class, rows) in races.items():
        race_rows.append(
            {"date": day.isoformat(), "venue_code": venue, "race_no": race_no,
             "race_class": race_class, "entries": len(rows)}
        )  # fmt: skip
        entries += [
            {"date": day.isoformat(), "venue_code": venue, "race_no": race_no, **r} for r in rows
        ]
    storage.write_tables(data_dir, day, {"entries": entries, "races": race_rows})
    if formations:
        path = storage.table_path(data_dir, "lines", day)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=lines.COLUMNS)
            writer.writeheader()
            for row in formations:
                writer.writerow({"date": day.isoformat(), **row})


def test_load_races_from_tables(tmp_path):
    day = date(2026, 9, 1)
    races = {
        ("11", 1): ("Ａ級一般", [full_card(1, 90.0, 2, style="逃"), full_card(2, 88.0, 1),
                               full_card(3, 86.0, 3), full_card(4, 84.0, 4)]),
        ("11", 2): ("Ａ級一般", [full_card(1, 90.0, 1), full_card(2, 88.0, None, notes="欠場"),
                               full_card(3, 86.0, 2), full_card(4, 84.0, 3)]),
        ("11", 3): ("Ａ級一般", [full_card(1, "", 1), full_card(2, 88.0, 2),
                               full_card(3, 86.0, 3)]),  # card missing
        ("11", 4): ("Ｌ級ガ予", [full_card(1, 52.0, 3), full_card(2, 51.0, 1),
                               full_card(3, 50.0, 2)]),
        ("11", 5): ("Ａ級一般", [full_card(1, 90.0, 1), full_card(2, 88.0, 2),
                               full_card(3, 86.0, None, notes="落車")]),  # 2 placed
        ("11", 6): ("", [full_card(1, 90.0, 1), full_card(2, 88.0, 2), full_card(3, 86.0, 3)]),
    }  # fmt: skip
    # Race 1's captured formation: car 2 in front, car 1 behind it (the guess would lead with 1).
    formation = [
        {"venue_code": "11", "race_no": 1, "car_no": c, "line_no": ln, "line_pos": lp,
         "line_size": ls, "contested": False, "formation": "21/3/4", "source": "keirin.jp"}
        for c, ln, lp, ls in ((1, 1, 2, 2), (2, 1, 1, 2), (3, 2, 1, 1), (4, 3, 1, 1))
    ]  # fmt: skip
    write_day(tmp_path, day, races, formation)
    write_day(tmp_path, date(2026, 9, 2), {("11", 1): races[("11", 1)]})

    loaded = predict.load_races(tmp_path, end=date(2026, 9, 2))
    assert [(r.group, len(r.x), r.order) for r in loaded] == [
        ("A", 4, (1, 0, 2)),
        ("A", 3, (0, 1, 2)),  # the scratched rider is left out
        ("L", 3, (1, 2, 0)),
    ]
    first = loaded[0].x
    assert first[0, COL["second"]] == 1 and first[1, COL["second"]] == 0  # from the lines table
    # race 2 has no captured formation: guessed (all 東京 chasers; car 1 leads, then by score)
    assert loaded[1].x[:, COL["second"]].tolist() == [0, 1, 0]
    # girls' races have no lines, whatever the regions say
    assert loaded[2].x[:, COL["solo"]].tolist() == [1, 1, 1]
    assert all(r.day == day for r in loaded)
    assert len(predict.load_races(tmp_path, start=date(2026, 9, 2))) == 1


def test_load_races_closes_the_gap_left_by_a_scratched_rider(tmp_path):
    rows = [full_card(1, 90.0, 1, style="逃"), full_card(2, 88.0, None, notes="欠場"),
            full_card(3, 86.0, 2), full_card(4, 84.0, 3)]  # fmt: skip
    # Captured before the scratch: 123/4.
    formation = [
        {"venue_code": "11", "race_no": 1, "car_no": c, "line_no": ln, "line_pos": lp,
         "line_size": ls, "contested": False, "formation": "123/4", "source": "keirin.jp"}
        for c, ln, lp, ls in ((1, 1, 1, 3), (2, 1, 2, 3), (3, 1, 3, 3), (4, 2, 1, 1))
    ]  # fmt: skip
    write_day(tmp_path, date(2026, 9, 1), {("11", 1): ("Ａ級一般", rows)}, formation)
    [race] = predict.load_races(tmp_path)
    # cars 1, 3, 4: car 3 moves up behind car 1, in a line of two
    assert race.x[:, COL["second"]].tolist() == [0, 1, 0]
    assert race.x[:, COL["third_plus"]].tolist() == [0, 0, 0]
    assert race.x[:, COL["head_size"]].tolist() == [0, 0, 0]


def test_load_races_reads_the_strengths(tmp_path):
    from keirin.score import History

    # Rider 1 ran in S級 a month ago and is in A級 now; race days: Tuesday and next Monday.
    write_day(tmp_path, date(2026, 8, 3), {
        ("22", 1): ("Ｓ級一般", [full_card(1, 95.0, 5, **{"class": "S2"}),
                               full_card(5, 96.0, 1, **{"class": "S2"}),
                               full_card(6, 96.0, 2, **{"class": "S2"})]),
    })  # fmt: skip
    rows = [full_card(1, 95.0, 1), full_card(2, 88.0, 2), full_card(3, 86.0, 3)]
    for day in (date(2026, 9, 1), date(2026, 9, 7)):
        write_day(tmp_path, day, {("11", 1): ("Ａ級一般", rows)})
    ratings = {
        date(2026, 8, 31): {"000001": 0.6, "000002": 0.0},
        date(2026, 9, 7): {"000001": 0.3, "000002": 0.3, "000003": 0.0},
    }
    history = History.from_tables(tmp_path)
    tuesday, following = predict.load_races(
        tmp_path, start=date(2026, 9, 1), history=history, ratings=ratings
    )
    # rider 3 has no rating in the first week: as low as the lowest
    np.testing.assert_allclose(tuesday.x[:, COL["rating"]], [0.4, -0.2, -0.2], atol=1e-12)
    np.testing.assert_allclose(following.x[:, COL["rating"]], [0.1, 0.1, -0.2], atol=1e-12)
    drop = history.correct("000001", 95.0, "A1", date(2026, 9, 1), exclude_venue="11").adjustment
    assert drop < -3
    np.testing.assert_allclose(tuesday.x[:, COL["adjust"]], np.array([2, -1, -1]) * drop / 3)
    plain = predict.load_races(tmp_path, start=date(2026, 9, 1))
    for race in plain:  # without them the features are 0
        assert not race.x[:, [COL["adjust"], COL["rating"]]].any()


def test_load_races_reads_the_form_of_the_days_before(tmp_path):
    from test_form import DAY, three_days, write_meeting

    from keirin import form

    write_meeting(tmp_path, DAY, three_days())
    end = DAY + timedelta(days=3)
    week = {date(2026, 8, 31): {"000001": 1.0, "000002": 0.5, "000003": 0.0, "000004": 0.0}}
    first, second, third = predict.load_races(tmp_path, DAY, end, ratings=week)
    assert [r.earlier for r in (first, second, third)] == [0, 1, 2]
    assert first.race_class == "Ａ級一般"
    form_part = [COL["form"], COL["fell"]]
    assert not first.x[:, form_part].any()
    [theta] = week.values()
    for race, days in ((second, 1), (third, 2)):
        so_far = form.totals(form.table_races(tmp_path, DAY + timedelta(days=days), "11"), theta)
        ids = [f"{k + 1:06d}" for k in range(len(race.x))]
        expected = np.array([so_far.get(r, (0.0, 0.0)) for r in ids])
        np.testing.assert_allclose(race.x[:, COL["form"]], expected[:, 0] - expected[:, 0].mean())
        np.testing.assert_allclose(race.x[:, COL["fell"]], expected[:, 1])
    assert third.x[1, COL["fell"]] == 1
    # the same when the days before are outside the range asked for, and 0 without ratings
    [alone] = predict.load_races(tmp_path, DAY + timedelta(days=2), end, ratings=week)
    np.testing.assert_allclose(alone.x, third.x)
    [plain] = predict.load_races(tmp_path, DAY + timedelta(days=2), end)
    assert not plain.x[:, form_part].any()


def test_fit_recent_reads_the_correction_and_the_weekly_ratings(tmp_path):
    from keirin.timeutil import date_range

    write_simple_days(tmp_path, list(date_range(date(2026, 8, 3), date(2026, 9, 20))))
    model = predict.fit_recent(tmp_path, days=40)
    assert model.races == {"A": 120}
    assert (model.first_day, model.last_day) == (date(2026, 8, 12), date(2026, 9, 20))
    # Mondays from the week of the first day to the one of the day after the last
    assert min(model.ratings) == date(2026, 8, 10) and max(model.ratings) == date(2026, 9, 21)
    races, ratings = predict.load_rated_races(tmp_path, date(2026, 8, 12), date(2026, 9, 21))
    assert ratings == model.ratings
    again = predict.fit(races)
    np.testing.assert_allclose(again.params["A"], model.params["A"])
    assert model.params["A"][COL["rating"]] != 0
    assert predict.fit_recent(tmp_path / "empty").params == {}


def test_the_model_reads_the_latest_ratings_up_to_the_day():
    first, second = date(2026, 9, 7), date(2026, 9, 14)
    model = Model({}, {}, None, None, {first: {"a": 1.0}, second: {"a": 2.0}})
    assert model.ratings_on(date(2026, 9, 13)) == {"a": 1.0}
    assert model.ratings_on(second) == model.ratings_on(date(2026, 12, 1)) == {"a": 2.0}
    assert model.ratings_on(None) == {"a": 2.0}
    assert model.ratings_on(date(2026, 1, 1)) == {"a": 1.0}  # older than the training days
    assert Model({}, {}, None, None).ratings_on(first) == {}


def test_recent_start(tmp_path):
    from keirin.timeutil import date_range

    for day in date_range(date(2026, 9, 1), date(2026, 9, 10)):
        write_day(tmp_path, day, {})
    assert predict.recent_start(tmp_path, days=3) == date(2026, 9, 8)
    assert predict.recent_start(tmp_path / "empty", days=3) is None


# --- evaluation ------------------------------------------------------------------------


def test_evaluate_scores_the_predictions():
    x = matrix(3, score=[LN2, 0, 0])  # 0.5 / 0.25 / 0.25 to win
    model = Model({"A": params(b_score=1.0)}, {"A": 2}, None, None)
    races = [Race("A", x, (0, 1, 2), None), Race("A", x, (1, 0, 2), None)]
    result = predict.evaluate(model, races)
    assert result["A"].races == 2
    assert result["A"].log_loss == pytest.approx((-math.log(0.5) - math.log(0.25)) / 2)
    # (0.25 + 0.0625 + 0.0625) + (0.25 + 0.5625 + 0.0625) over 6 riders
    assert result["A"].brier_win == pytest.approx(1.25 / 6)
    assert result["A"].brier_top3 == pytest.approx(0.0)
    # top 2: 5/6, 7/12, 7/12; both races put rows 0 and 1 in the top 2
    assert result["A"].brier_top2 == pytest.approx(2 * (1 / 36 + 25 / 144 + 49 / 144) / 6)
    assert result["all"].races == 2
    win = {b.lo: b for b in result["A"].win_bins}
    assert (win[0.45].n, win[0.45].predicted, win[0.45].observed) == (2, 0.5, 0.5)


def test_evaluate_leaves_out_groups_without_a_model():
    model = Model({"A": params(b_score=1.0)}, {"A": 2}, None, None)
    races = [Race("S", matrix(3, score=[1, 0, 0]), (0, 1, 2), None)]
    assert predict.evaluate(model, races) == {}


# --- predicting a card ------------------------------------------------------------------


def test_predict_race_leaves_out_scratched_riders_and_closes_the_line():
    model = Model({"A": params(b_score=1.0)}, {"A": 1}, date(2026, 9, 1), date(2026, 9, 30))
    rows = [
        card(1, score=90.0, style="逃"),
        card(2, score=88.0),
        card(3, score=86.0),
        card(4, score=84.0, notes="欠場"),
    ]
    by_car = {
        1: {"line_no": 1, "line_pos": 1, "line_size": 3, "contested": False},
        4: {"line_no": 1, "line_pos": 2, "line_size": 3, "contested": False},
        2: {"line_no": 1, "line_pos": 3, "line_size": 3, "contested": False},
        3: {"line_no": 2, "line_pos": 1, "line_size": 1, "contested": False},
    }
    pred = predict.predict_race(model, "Ａ級一般", rows, by_car)
    assert pred.cars == [1, 2, 3]
    assert pred.scratched == [4]
    assert not pred.guessed
    assert (pred.by_car[2]["line_pos"], pred.by_car[2]["line_size"]) == (2, 2)
    # scores 90 / 88 / 86 -> utilities 2 / 0 / -2
    e = np.exp([2.0, 0.0, -2.0])
    np.testing.assert_allclose(pred.probs[:, 0], e / e.sum())


def test_predict_race_drops_the_contest_of_a_scratched_rider():
    model = Model({"A": params(b_score=1.0)}, {"A": 1}, None, None)
    rows = [card(1, score=90.0, style="逃"), card(2, score=88.0), card(3, score=86.0, notes="欠場")]
    by_car = {
        1: {"line_no": 1, "line_pos": 1, "line_size": 3, "contested": False},
        2: {"line_no": 1, "line_pos": 2, "line_size": 3, "contested": True},
        3: {"line_no": 1, "line_pos": 2, "line_size": 3, "contested": True},
    }
    pred = predict.predict_race(model, "Ａ級一般", rows, by_car)
    assert pred.by_car[2] == {"line_no": 1, "line_pos": 2, "line_size": 2, "contested": False}


def test_predict_race_counts_riders_missing_from_the_formation_as_alone():
    model = Model({"A": params(b_score=1.0)}, {"A": 1}, None, None)
    rows = [card(1, score=90.0), card(2, score=88.0), card(3, score=86.0)]
    by_car = {
        1: {"line_no": 1, "line_pos": 1, "line_size": 2, "contested": False},
        2: {"line_no": 1, "line_pos": 2, "line_size": 2, "contested": False},
    }
    pred = predict.predict_race(model, "Ａ級一般", rows, by_car)
    assert pred.by_car[3]["line_size"] == 1
    assert pred.by_car[3]["line_no"] not in (pred.by_car[1]["line_no"], None)


def test_predict_race_of_girls_has_no_lines():
    model = Model({"L": params(b_score=1.0)}, {"L": 1}, None, None)
    rows = [
        card(1, score=52.0, style="逃", prefecture="福岡"),
        card(2, score=51.0, prefecture="熊本"),
        card(3, score=50.0, prefecture="佐賀"),
    ]
    pred = predict.predict_race(model, "Ｌ級ガ予", rows, None)
    assert not pred.guessed
    assert {c: info["line_size"] for c, info in pred.by_car.items()} == {1: 1, 2: 1, 3: 1}


def test_predict_race_reads_the_ratings_and_the_correction():
    rows = [
        card(1, racer_id="a", score=90.0, adjustment=-3.0),
        card(2, racer_id="b", score=90.0, adjustment=0.0),
        card(3, racer_id="c", score=90.0, adjustment=0.0),  # not rated: as low as the lowest
    ]
    weekly = {date(2026, 9, 7): {"a": 0.0, "b": 0.0}, date(2026, 9, 14): {"a": LN2, "b": 0.0}}

    def win(theta, day):
        model = Model({"A": theta}, {"A": 1}, None, None, weekly)
        return predict.predict_race(model, "Ａ級一般", rows, None, day).probs[:, 0]

    np.testing.assert_allclose(win(params(b_rating=1.0), date(2026, 9, 8)), [1 / 3] * 3)
    np.testing.assert_allclose(win(params(b_rating=1.0), date(2026, 9, 14)), [0.5, 0.25, 0.25])
    np.testing.assert_allclose(win(params(b_adjust=LN2 / 3), None), [0.2, 0.4, 0.4])
    assert "rating" not in rows[0]  # the caller's rows are left alone


def test_predict_race_reads_the_races_earlier_in_the_meeting():
    rows = [card(k, racer_id=r, score=90.0) for k, r in ((1, "a"), (2, "b"), (3, "c"))]
    weights = np.zeros(predict.N_PARAMS)
    weights[COL["form"]], weights[COL["fell"]] = 1.0, -2.0
    model = Model({"A": weights}, {"A": 1}, None, None)
    earlier = [{"a": 1, "b": 2, "z": None}]
    x = predict.predict_race(model, "Ａ級一般", rows, None, earlier=earlier)
    first = predict.predict_race(model, "Ａ級一般", rows, None)
    assert first.probs[:, 0] == pytest.approx([1 / 3] * 3)
    assert x.probs[0, 0] / x.probs[1, 0] == pytest.approx(math.e)  # +0.5 and -0.5
    fell = predict.predict_race(
        model, "Ａ級一般", rows, None, earlier=[{"a": None, "b": 1, "z": 2}]
    )
    assert fell.probs[2, 0] / fell.probs[0, 0] == pytest.approx(math.exp(2))


def test_predict_race_lists_riders_without_a_score():
    model = Model({"A": params(b_score=1.0)}, {"A": 1}, None, None)
    rows = [card(1, score=90.0), card(2, score=0.0), card(3)]
    assert predict.predict_race(model, "Ａ級一般", rows, None).no_score == [2, 3]


def test_predict_race_guesses_an_unknown_formation():
    model = Model({"A": params(b_score=1.0)}, {"A": 1}, None, None)
    rows = [card(1, score=90.0, style="逃", prefecture="福岡"), card(2, score=88.0,
            prefecture="熊本"), card(3, score=86.0, prefecture="東京")]  # fmt: skip
    pred = predict.predict_race(model, "Ａ級一般", rows, None)
    assert pred.guessed
    assert pred.by_car[2]["line_pos"] == 2 and pred.by_car[3]["line_size"] == 1


def test_predict_race_needs_a_known_group_with_a_model():
    model = Model({"A": params(b_score=1.0)}, {"A": 1}, None, None)
    rows = [card(1, score=90.0), card(2, score=88.0)]
    assert predict.predict_race(model, "Ｓ級特選", rows, None) is None
    assert predict.predict_race(model, "", rows, None) is None
    assert predict.predict_race(model, "Ａ級一般", rows[:1], None) is None


# --- comparing feature sets --------------------------------------------------------------


def dated(races: list[Race], first: date, per_day: int) -> list[Race]:
    return [
        Race(r.group, r.x, r.order, first + timedelta(days=i // per_day))
        for i, r in enumerate(races)
    ]


def test_walk_forward_fits_on_the_days_before_each_block(monkeypatch):
    first = date(2026, 9, 1)
    races = dated(simulate(params(b_score=1.0), races=600, field=5), first, per_day=20)  # 30 days
    seen, fit = [], predict.fit

    def recording(train, **kwargs):
        seen.append((min(r.day for r in train), max(r.day for r in train)))
        return fit(train, **kwargs)

    monkeypatch.setattr(predict, "fit", recording)
    scored = predict.walk_forward(
        races, first + timedelta(days=10), first + timedelta(days=30),
        columns={"base": predict.BASE_FEATURES}, days=10, step=10, min_races=10,
    )  # fmt: skip
    assert seen == [
        (first, first + timedelta(days=9)),
        (first + timedelta(days=10), first + timedelta(days=19)),
    ]
    assert len(scored) == 400 and min(s.race.day for s in scored) == first + timedelta(days=10)
    for s in scored[:5]:
        assert s.probs["base"].shape == (5, 3)
        np.testing.assert_allclose(s.probs["base"].sum(axis=0), [1.0, 2.0, 3.0])


def test_walk_forward_gives_the_same_with_several_jobs():
    first = date(2026, 9, 1)
    races = dated(simulate(params(b_score=1.0), races=400, field=5), first, per_day=20)
    one, two = (
        predict.walk_forward(
            races, first + timedelta(days=10), first + timedelta(days=20),
            columns={"base": predict.BASE_FEATURES}, days=10, step=5, min_races=10, jobs=jobs,
        )
        for jobs in (1, 2)
    )  # fmt: skip
    assert [s.race.day for s in one] == [s.race.day for s in two] and len(one) == 200
    for a, b in zip(one, two, strict=True):
        np.testing.assert_allclose(a.probs["base"], b.probs["base"])


def test_fit_starts_from_another_model():
    races = simulate(params(b_score=1.0, g1_second_size=1.0), races=600, field=7)
    base = predict.fit(races, columns=predict.BASE_FEATURES)
    cold = predict.fit(races, columns=predict.variants()["size"])
    warm = predict.fit(races, columns=predict.variants()["size"], init=base)
    np.testing.assert_allclose(warm.params["A"], cold.params["A"], atol=0.02)


def test_walk_forward_leaves_out_a_group_without_a_model():
    first = date(2026, 9, 1)
    races = dated(simulate(params(b_score=1.0), races=200, field=5), first, per_day=10)
    races += [Race("S", r.x, r.order, r.day) for r in races[:30]]  # too few to fit S
    scored = predict.walk_forward(
        races, first + timedelta(days=10), first + timedelta(days=20),
        columns={"base": predict.BASE_FEATURES}, days=10, step=10, min_races=50,
    )  # fmt: skip
    assert {s.race.group for s in scored} == {"A"}


@pytest.mark.parametrize(
    ("value", "ci", "halves", "by_group", "expected"),
    [
        (-0.010, (-0.014, -0.006), (-0.011, -0.009), (-0.012, -0.004), "入れる"),
        (-0.010, (-0.014, -0.006), (-0.021, 0.001), (-0.012, -0.004), "保留"),  # one half worse
        (-0.010, (-0.014, -0.006), (-0.011, -0.009), (-0.016, 0.003), "保留"),  # S worse
        (-0.0015, (-0.0019, -0.0011), (-0.001, -0.002), (-0.001, -0.002), "入れない"),  # tiny
        (-0.0015, (-0.0030, -0.0002), (-0.001, -0.002), (-0.001, -0.002), "保留"),  # too small
        (0.004, (0.001, 0.007), (0.003, 0.005), (0.004, 0.004), "入れない"),  # worse
        (-0.004, (-0.009, 0.001), (-0.003, -0.005), (-0.004, -0.004), "保留"),  # includes 0
    ],
)
def test_decide_feature(value, ci, halves, by_group, expected):
    assert predict.decide_feature(value, ci, halves, by_group) == expected


def test_compare_adopts_a_feature_that_improves_the_later_days():
    first = date(2026, 9, 1)
    truth = params(b_score=1.0, g1_second_size=1.2, g23_second_size=1.2)
    races = dated(simulate(truth, races=2400, field=7), first, per_day=100)  # 24 days
    columns = {k: v for k, v in predict.variants().items() if k in ("base", "size")}
    scored = predict.walk_forward(
        races, first + timedelta(days=12), first + timedelta(days=24),
        columns=columns, days=12, step=6, min_races=100,
    )  # fmt: skip
    result = predict.compare(scored, n_boot=200)
    assert result["races"]["men"] == 1200 and result["races"]["S"] == 0
    size = result["decisions"]["size"]
    assert size["decision"] == "入れる" and result["adopted"] == "size"
    assert size["change"] < -0.05 and size["ci95"][1] < 0 and max(size["halves"]) < 0
    men = result["variants"]["men"]
    assert men["base"]["log_loss"]["change"] == 0 and "ci95" not in men["base"]["log_loss"]
    assert men["size"]["brier_top3"]["change"] < 0
    assert set(result["residuals"]) == {"base", "size"} == set(result["calibration"])
    assert list(result["decisions"]) == ["size"]  # the other candidates were not fitted


def test_compare_does_not_adopt_a_feature_without_an_effect():
    first = date(2026, 9, 1)
    races = dated(simulate(params(b_score=1.0), races=2400, field=7), first, per_day=100)
    columns = {k: v for k, v in predict.variants().items() if k in ("base", "lead")}
    scored = predict.walk_forward(
        races, first + timedelta(days=12), first + timedelta(days=24),
        columns=columns, days=12, step=6, min_races=100,
    )  # fmt: skip
    result = predict.compare(scored, n_boot=200)
    assert result["decisions"]["lead"]["decision"] != "入れる"
    assert result["adopted"] == "base"
    assert abs(result["decisions"]["lead"]["change"]) < 0.01


def test_compare_residuals_by_cell():
    # two riders in a line and one alone; the head always wins, the model says a third each
    x = np.zeros((3, K))
    x[1, COL["second"]] = 1
    x[2, COL["solo"]] = 1
    race = Race("A", x, (0, 1, 2), date(2026, 9, 1))
    even = np.tile([1 / 3, 2 / 3, 1.0], (3, 1))
    scored = [predict.Scored(race, {"base": even}) for _ in range(4)]
    result = predict.compare(scored, n_boot=0)
    cells = result["residuals"]["base"]["men"]
    assert cells["head_2"] == {"riders": 4, "win": 0.6667, "top3": 0.0}
    assert cells["second_2"] == {"riders": 4, "win": -0.3333, "top3": 0.0}
    assert cells["solo"]["riders"] == 4
    assert result["variants"]["men"]["base"]["log_loss"]["value"] == pytest.approx(
        math.log(3), abs=1e-4
    )
    assert result["decisions"] == {} and result["adopted"] == "base"


def test_predict_compare_command(tmp_path, capsys):
    import json

    from keirin import cli
    from keirin.timeutil import date_range

    write_simple_days(tmp_path, list(date_range(date(2026, 9, 1), date(2026, 9, 20))))
    code = cli.main(
        ["predict-compare", "--date", "2026-09-11", "--to", "2026-09-20", "--days", "10",
         "--step", "5", "--min-races", "10", "--boot", "50", "--new-from", "2026-09-16",
         "--jobs", "2", "--data-dir", str(tmp_path)]
    )  # fmt: skip
    out = capsys.readouterr().out
    result = json.loads(out)
    assert code == 0
    assert result["period"] == {"from": "2026-09-11", "to": "2026-09-20"}
    assert result["races"]["men"] == 30 and result["races"]["A"] == 30
    assert result["races"]["new"] == 15 and result["races"]["two_lines7"] == 0
    assert set(result["decisions"]) == {"size", "contest", "lead", "start"}
    assert len(result["variants"]["men"]) == 16
    assert "テスト" not in out and "racer" not in out  # aggregates only


def test_predict_compare_with_chosen_variants(tmp_path, capsys):
    import json

    from keirin import cli
    from keirin.timeutil import date_range

    write_simple_days(tmp_path, list(date_range(date(2026, 9, 1), date(2026, 9, 20))))
    args = ["predict-compare", "--date", "2026-09-11", "--to", "2026-09-20", "--days", "10",
            "--min-races", "10", "--boot", "20", "--data-dir", str(tmp_path)]  # fmt: skip
    assert cli.main([*args, "--variants", "size", "size+contest+lead+start"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert list(result["variants"]["men"]) == ["base", "size", "size+contest+lead+start"]
    assert list(result["decisions"]) == ["size"]
    assert cli.main([*args, "--variants", "nothing"]) == 1


def test_predict_compare_without_training_data(tmp_path):
    from keirin import cli

    code = cli.main(["predict-compare", "--date", "2026-09-11", "--to", "2026-09-20",
                     "--data-dir", str(tmp_path)])  # fmt: skip
    assert code == 1


# --- the predict-eval command ------------------------------------------------------------


def write_simple_days(data_dir, days):
    """Five riders a race; the better score finishes in front, except that every third race
    swaps the first two (so that the model has something to learn but is not certain)."""
    for d, day in enumerate(days):
        races = {}
        for race_no in (1, 2, 3):
            finish = [1, 2, 3, 4, 5]
            if (d * 3 + race_no) % 3 == 0:
                finish[:2] = [2, 1]
            rows = [
                full_card(car, 92.0 - 2 * car, pos, prefecture=pref)
                for car, pos, pref in zip(
                    (1, 2, 3, 4, 5), finish, ("東京", "大阪", "福岡", "宮城", "愛知"), strict=True
                )
            ]
            races[("11", race_no)] = ("Ａ級一般", rows)
        write_day(data_dir, day, races)


def test_predict_eval_command(tmp_path, capsys):
    from keirin import cli
    from keirin.timeutil import date_range

    write_simple_days(tmp_path, list(date_range(date(2026, 9, 1), date(2026, 9, 11))))
    code = cli.main(
        ["predict-eval", "--date", "2026-09-11", "--to", "2026-09-11",
         "--data-dir", str(tmp_path), "--min-races", "10"]
    )  # fmt: skip
    out = capsys.readouterr().out
    assert code == 0
    assert "2026-09-01..2026-09-10" in out  # trained on the days before --date only
    [row] = [line.split() for line in out.splitlines() if line.startswith("A ")]
    races, model_loss, uniform_loss = int(row[1]), float(row[2]), float(row[4])
    assert races == 3
    assert uniform_loss == pytest.approx(math.log(5), abs=1e-3)
    assert model_loss < uniform_loss


def test_predict_eval_trains_on_the_recent_days(tmp_path, capsys):
    from keirin import cli
    from keirin.timeutil import date_range

    write_simple_days(tmp_path, list(date_range(date(2026, 9, 1), date(2026, 9, 11))))
    code = cli.main(
        ["predict-eval", "--date", "2026-09-11", "--to", "2026-09-11", "--days", "5",
         "--data-dir", str(tmp_path), "--min-races", "10"]
    )  # fmt: skip
    assert code == 0
    assert "2026-09-06..2026-09-10" in capsys.readouterr().out


def test_predict_eval_without_training_data(tmp_path, capsys):
    from keirin import cli

    code = cli.main(["predict-eval", "--date", "2026-09-11", "--to", "2026-09-11",
                     "--data-dir", str(tmp_path)])  # fmt: skip
    assert code == 1
