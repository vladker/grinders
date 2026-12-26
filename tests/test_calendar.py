from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from tgkanban import board, lifecycle
from tgkanban.db import connect, migrate, tx

MSK = ZoneInfo("Europe/Moscow")
NY = ZoneInfo("America/New_York")
USER = 1


def _ts(year: int, month: int, day: int, hour: int = 10, minute: int = 0, tz: ZoneInfo = MSK) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=tz).timestamp())


def _date(ts: int, tz: ZoneInfo = MSK) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M")


@pytest.fixture
def conn():
    c = connect(":memory:")
    migrate(c)
    board.ensure_user(c, USER, "root", "Root")
    with tx(c):
        board.create_area(c, "Разработка", USER)
    return c


def test_calendar_defaults(conn):
    calendar = lifecycle.work_calendar(conn, USER)
    assert calendar == {
        "tz": "Europe/Moscow",
        "weekdays": [1, 2, 3, 4, 5],
        "holidays": [],
        "work_start": "09:00",
        "work_end": "18:00",
    }


def test_strings_and_junk_are_parsed(conn):
    board.set_setting(conn, "weekdays", "2,3,4,5,6,8", scope="user", scope_id=USER)
    board.set_setting(conn, "holidays", ["2026-12-11", "bad"], scope="user", scope_id=USER)
    board.set_setting(conn, "work_start", "плохое", scope="user", scope_id=USER)
    calendar = lifecycle.work_calendar(conn, USER)
    assert calendar["weekdays"] == [2, 3, 4, 5, 6]
    assert calendar["holidays"] == ["2026-12-11"]
    assert calendar["work_start"] == "09:00"
    assert calendar["work_end"] == "18:00"


def test_weekends_and_holidays(conn):
    assert lifecycle.is_work_day(conn, USER, _ts(2026, 12, 7))  # Monday
    assert not lifecycle.is_work_day(conn, USER, _ts(2026, 12, 12))  # Saturday
    board.set_setting(conn, "holidays", ["2026-12-09"], scope="user", scope_id=USER)
    assert not lifecycle.is_work_day(conn, USER, _ts(2026, 12, 9))  # Wednesday holiday
    assert lifecycle.is_work_day(conn, USER, _ts(2026, 12, 11))  # plain Friday


def test_user_weekdays_override_global(conn):
    # Слои по порядку: общий, область, доска, человек — каждый следующий перекрывает.
    board.set_setting(conn, "weekdays", [1, 2, 3], scope="global")
    board.set_setting(conn, "weekdays", [2, 3, 4], scope="area", scope_id=1)
    board.set_setting(conn, "weekdays", [2, 3, 4, 5, 6], scope="user", scope_id=USER)
    assert lifecycle.work_calendar(conn, USER)["weekdays"] == [2, 3, 4, 5, 6]
    assert lifecycle.is_work_day(conn, USER, _ts(2026, 12, 12))  # Saturday became a work day
    assert not lifecycle.is_work_day(conn, USER, _ts(2026, 12, 7))  # Monday is not in the user list


def test_work_days_between_across_weeks(conn):
    start, end = _ts(2026, 12, 7), _ts(2026, 12, 14)
    assert lifecycle.work_days_between(conn, USER, start, end) == 5
    assert lifecycle.work_days_between(conn, USER, start, start) == 0
    assert lifecycle.work_days_between(conn, USER, end, start) == -5
    board.set_setting(conn, "holidays", ["2026-12-10"], scope="user", scope_id=USER)
    assert lifecycle.work_days_between(conn, USER, start, end) == 4


def test_work_days_until_and_overdue(conn):
    ts = _ts(2026, 12, 7)
    assert lifecycle.work_days_until(conn, USER, _ts(2026, 12, 16), ts=ts) == 7
    assert lifecycle.work_days_until(conn, USER, _ts(2026, 12, 3), ts=ts) == -2
    assert lifecycle.work_days_until(conn, USER, None, ts=ts) == 0


def test_work_end_ts_same_day(conn):
    same_day_end = _ts(2026, 12, 7, 18)
    assert lifecycle.work_end_ts(conn, USER, _ts(2026, 12, 7)) == same_day_end
    # After the work end the end of the same day still counts.
    assert lifecycle.work_end_ts(conn, USER, _ts(2026, 12, 7, 19, 30)) == same_day_end
    # A weekend day jumps to the end of the next work day.
    assert lifecycle.work_end_ts(conn, USER, _ts(2026, 12, 12)) == _ts(2026, 12, 14, 18)


def test_dst_boundary_keeps_user_date(conn):
    board.set_setting(conn, "tz", "America/New_York", scope="user", scope_id=USER)
    friday_evening = int(datetime(2026, 3, 6, 23, 30, tzinfo=NY).timestamp())
    # In UTC this moment is already Saturday, but in the user zone it stays Friday.
    assert _date(friday_evening, NY).startswith("2026-03-06")
    assert lifecycle.is_work_day(conn, USER, friday_evening)
    assert lifecycle.work_end_ts(conn, USER, friday_evening) == int(
        datetime(2026, 3, 6, 18, 0, tzinfo=NY).timestamp()
    )
    assert lifecycle.work_days_until(
        conn, USER, int(datetime(2026, 3, 9, 18, 0, tzinfo=NY).timestamp()), ts=friday_evening
    ) == 1
