from datetime import date, timedelta

import pytest
from test_predict import full_card

from keirin import form, storage

DAY = date(2026, 9, 4)  # a Friday


def test_residuals_against_the_ratings():
    even = form.residuals({"a": 1, "b": 2, "c": 3}, {"a": 0.0, "b": 0.0, "c": 0.0})
    assert even == pytest.approx({"a": 0.5, "b": 0.0, "c": -0.5})
    # Everybody expected b to win: beating b is worth more, and b did badly.
    known = form.residuals({"a": 1, "b": 2, "c": 3}, {"a": 0.0, "b": 2.0, "c": 0.0})
    assert known["a"] > 0.5 and known["b"] < -0.3
    assert sum(known.values()) == pytest.approx(0)
    # no rating: as low as the lowest; a dead heat is half a win; no place: left out
    odd = form.residuals({"a": 1, "b": 1, "c": None}, {"a": 1.0})
    assert odd == pytest.approx({"a": 0.0, "b": 0.0})
    assert form.residuals({"a": 1, "b": None}, {}) == {}


def test_totals_add_up_the_earlier_races():
    races = [{"a": 1, "b": 2}, {"a": 1, "c": 2}, {"b": None, "c": 1, "d": 2}]
    totals = form.totals(races, {})
    assert totals["a"] == pytest.approx((1.0, 0.0))
    assert totals["b"] == pytest.approx((-0.5, 1.0))  # second, then did not finish
    assert totals["c"] == pytest.approx((0.0, 0.0))
    assert form.totals([], {}) == {}


def test_places_of_entries():
    rows = [
        full_card(1, 90, 2),
        full_card(2, 88, 1),
        full_card(3, 86, None, notes="落車棄権"),
        full_card(4, 84, None, notes="欠場"),
    ]
    assert form.places_of(rows) == {"000001": 2, "000002": 1, "000003": None}
    assert form.places_of([full_card(c, 90, None) for c in (1, 2, 3)]) == {}  # called off


def rider(number: int, *results: tuple[str, str]) -> dict:
    return {
        "sensyuRegistNo": f"{number:06d}",
        "konResultInfoSubData": {
            "resultInfoSubData": [
                {"imgTyakuiName": name, "kkrParameter": token} for name, token in results
            ]
        },
    }


def test_card_races_share_a_token():
    cards = [
        {"sensyuTypeInfo": [rider(1, ("1", "x"), ("2", "z")), rider(2, ("落", "x"), ("1", "y"))]},
        {"sensyuTypeInfo": [rider(3, ("2", "x"), ("2", "y")), rider(4, ("2補", ""), ("1", "z"))]},
        {"sensyuTypeInfo": [rider(5, ("未", "w")), {"sensyuRegistNo": "000006"}]},
    ]
    assert form.card_races(cards) == [
        {"000001": 1, "000002": None, "000003": 2},
        {"000001": 2, "000004": 1},
        {"000002": 1, "000003": 2},
    ]
    assert form.card_races([]) == []


def meeting(venue: str, label: str) -> dict:
    return {"venue_code": venue, "day_label": label}


def test_meetings_keep_the_races_of_the_current_meeting():
    run = form.Meetings()
    run.open(DAY, [meeting("11", "初日"), meeting("22", "2日目")])
    assert run.earlier("11") == (0, [])
    run.add("11", {"a": 1, "b": 2})
    run.add("11", {})  # called off
    run.open(DAY + timedelta(days=2), [meeting("11", "2日目")])  # a day later than planned
    assert run.earlier("11") == (1, [{"a": 1, "b": 2}])
    run.open(DAY + timedelta(days=3), [meeting("11", "初日")])  # the next meeting of the venue
    assert run.earlier("11") == (0, [])
    run.add("11", {"c": 1, "d": 2})
    run.open(DAY + timedelta(days=9), [meeting("11", "2日目")])  # too late to belong together
    assert run.earlier("11") == (0, []) and run.earlier("99") == (0, [])


def write_meeting(data_dir, first: date, days: list[list[dict]], venue: str = "11") -> None:
    """One A級 race a day of the same meeting."""
    for k, rows in enumerate(days):
        day = first + timedelta(days=k)
        key = {"date": day.isoformat(), "venue_code": venue}
        storage.write_tables(
            data_dir,
            day,
            {
                "meetings": [{**key, "day_label": "初日" if k == 0 else f"{k + 1}日目"}],
                "races": [{**key, "race_no": 1, "race_class": "Ａ級一般", "entries": len(rows)}],
                "entries": [{**key, "race_no": 1, **r} for r in rows],
            },
        )


def three_days() -> list[list[dict]]:
    return [
        [full_card(1, 90, 3), full_card(2, 88, 1), full_card(3, 86, 2)],
        [full_card(1, 90, 1), full_card(2, 88, None, notes="落車棄権"), full_card(3, 86, 2),
         full_card(4, 84, 3)],
        [full_card(1, 90, 1), full_card(2, 88, 2), full_card(3, 86, 3)],
    ]  # fmt: skip


def test_table_races_are_those_of_the_days_before(tmp_path):
    write_meeting(tmp_path, DAY - timedelta(days=3), three_days())  # the meeting before
    write_meeting(tmp_path, DAY, three_days())
    assert form.table_races(tmp_path, DAY, "11") == []
    first = {"000001": 3, "000002": 1, "000003": 2}
    assert form.table_races(tmp_path, DAY + timedelta(days=1), "11") == [first]
    assert form.table_races(tmp_path, DAY + timedelta(days=2), "11") == [
        first,
        {"000001": 1, "000002": None, "000003": 2, "000004": 3},
    ]
    assert form.table_races(tmp_path, DAY + timedelta(days=2), "22") == []
