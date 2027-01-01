import json
from dataclasses import replace
from datetime import timedelta

import numpy as np
import pytest
from test_linkage import simulate, write_meetings
from test_strength import FIRST

from keirin import cli, linkage, upper
from keirin.predict import FEATURES, Race

COL = {name: i for i, name in enumerate(FEATURES)}


@pytest.mark.parametrize(
    ("name", "is_upper", "is_final"),
    [
        ("Ａ級決勝", True, True), ("Ａ級チ決勝", True, True), ("Ｓ級特選", True, False),
        ("Ａ級初特選", True, False), ("Ａ級チ選抜", True, False), ("Ｓ級特秀", True, False),
        ("Ｓ級準決勝", False, False), ("Ａ級チ準決", False, False), ("Ａ級特予選", False, False),
        ("Ｓ級特選予", False, False), ("Ａ級一般", False, False), ("", False, False),
    ],
)  # fmt: skip
def test_which_races_are_for_the_better_riders(name, is_upper, is_final):
    assert (upper.is_upper(name), upper.is_final(name)) == (is_upper, is_final)


def test_every_version_marks_the_places_of_its_own_races():
    races = named(simulate(8), ("Ａ級決勝", "Ａ級一般"))
    found = upper.versions(races, np.random.default_rng(0))
    width = len(FEATURES)
    for name, version in found.items():
        assert all(r.x.shape == (7, width + 3) for r in version)
        for before, r in zip(races, version, strict=True):
            np.testing.assert_array_equal(r.x[:, :width], before.x)
            pos = np.stack([r.lines.pos == 2, r.lines.pos > 2, r.lines.size == 1], axis=1)
            marked = r.x[:, width:].any()
            np.testing.assert_array_equal(r.x[:, width:], pos * marked)
            if name != "shuffled":
                assert marked == (name == "upper" and r.race_class == "Ａ級決勝")
    assert sum(r.x[:, width:].any() for r in found["shuffled"]) == 4


def named(races: list[Race], names: tuple[str, ...]) -> list[Race]:
    """The races called `names` in turn."""
    return [replace(r, race_class=names[k % len(names)]) for k, r in enumerate(races)]


def with_seconds(n: int, gain: float, seed: int = 0) -> list[Race]:
    """Races where the 番手 is better by `gain` in a 特選 or a 決勝, and worse elsewhere."""
    rng, out = np.random.default_rng(seed), []
    for r in named(
        simulate(n, seed=seed), ("Ａ級特選", "Ａ級一般", "Ａ級決勝", "Ａ級予選", "Ａ級一般")
    ):
        sign = 1 if upper.is_upper(r.race_class) else -1
        u = 0.4 * r.x[:, COL["score"]] + sign * gain * (r.lines.pos == 2)
        order = tuple(int(i) for i in np.argsort(-(u + rng.gumbel(size=7)))[:3])
        out.append(replace(r, order=order))
    return out


OPTIONS = {"days": 45, "step": 15, "min_races": 50, "jobs": 1, "score": upper._score_block}
START, END = FIRST + timedelta(days=45), FIRST + timedelta(days=60)


def test_the_places_that_weigh_differently_are_found_and_the_shuffled_mark_is_not():
    scored = linkage.walk_forward(with_seconds(1600, 0.8), START, END, **OPTIONS)
    assert len(scored) == 400
    result = upper.summarise(scored, new_from=None, n_boot=300)
    change = {n: v["log_loss"] for n, v in result["against_now"]["men"].items()}
    assert result["decisions"]["upper"]["decision"] == "入れる"
    assert change["upper"]["ci95"][1] < 0 and change["upper"]["change"] < -0.03
    assert change["shuffled"]["change"] > -0.01
    assert result["decisions"]["final_link"]["against"] == "upper"
    wins = result["position_wins"]["upper"]
    assert wins["now"]["second"]["ci95"][0] > 0  # more than the model without the mark says
    assert abs(wins["upper"]["second"]["per_race"]) < wins["now"]["second"]["per_race"] / 2
    assert result["races"]["upper"] == result["races"]["finals"] + result["races"]["special"] == 160


def test_a_weaker_link_in_the_finals_is_found():
    """Every second race is a final, where nobody follows the winner."""
    follow, alone = simulate(900, link=1.5, seed=1), simulate(900, seed=2)
    races = named(
        [b if k % 2 else a for k, (a, b) in enumerate(zip(follow, alone, strict=True))],
        ("Ａ級一般", "Ａ級決勝"),
    )
    scored = linkage.walk_forward(races, START, END, **OPTIONS)
    found = upper.final_link(scored, "now", n_boot=200)
    assert 100 < found["finals"] < 120 and found["decision"] == "入れる"
    assert found["scale"] == 0.5 and found["gain"] > 0.02  # the least multiplier tried
    same = named(follow, ("Ａ級一般", "Ａ級決勝"))
    scored = linkage.walk_forward(same, START, END, **OPTIONS)
    found = upper.final_link(scored, "now", n_boot=200)
    assert found["ci95"][0] < 1 < found["ci95"][1] and found["decision"] != "入れる"
    for r in scored:  # at 1.0 it is the model itself
        if r.link_loss is not None:
            one = r.link_loss["upper"][np.flatnonzero(upper.SCALES == 1.0)[0]]
            assert one == pytest.approx(r.linked.order_loss["upper"])


def test_best_scale_reads_between_the_ones_tried():
    curve = (upper.SCALES - 0.93) ** 2
    assert upper.best_scale(curve) == pytest.approx(0.93)
    both = np.stack([curve, (upper.SCALES - 3) ** 2, (upper.SCALES + 1) ** 2])
    np.testing.assert_allclose(upper.best_scale(both), [0.93, 1.5, 0.5])
    assert upper.best_scale(np.zeros(len(upper.SCALES))) <= upper.SCALES[-1]


@pytest.mark.parametrize(
    ("value", "ci", "halves", "expected"),
    [
        (0.80, (0.72, 0.90), (0.78, 0.83), "入れる"),
        (0.93, (0.89, 0.98), (0.92, 0.94), "入れない"),  # too small to matter
        (0.93, (0.85, 1.01), (0.90, 0.96), "保留"),
        (0.92, (0.85, 0.99), (0.90, 0.94), "保留"),  # weaker, by less than the practical size
        (0.80, (0.62, 0.98), (0.60, 1.02), "保留"),  # one half only
        (1.20, (1.05, 1.35), (1.10, 1.30), "入れない"),
    ],
)
def test_decide_link(value, ci, halves, expected):
    assert upper.decide_link(value, ci, halves) == expected


def test_the_result_of_a_race_does_not_reach_its_prediction():
    races = with_seconds(300, 0.5)
    swapped = [
        r if r.day < START else Race(r.group, r.x, r.order[::-1], r.day,
                                     race_class=r.race_class, lines=r.lines, lead=0)
        for r in races
    ]  # fmt: skip
    first, again = (linkage.walk_forward(x, START, END, **OPTIONS) for x in (races, swapped))
    assert len(first) == len(again) > 50
    for a, b in zip(first, again, strict=True):
        for name in ("now", "upper"):
            np.testing.assert_array_equal(a.linked.scored.probs[name], b.linked.scored.probs[name])


def test_predict_upper_command(tmp_path, capsys):
    write_meetings(tmp_path, days=40, names=("Ａ級一般", "Ａ級特選", "Ａ級決勝", "Ａ級チ予選"))
    day = [(FIRST + timedelta(days=d)).isoformat() for d in range(40)]
    argv = ["predict-upper", "--date", day[28], "--to", day[39], "--days", "28", "--step", "6",
            "--min-races", "50", "--boot", "100", "--jobs", "2", "--new-from", day[34],
            "--data-dir", str(tmp_path)]  # fmt: skip
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    result = json.loads(out)
    assert "000001" not in out
    races = result["races"]
    assert (races["men"], races["finals"], races["special"], races["challenge"]) == (
        144,
        36,
        36,
        36,
    )
    assert result["added_features"] == ["second_upper", "third_upper", "solo_upper"]
    assert result["decisions"]["upper"]["practical"] == 0.001
    assert result["decisions"]["final_link"]["finals"] == 36
    assert set(result["against_now"]["men"]) == {"now", "shuffled", "upper"}
    assert set(result["pairs"]["finals"]) == {"seen", "now", "shuffled", "upper"}
