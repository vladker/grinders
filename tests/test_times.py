from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from tgkanban.times import get_tz, minutes_label, parse_due, parse_minutes

TZ = ZoneInfo("Europe/Moscow")
BASE = datetime(2026, 12, 9, 10, 0, tzinfo=TZ)


def _date(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")


@pytest.mark.parametrize(
    ("spec", "want"),
    [
        ("завтра", "2026-12-10 18:00"),
        ("послезавтра", "2026-12-11 18:00"),
        ("today", "2026-12-09 18:00"),
        ("12.12", "2026-12-12 18:00"),
        ("12.12.2027", "2027-12-12 18:00"),
        ("01.01", "2027-01-01 18:00"),
        ("18.12.26", "2026-12-18 18:00"),
    ],
)
def test_words_and_dates(spec: str, want: str) -> None:
    ts = parse_due(spec, TZ, base=BASE)
    assert ts is not None
    assert _date(ts) == want


def test_relative_steps() -> None:
    base_ts = int(BASE.timestamp())
    for spec, step in (("3d", 3 * 86400), ("12h", 12 * 3600), ("2ч", 2 * 3600)):
        ts = parse_due(spec, TZ, base=BASE)
        assert ts is not None
        assert ts == base_ts + step


@pytest.mark.parametrize("spec", ["none", "нет", "", None])
def test_clearing_due(spec: str | None) -> None:
    assert parse_due(spec, TZ, base=BASE) is None


@pytest.mark.parametrize(
    ("spec", "want"),
    [
        ("3 рабочих дня", "2026-12-14 18:00"),  # ср -> чт, пт, пн
        ("через 10 рабочих дней", "2026-12-23 18:00"),  # две полные недели без выходных
    ],
)
def test_working_days_skip_weekends(spec: str, want: str) -> None:
    ts = parse_due(spec, TZ, base=BASE)
    assert ts is not None
    assert _date(ts) == want


def test_bad_input_raises_human_error() -> None:
    with pytest.raises(ValueError, match="не понял срок"):
        parse_due("через неделю", TZ, base=BASE)
    with pytest.raises(ValueError, match="непонятная дата"):
        parse_due("31.02", TZ, base=BASE)


def test_unknown_timezone_falls_back_to_utc() -> None:
    assert str(get_tz("Mars/Olympus_Mons")) == "UTC"
    assert str(get_tz("Europe/Moscow")) == "Europe/Moscow"


@pytest.mark.parametrize(
    ("spec", "want"),
    [
        ("2ч", 120),
        ("90м", 90),
        ("1ч30м", 90),
        ("45", 45),
        ("1.5ч", 90),
        ("нет", None),
    ],
)
def test_parse_minutes(spec: str, want: int | None) -> None:
    assert parse_minutes(spec) == want


def test_minutes_label() -> None:
    assert minutes_label(95) == "1ч35м"
    assert minutes_label(120) == "2ч"
    assert minutes_label(45) == "45м"
    assert minutes_label(None) == ""
