import json
from datetime import timedelta

import numpy as np
import pytest
from scipy.optimize import check_grad
from test_predict import full_card
from test_strength import FIRST

from keirin import cli, lines, linkage, predict, storage
from keirin.predict import Lines, Race

COL = linkage.COL


def members(*sizes: int) -> Lines:
    """Lines of these sizes, in order (1: a rider alone)."""
    return Lines(
        np.repeat(np.arange(len(sizes)), sizes),
        np.concatenate([np.arange(1, n + 1) for n in sizes]),
        np.repeat(sizes, sizes),
    )


def features(where: Lines, **columns) -> np.ndarray:
    x = np.zeros((len(where.line), len(predict.FEATURES)))
    for name, values in columns.items():
        x[:, COL[name]] = values
    x[:, COL["second"]] = where.pos == 2
    x[:, COL["third_plus"]] = where.pos > 2
    x[:, COL["solo"]] = where.size == 1
    return x


def test_lines_of_counts_missing_riders_as_alone():
    by_car = {
        3: {"line_no": 1, "line_pos": 1, "line_size": 2},
        1: {"line_no": 1, "line_pos": 2, "line_size": 2},
    }
    where = predict.lines_of([1, 2, 3, 4], by_car)
    assert where.line.tolist() == [0, 1, 0, 2]
    assert where.pos.tolist() == [2, 1, 1, 1] and where.size.tolist() == [2, 1, 2, 1]


def test_where_the_riders_ride_seen_from_the_first_two():
    where = members(3, 2, 1)  # rows 0 1 2 | 3 4 | 5
    b = linkage.pack([(features(where), where)] * 3)
    seen = linkage.after_first(b, np.array([0, 1, 2]))
    names = ["behind_leader", "behind", "ahead", "far_behind", "far_ahead"]
    found = [{(names[k], int(i)) for i, k in zip(*np.nonzero(race), strict=True)} for race in seen]
    assert found == [
        {("behind_leader", 1), ("far_behind", 2)},
        {("behind", 2), ("ahead", 0)},
        {("ahead", 1), ("far_ahead", 0)},
    ]
    third = linkage.after_second(b, np.array([0, 3, 1]), np.array([1, 0, 2]))
    names = ["both", "both_led", "first+1", "first-1", "first_far", "second+1", "second-1",
             "second_far"]  # fmt: skip
    found = [{(names[k], int(i)) for i, k in zip(*np.nonzero(race), strict=True)} for race in third]
    assert found == [
        # the first two themselves are out of the running, whatever their row says
        {("both", 0), ("both", 1), ("both", 2), ("both_led", 0)},
        {("first+1", 4), ("second+1", 1), ("second_far", 2)},
        {("both", 0), ("both", 1), ("both", 2), ("both_led", 0)},
    ]


def test_contested_places_and_riders_alone_have_no_relation():
    where = Lines(np.array([0, 0, 0, 1]), np.array([1, 2, 2, 1]), np.array([3, 3, 3, 1]))
    b = linkage.pack([(features(where), where)])
    seen = linkage.after_first(b, np.array([1]))[0]
    assert seen[0].tolist() == [0, 0, 1, 0, 0]  # the leader, ahead of both rivals
    assert not seen[1:].any()
    assert not linkage.after_first(b, np.array([3]))[0].any()


def test_given_lead_marks_the_line_and_its_rivals():
    where = members(3, 2, 1)
    b = linkage.pack([(features(where, rating=[1, 2, 3, 4, 5, 6]), where)] * 2)
    first, alone = linkage.given_lead(b, np.array([0, 2]))
    assert first[:, :5].T.tolist() == [
        [1, 0, 0, 0, 0, 0], [0, 1, 0, 0, 0, 0], [0, 0, 1, 0, 0, 0], [0] * 6, [0, 0, 0, 1, 0, 0],
    ]  # fmt: skip
    assert first[0, 5] == 1 and first[0, 7] == 1 and first[1, 8] == 2  # size - 2, ratings
    assert alone[:, 3].tolist() == [0, 0, 0, 0, 0, 1]
    assert alone[:, 4].tolist() == [1, 0, 0, 1, 0, 0]


def simulate(n: int, *, link: float = 0.0, lead: float = 0.0, seed: int = 0) -> list[Race]:
    """Seven riders of random strength in random lines. `lead`: the line whose leader has the
    most B takes the lead more often, and gains by it; `link`: the riders of the winner's
    line follow."""
    rng = np.random.default_rng(seed)
    out = []
    for k in range(n):
        where = members(*[(3, 2, 2), (3, 3, 1), (4, 2, 1), (2, 2, 2, 1)][k % 4])
        score, back = rng.normal(0, 2, 7), rng.normal(1, 0.7, 7)
        x = features(where, score=score, back=back)
        heads = np.flatnonzero(where.pos == 1)
        took = heads[np.argmax(2 * back[heads] + rng.gumbel(size=len(heads)))]
        u = 0.4 * score + lead * (where.line == where.line[took])
        order, left = [], np.ones(7, bool)
        for _ in range(3):
            if order:
                u = np.where(where.line == where.line[order[0]], u + link * (len(order) == 1), u)
            pick = int(np.argmax(np.where(left, u + rng.gumbel(size=7), -np.inf)))
            order.append(pick)
            left[pick] = False
        day = FIRST + timedelta(days=k * 60 // n)
        out.append(Race("A", x, tuple(order), day, lines=where, lead=int(took), earlier=0))
    return out


def test_gradient_of_the_order():
    races = simulate(40, link=1.0, lead=1.0)
    b = linkage.pack([(r.x, r.lines) for r in races])
    order = np.array([r.order for r in races])
    given = linkage.given_lead(b, b.line[np.arange(40), [r.lead for r in races]])
    for extra, link in ((None, True), (given, False), (given, True)):
        objective, ends, *_ = linkage.order_objective(b, order, extra, link)
        w = np.random.default_rng(1).normal(0, 0.3, ends[-1] + 2)
        error = check_grad(lambda v, f=objective: f(v)[0], lambda v, f=objective: f(v)[1], w)
        assert error < 1e-4


def test_without_the_two_parts_it_is_the_model_of_today():
    races = simulate(600)
    today = predict.fit(races)
    same = linkage.fit(races, link=False, lead=False)
    b = linkage.pack([(r.x, r.lines) for r in races[:20]])
    orders = same.orders(b)
    for r, o in zip(races[:20], orders, strict=True):
        np.testing.assert_allclose(
            o, predict.top3_order_probabilities(today.params["A"], r.x), atol=2e-3
        )


def test_the_chances_add_up_and_do_not_depend_on_the_company():
    model = linkage.fit(simulate(400, link=1.0, lead=1.0), link=True, lead=True)
    wide = members(3, 3, 2, 1)
    races = [(r.x, r.lines) for r in simulate(6, seed=5)] + [(features(wide), wide)]
    b = linkage.pack(races)
    orders, leads = model.orders(b), model.leads(b)
    np.testing.assert_allclose(leads.sum(axis=1), 1)
    np.testing.assert_allclose(orders.sum(axis=(1, 2, 3)), 1)
    p = linkage.places(orders)
    np.testing.assert_allclose(p.sum(axis=1), [[1, 2, 3]] * 7)
    assert not p[0, 7:].any()  # no rider there
    for k, race in enumerate(races):
        alone = model.orders(linkage.pack([race]))[0]
        n = len(race[0])
        np.testing.assert_allclose(orders[k, :n, :n, :n], alone, atol=1e-12)


def test_the_link_finds_the_line_that_follows_the_winner():
    model = linkage.fit(simulate(3000, link=1.5), link=True, lead=False)
    plain = linkage.fit(simulate(3000, link=0.0), link=True, lead=False)
    # ahead of and behind the winner alike in the simulation
    np.testing.assert_allclose(model.order.second, 1.5, atol=0.45)
    np.testing.assert_allclose(plain.order.second, 0.0, atol=0.45)
    fresh = simulate(1500, link=1.5, seed=9)
    b = linkage.pack([(r.x, r.lines) for r in fresh])
    said = linkage.same_line_first_two(model.orders(b), b.line).sum(axis=1).mean()
    was = np.mean([r.lines.line[r.order[0]] == r.lines.line[r.order[1]] for r in fresh])
    assert said == pytest.approx(was, abs=0.04)
    today = predict.fit(simulate(3000, link=1.5)).params["A"]
    unlinked = [
        linkage.same_line_first_two(
            predict.top3_order_probabilities(today, r.x)[None], r.lines.line[None]
        ).sum()
        for r in fresh
    ]
    assert np.mean(unlinked) < was - 0.1


def test_the_lead_is_learned_from_who_took_the_back():
    model = linkage.fit(simulate(2000, lead=1.5), link=False, lead=True)
    fresh = simulate(800, lead=1.5, seed=3)
    b = linkage.pack([(r.x, r.lines) for r in fresh])
    leads = model.leads(b)
    took = np.array([r.lines.line[r.lead] for r in fresh])
    assert (leads.argmax(axis=1) == took).mean() > 0.6
    assert leads[np.arange(800), took].mean() > 0.5
    given = model.order.line1[-linkage.N_GIVEN :]
    assert given[0] - given[4] > 0.8  # leading the race against leading a line behind


def write_meetings(data_dir, days: int, seed: int = 0) -> None:
    """A級 races of seven in lines of 3, 2 and 2: the line whose leader has the most B takes
    it, and the 番手 follows the winner."""
    rng = np.random.default_rng(seed)
    where = members(3, 2, 2)
    for d in range(days):
        day = FIRST + timedelta(days=d)
        key = {"date": day.isoformat(), "venue_code": "11"}
        entries, races, formation = [], [], []
        for no in range(1, 13):
            back = rng.integers(0, 12, 7)
            u = 0.8 * (where.line == where.line[[0, 3, 5]][np.argmax(back[[0, 3, 5]])])
            took = [0, 3, 5][int(np.argmax(back[[0, 3, 5]]))]
            first = int(np.argmax(u + rng.gumbel(size=7)))
            near = 2.5 * (
                (where.line == where.line[first]) & (abs(where.pos - where.pos[first]) == 1)
            )
            rest = np.argsort(-(u + near + rng.gumbel(size=7)))
            finish = {first: 1} | {int(i): p for p, i in enumerate(rest[rest != first], start=2)}
            entries += [
                {**key, "race_no": no, **full_card(i + 1, 85.0, finish[i], back=int(back[i]),
                 bh="B" if i == took else "", racer_id=f"{d % 5 * 7 + i + 1:06d}")}
                for i in range(7)
            ]  # fmt: skip
            races.append({**key, "race_no": no, "race_class": "Ａ級一般", "entries": 7})
            formation += [
                {**key, "race_no": no, "car_no": i + 1, "line_no": int(where.line[i]) + 1,
                 "line_pos": int(where.pos[i]), "line_size": int(where.size[i])}
                for i in range(7)
            ]  # fmt: skip
        meeting = {**key, "day_label": "初日", "grade": "F2"}
        storage.write_tables(
            data_dir, day, {"meetings": [meeting], "races": races, "entries": entries}
        )
        path = storage.table_path(data_dir, "lines", day)
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [",".join(lines.COLUMNS)]
        rows += [",".join(str(r.get(c, "")) for c in lines.COLUMNS) for r in formation]
        path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def test_load_races_reads_the_lines_and_the_back(tmp_path):
    write_meetings(tmp_path, days=1)
    races = predict.load_races(tmp_path)
    assert len(races) == 12
    for r in races:
        assert r.lines.line.tolist() == [0, 0, 0, 1, 1, 2, 2]
        assert r.lines.pos.tolist() == [1, 2, 3, 1, 2, 1, 2] and r.lead in (0, 3, 5)


def test_predict_linkage_command(tmp_path, capsys):
    write_meetings(tmp_path, days=40)
    day = [(FIRST + timedelta(days=d)).isoformat() for d in range(40)]
    argv = ["predict-linkage", "--date", day[28], "--to", day[39], "--days", "28", "--step", "6",
            "--min-races", "50", "--boot", "100", "--jobs", "2", "--new-from", day[34],
            "--data-dir", str(tmp_path)]  # fmt: skip
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    result = json.loads(out)
    assert "000001" not in out
    assert result["races"]["men"] == 144 and result["races"]["longest_3"] == 144
    assert result["decisions"]["link"]["measure"] == "brier_top3"
    linked = result["linked"]["men"]
    assert linked["link"]["change"] < -0.1  # the order knows who follows
    assert abs(linked["link"]["first_two"] - linked["first_two_seen"]) < 0.12
    assert linked["base"]["first_two"] < linked["link"]["first_two"] - 0.1
    lead = result["lead"]["men"]
    assert lead["races"] == 144 and lead["log_loss"] < lead["log_loss_even"] - 0.3


def entry(change, ci, halves=(-1.0, -1.0)):
    return {"value": 1.0, "change": change, "ci95": list(ci), "halves": list(halves)}


@pytest.mark.parametrize(
    ("top3", "win", "s", "expected"),
    [
        ((-0.001, (-0.0015, -0.0006)), (-0.001, 0.001), (-0.002, 0.001), "入れる"),
        ((-0.001, (-0.0015, -0.0006)), (0.001, 0.003), (-0.002, 0.001), "保留"),  # wins worse
        ((-0.001, (-0.0015, -0.0006)), (-0.001, 0.001), (0.0001, 0.001), "保留"),  # S級 worse
        ((-0.0002, (-0.0004, 0.0001)), (-0.001, 0.001), (-0.002, 0.001), "入れない"),
        ((-0.0006, (-0.0013, 0.0001)), (-0.001, 0.001), (-0.002, 0.001), "保留"),
    ],
)
def test_judge(top3, win, s, expected):
    men = {
        "brier_top3": entry(*top3),
        "brier_top2": entry(0.0, (-0.1, 0.1)),
        "log_loss": entry(0.0, win),
    }
    by_segment = {
        "men": {"link": men},
        "A": {"link": {"brier_top3": entry(-0.001, (-0.002, 0.0))}},
        "S": {"link": {"brier_top3": entry(0.0, s)}},
    }
    result = linkage.judge(by_segment, "link", "link")
    assert result["decision"] == expected and result["practical"] == 0.0005


def test_the_result_of_a_race_does_not_reach_its_prediction():
    races = simulate(400, link=1.0, lead=1.0)
    start, end = FIRST + timedelta(days=45), FIRST + timedelta(days=60)
    options = {"days": 45, "step": 15, "min_races": 50, "jobs": 1}
    first = linkage.walk_forward(races, start, end, **options)
    swapped = [
        r if r.day < start else Race(r.group, r.x, r.order[::-1], r.day, lines=r.lines, lead=0)
        for r in races
    ]
    again = linkage.walk_forward(swapped, start, end, **options)
    assert len(first) == len(again) > 50
    for a, b in zip(first, again, strict=True):
        for name in ("base", "link", "link+two_stage"):
            np.testing.assert_array_equal(a.scored.probs[name], b.scored.probs[name])
        np.testing.assert_array_equal(a.leads, b.leads)
