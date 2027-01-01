import math
from datetime import date
from pathlib import Path

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402
from test_score import write_entries  # noqa: E402

from keirin.timeutil import date_range  # noqa: E402

SCRIPT = str(Path(__file__).with_name("viewer_script.py"))


def run_app(tmp_path, monkeypatch) -> AppTest:
    monkeypatch.setenv("KEIRIN_TEST_DATA_DIR", str(tmp_path))
    at = AppTest.from_file(SCRIPT, default_timeout=30)
    at.run()
    assert not at.exception, at.exception
    return at


def frame_with(at: AppTest, column: str):
    """The table that has `column` (tabs make the order of the tables a layout detail)."""
    return next(d.value for d in at.dataframe if column in d.value.columns)


def test_live_card_shows_corrected_score(tmp_path, monkeypatch):
    for d in date_range(date(2025, 10, 1), date(2026, 1, 9)):
        write_entries(tmp_path, d, [])
    write_entries(
        tmp_path,
        date(2025, 12, 1),
        [{"racer_id": "000001", "car_no": 1, "class": "A1", "finish_pos": 1}],
    )
    at = run_app(tmp_path, monkeypatch)

    assert at.selectbox[0].value == "99"
    frame = at.dataframe[0].value
    first = frame[frame["車"] == 1].iloc[0]
    assert first["選手"] == "山田 一郎"
    assert first["級班"] == "A1→S2"
    assert first["競走得点"] == pytest.approx(90.25)
    assert first["補正得点"] == pytest.approx(96.43)
    assert first["補正"] == pytest.approx(6.18)
    assert first["他級走/走数"] == "1/1"
    assert not at.warning  # the whole window is collected


def test_incomplete_window_warns(tmp_path, monkeypatch):
    at = run_app(tmp_path, monkeypatch)
    assert at.warning and "収集されていません" in at.warning[0].value


def test_day_buttons_move_the_date(tmp_path, monkeypatch):
    at = run_app(tmp_path, monkeypatch)
    at.sidebar.button[2].click().run()  # 翌日
    assert at.session_state["day"] == date(2026, 1, 11)
    at.sidebar.button[1].click().run()  # 今日
    assert at.session_state["day"] == date(2026, 1, 10)


def test_keirin_jp_failure_is_shown_instead_of_hanging(tmp_path, monkeypatch):
    monkeypatch.setenv("KEIRIN_TEST_FAIL", "1")
    at = run_app(tmp_path, monkeypatch)
    assert at.error and "KEIRIN.JP から取得できませんでした" in at.error[0].value


def test_result_tab(tmp_path, monkeypatch):
    at = run_app(tmp_path, monkeypatch)
    assert any("結果はまだありません" in i.value for i in at.info)

    monkeypatch.setenv("KEIRIN_TEST_FINISHED", "1")
    at = run_app(tmp_path, monkeypatch)
    order = frame_with(at, "決まり手")
    assert list(order["車"]) == [2, 1, 3]  # finishers first, the disqualified rider last
    assert list(order["決まり手"])[:2] == ["差し", "逃げ"]
    payouts = frame_with(at, "払戻金")
    assert list(payouts["払戻金"]) == ["1,230円", "150円", "320円"]
    assert any("天候 晴" in m.value for m in at.markdown)


def test_position_label():
    from keirin.lines import position_label

    def info(pos, size, contested=False):
        return {"line_no": 1, "line_pos": pos, "line_size": size, "contested": contested}

    assert position_label(info(1, 3)) == "先頭"
    assert position_label(info(2, 3, True)) == "番手（競り）"
    assert position_label(info(4, 4)) == "4番手"
    assert position_label(info(1, 1)) == "単騎"
    assert position_label(None) == ""


def test_formation_is_shown(tmp_path, monkeypatch):
    monkeypatch.setenv("KEIRIN_TEST_NINFO", "1")
    at = run_app(tmp_path, monkeypatch)
    assert any("並び: 2 / (13)（細切れ）" in c.value for c in at.caption)
    assert any("競り" in m.value for m in at.markdown)  # stacked badges of the contest
    frame = at.dataframe[0].value
    # "2 / (13)": car 2 alone, cars 1 and 3 contest the head of the other line.
    assert list(frame.sort_values("車")["位置"]) == ["先頭（競り）", "単騎", "先頭（競り）"]


def prediction_frame(at: AppTest):
    return frame_with(at, "1着")


def test_prediction_tab(tmp_path, monkeypatch):
    at = run_app(tmp_path, monkeypatch)
    frame = prediction_frame(at)
    assert list(frame.columns) == ["車", "選手", "位置", "競走得点", "1着", "2着以内", "3着以内"]
    # The test model weighs the score only: 90.25 / 90.25 / none (87.25) -> 1 / 1 / -2.
    e = math.e
    assert list(frame["車"]) == [1, 2, 3]  # most likely winner first
    assert list(frame["1着"]) == pytest.approx(
        [100 * e / (2 * e + e**-2), 100 * e / (2 * e + e**-2), 100 * e**-2 / (2 * e + e**-2)]
    )
    assert list(frame["3着以内"]) == pytest.approx([100, 100, 100])
    # No formation published: lines are guessed (three regions, so everyone alone).
    assert list(frame["位置"]) == ["単騎", "単騎", "単騎"]
    assert any("府県" in c.value for c in at.caption)
    assert any("得点のない選手" in c.value and "3番" in c.value for c in at.caption)


def test_prediction_uses_the_published_formation(tmp_path, monkeypatch):
    monkeypatch.setenv("KEIRIN_TEST_NINFO", "1")
    at = run_app(tmp_path, monkeypatch)
    frame = prediction_frame(at)
    assert dict(zip(frame["車"], frame["位置"], strict=True)) == {
        1: "先頭（競り）", 2: "単騎", 3: "先頭（競り）",
    }  # fmt: skip
    assert not any("府県" in c.value for c in at.caption)


def test_prediction_reads_the_days_before_from_the_card(tmp_path, monkeypatch):
    first = run_app(tmp_path, monkeypatch)
    assert not any("今開催" in c.value for c in first.caption)
    monkeypatch.setenv("KEIRIN_TEST_SECOND_DAY", "1")
    at = run_app(tmp_path, monkeypatch)
    frame = prediction_frame(at)
    win = dict(zip(frame["車"], frame["1着"], strict=True))
    assert win[2] / win[1] == pytest.approx(math.e)  # same score, forms of +0.5 and -0.5
    assert any("今開催の前の日までの着順" in c.value for c in at.caption)


def test_prediction_says_whose_rating_is_raised(tmp_path, monkeypatch):
    first = run_app(tmp_path, monkeypatch)
    assert not any("デビューしたばかり" in c.value for c in first.caption)
    monkeypatch.setenv("KEIRIN_TEST_DEBUT", "1")
    at = run_app(tmp_path, monkeypatch)
    frame = prediction_frame(at)
    win = dict(zip(frame["車"], frame["1着"], strict=True))
    assert win[1] / win[2] == pytest.approx(math.exp(2))  # the same score, a rise of 2
    assert any("デビューしたばかりの新人（1番 山田 一郎）" in c.value for c in at.caption)


def test_prediction_shows_the_chances_of_the_lines(tmp_path, monkeypatch):
    monkeypatch.setenv("KEIRIN_TEST_LINKED", "1")
    monkeypatch.setenv("KEIRIN_TEST_NINFO", "1")
    at = run_app(tmp_path, monkeypatch)
    frame = frame_with(at, "主導権を取る")
    assert list(frame.columns) == ["ライン", "主導権を取る", "1着が出る", "1・2着を占める"]
    assert set(frame["ライン"]) == {"(1・3)", "2"}  # cars 1 and 3 fight for the same place
    chances = frame.set_index("ライン")
    assert chances.loc["(1・3)", "主導権を取る"] == pytest.approx(200 / 3)
    assert chances["1着が出る"].sum() == pytest.approx(100)
    assert math.isnan(chances.loc["2", "1・2着を占める"])  # a rider alone cannot
    assert any("残り半周" in c.value for c in at.caption)
    assert prediction_frame(at)["1着"].sum() == pytest.approx(100)


def test_guessed_lines_have_no_table_of_lines(tmp_path, monkeypatch):
    monkeypatch.setenv("KEIRIN_TEST_LINKED", "1")
    at = run_app(tmp_path, monkeypatch)
    assert any("推定した並び" in c.value for c in at.caption)
    assert not any("主導権を取る" in d.value.columns for d in at.dataframe)


def test_prediction_shows_the_finish_after_the_race(tmp_path, monkeypatch):
    monkeypatch.setenv("KEIRIN_TEST_FINISHED", "1")
    at = run_app(tmp_path, monkeypatch)
    frame = prediction_frame(at)
    assert dict(zip(frame["車"], frame["着"], strict=True)) == {1: "2", 2: "1", 3: "失"}


def test_prediction_without_a_model(tmp_path, monkeypatch):
    monkeypatch.setenv("KEIRIN_TEST_NO_MODEL", "1")
    at = run_app(tmp_path, monkeypatch)
    assert not any("1着" in d.value.columns for d in at.dataframe)
    assert any("予想" in i.value for i in at.info)


def test_prediction_model_failure_is_shown(tmp_path, monkeypatch):
    monkeypatch.setenv("KEIRIN_TEST_MODEL_FAILS", "1")
    at = run_app(tmp_path, monkeypatch)  # no exception escapes
    assert any("予想モデル" in e.value for e in at.error)
    assert frame_with(at, "補正得点") is not None  # the card is still shown


def test_youtube_key_from_env(monkeypatch):
    from keirin.viewer import youtube_key

    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    assert youtube_key() is None
    monkeypatch.setenv("YOUTUBE_API_KEY", "env-key")
    assert youtube_key() == "env-key"
