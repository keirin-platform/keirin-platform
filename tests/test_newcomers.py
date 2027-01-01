import csv
import json
from datetime import date, timedelta

import pytest
from test_debut import line_rows, racer
from test_predict import params, write_day

from keirin import cli, newcomers, predict, research, storage
from keirin.debut import SPAN
from keirin.newcomers import Newcomers

OPENING = date(2026, 1, 5)  # the first day on record
MAY, JULY = date(2026, 5, 4), date(2026, 7, 1)
VETERANS = [racer(c, 50 + c, str(80 + c), c) for c in range(2, 5)]


def own_race(*numbers: int, term: str = "129") -> list[dict]:
    return [racer(c, n, term, c) for c, n in enumerate(numbers, start=1)]


def among_others(number: int, term: str = "129", place: int | None = 1) -> list[dict]:
    return [racer(1, number, term, place), *VETERANS]


def write_season(data_dir) -> None:
    """Riders 1-4 race one another in May and join the others in July; rider 1 alone races on.
    Riders 52-54 are veterans, and so are 61-63, whose first race on record is among their class
    by chance. Women 71-73 make their debut as the men do."""
    veterans = [*own_race(61, 62, 63, term="90")]
    write_day(data_dir, OPENING, {("11", 1): ("Ａ級一般", veterans)})
    write_day(data_dir, MAY, {
        ("11", 1): ("Ａ級男ア予", own_race(1, 2, 3, 4)),
        ("11", 2): ("Ｌ級女ア予", own_race(71, 72, 73, term="130")),
        ("11", 3): ("Ａ級一般", among_others(55, "70")),
    })  # fmt: skip
    for k in range(SPAN + 2):  # every other day: twelve ordinary races by July 23
        races = {("11", 1): ("Ａ級チ予選", among_others(1)), ("11", 2): ("Ｓ級一般", VETERANS)}
        write_day(data_dir, JULY + timedelta(days=2 * k), races)


def test_who_is_still_new(tmp_path):
    write_season(tmp_path)
    new = Newcomers.from_tables(tmp_path)
    men, rider = ["000052", "000053", "000054"], "000001"
    assert new.among([rider, *men], JULY)
    assert not new.among(men, JULY)
    assert not new.among([], JULY)
    # twelve ordinary races on: the score still counts the races of May, until August is out
    assert new.among([rider, *men], date(2026, 8, 31))
    assert not new.among([rider, *men], date(2026, 9, 1))
    # no ordinary race yet: new, however long ago the races among themselves were
    assert new.among(["000002", *men], date(2027, 3, 1))
    # by chance among their class in the first weeks on record; a debut of the women
    assert not new.among(["000061", *men], OPENING + timedelta(days=1))
    assert not new.among(["000071", "000072", "000073"], MAY + timedelta(days=1))


def test_a_race_of_new_riders_only(tmp_path):
    write_season(tmp_path)
    new = Newcomers.from_tables(tmp_path)
    assert new.among(["000001", "000002", "000003", "000004"], MAY)  # their very first
    assert not new.among(["000001", "000002", "000052"], MAY)  # not known on that day
    assert not new.among(["000001", "000052"], MAY - timedelta(days=1))


def test_veterans_of_one_class_are_not_new(tmp_path):
    """Of one class by chance after races among others; or long after the debut."""
    write_season(tmp_path)
    write_day(tmp_path, date(2026, 10, 1), {("11", 1): ("Ａ級一般", own_race(52, 53, 54))})
    write_day(tmp_path, date(2026, 11, 1), {("11", 1): ("Ａ級一般", own_race(1, 1001, 1002))})
    new = Newcomers.from_tables(tmp_path)
    assert not new.among(["000052", "000053", "000054"], date(2026, 10, 1))
    assert not new.among(["000052", "000061"], date(2026, 10, 2))
    assert not new.among(["000001", "000052"], date(2026, 11, 2))  # 181 days after his debut


def rows_of(data_dir, table: str, day: date) -> list[dict[str, str]]:
    return storage.read_rows(storage.table_path(data_dir, table, day))


def test_drop_new_riders_command(tmp_path, capsys):
    data, out = tmp_path / "data", tmp_path / "copy"
    write_season(data)
    day, after = JULY, date(2026, 9, 2)
    races = {("11", 1): ("Ａ級チ予選", among_others(1)), ("11", 2): ("Ｓ級一般", VETERANS),
             ("12", 1): ("Ａ級一般", VETERANS)}  # fmt: skip
    formation = [
        {**r, "venue_code": v, "formation": "1,2"}  # quoted in the file
        for v, n in (("11", 1), ("11", 2), ("12", 1))
        for r in line_rows(n, (2, 1, 1, 2), (3, 1, 2, 2))
    ]
    write_day(data, day, races, formation)
    write_day(data, after, races, formation)
    keys = [(r["venue_code"], r["race_no"]) for r in rows_of(data, "races", day)]
    payouts = [
        {"date": day.isoformat(), "venue_code": v, "race_no": n, "bet_type": "2車単", "payout": 500}
        for v, n in keys
    ]
    with storage.table_path(data, "payouts", day).open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=storage.TABLES["payouts"], lineterminator="\n")
        writer.writeheader()
        writer.writerows(payouts)
    assert cli.main(["drop-new-riders", "--data-dir", str(data), "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "000001" not in printed  # aggregates only
    result = json.loads(printed)
    # May 4, and every race of rider 1 until the end of August; the women keep theirs
    assert result["dropped"] == {"A": 1, "A3": SPAN + 2}
    assert result["races"]["S"] == SPAN + 3 and result["races"]["L"] == 1
    for table in ("entries", "lines", "payouts"):
        kept = [r for r in rows_of(data, table, day) if (r["venue_code"], r["race_no"]) != keys[0]]
        assert kept and rows_of(out, table, day) == kept
    for table in ("races", "meetings"):  # the last race of the day is still read from them
        assert rows_of(out, table, day) == rows_of(data, table, day)
    for table in storage.TABLES:  # nothing to drop: the same file
        path = storage.table_path(data, table, after)
        assert storage.table_path(out, table, after).read_bytes() == path.read_bytes()
    # what the checks read from the copy
    loaded = predict.load_races(out, day, day + timedelta(days=1))
    assert [r.race_class for r in loaded] == ["Ｓ級一般", "Ａ級一般"]
    model = predict.Model({"A": params(), "S": params()}, {}, None, None)
    counts = [
        len(research.load_line_races(d, day, day + timedelta(days=1), model)) for d in (data, out)
    ]
    assert counts == [3, 2]
    with pytest.raises(FileExistsError):  # never on top of something else
        newcomers.write_without(data, out)
    with pytest.raises(FileExistsError):
        newcomers.write_without(data, data)
