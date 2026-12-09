# Парсер принимает: «сегодня», «завтра», «послезавтра», «3d», «12h», «12.12»,
# «12.12.2026», «none»/«нет». Относительные единицы — d (дни) и h (часы).
"""Парсер сроков: слово дня, относительный шаг или дата через точку.

Возвращает секунды эпохи в конце указанного дня выбранного пояса, чтобы
напоминание приходило в привычное людям время, а не в полночь по Гринвичу.
"""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

NONE_WORDS = {"none", "нет", "убрать", "снять", "-"}
DAY_WORDS = {"today": 0, "сегодня": 0, "tomorrow": 1, "завтра": 1, "послезавтра": 2}
_REL = re.compile(r"^(?P<n>\d+)\s*(?P<unit>[hdвч]|дн|д|days?|hours?|час[аов]?)$")
_DATE = re.compile(r"^(?P<d>\d{1,2})[./](?P<m>\d{1,2})(?:[./](?P<y>\d{2,4}))?$")

DAY_END = time(18, 0)  # конец рабочего дня: на него и ставим дедлайн


def get_tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def parse_due(spec: str | None, tz: ZoneInfo, base: datetime | None = None) -> int | None:
    """Пустой результат означает «срока нет» (в том числе по слову «нет»)."""
    if spec is None:
        return None
    s = spec.strip().lower()
    if not s:
        return None
    if s in NONE_WORDS:
        return None
    base = base or datetime.now(tz)
    if s in DAY_WORDS:
        target = base.astimezone(tz).date() + timedelta(days=DAY_WORDS[s])
    elif rel := _REL.match(s):
        n = int(rel.group("n"))
        unit = rel.group("unit")
        hours = unit in {"h", "ч", "в", "час", "часа", "часов", "hours", "hour"}
        delta = timedelta(hours=n) if hours else timedelta(days=n)
        return int((base + delta).timestamp())
    elif d := _DATE.match(s):
        day, month = int(d.group("d")), int(d.group("m"))
        year = int(d.group("y") or base.year)
        if year < 100:
            year += 2000
        try:
            target = datetime(year, month, day).date()
        except ValueError as exc:  # 31.02 и т.п.
            raise ValueError(f"непонятная дата: {spec}") from exc
        if target < base.astimezone(tz).date():
            target = datetime(year + 1, month, day).date()  # в этом году дата уже прошла
    else:
        raise ValueError(f"не понял срок: {spec}. Примеры: завтра, послезавтра, 12.12")
    naive = datetime.combine(target, DAY_END)
    return int(naive.replace(tzinfo=tz).timestamp())
