# Парсер принимает: «сегодня», «завтра», «послезавтра», «3d», «12h», «12.12»,
# «12.12.2026», «none»/«нет». Относительные единицы — d (дни) и h (часы).
"""Парсер сроков: слово дня, относительный шаг или дата через точку.

Возвращает секунды эпохи в конце указанного дня выбранного пояса, чтобы
напоминание приходило в привычное людям время, а не в полночь по Гринвичу.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

NONE_WORDS = {"none", "нет", "убрать", "снять", "-"}
DAY_WORDS = {"today": 0, "сегодня": 0, "tomorrow": 1, "завтра": 1, "послезавтра": 2}
_REL = re.compile(
    r"^(?:через\s+)?(?P<n>\d+)\s*(?P<unit>[hdвч]|дн[а-яё]*|д|days?|hours?|час[аов]?)$"
)
_WORK = re.compile(r"рабоч[а-яё]*\s*")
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
    work = bool(_WORK.search(s))
    if work:
        s = _WORK.sub("", s).strip()
    if s in DAY_WORDS:
        target = base.astimezone(tz).date() + timedelta(days=DAY_WORDS[s])
    elif rel := _REL.match(s):
        n = int(rel.group("n"))
        unit = rel.group("unit")
        hours = unit in {"h", "ч", "в", "час", "часа", "часов", "hours", "hour"}
        if work and not hours:
            # рабочие дни: считаем только по будням, выходные пропускаем
            day = base.astimezone(tz).date()
            left = n
            while left:
                day += timedelta(days=1)
                if day.weekday() < 5:
                    left -= 1
            naive = datetime.combine(day, DAY_END)
            return int(naive.replace(tzinfo=tz).timestamp())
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


# --- длительности --------------------------------------------------------


def parse_minutes(spec: str | None) -> int | None:
    """«2ч», «90м», «1ч30мин», «45» (минуты) -> минуты; «нет» -> None."""
    s = (spec or "").strip().lower()
    if not s or s in NONE_WORDS:
        return None
    m = re.fullmatch(
        r"(?:(\d+(?:[.,]\d+)?)\s*(?:ч|час[аов]?|h|hours?|hour))?\s*"
        r"(?:(\d+(?:[.,]\d+)?)\s*(?:м|мин[ут]?|min[s]?|minutes?)?)?",
        s,
    )
    if not m or not (m.group(1) or m.group(2)):
        raise ValueError(f"не понял время: {spec}. Примеры: 2ч, 90м, 1ч30м")
    if s.isdigit():  # голое число — это минуты
        return int(s)
    hours = float(m.group(1).replace(",", ".")) if m.group(1) else 0.0
    mins = float(m.group(2).replace(",", ".")) if m.group(2) else 0.0
    total = round(hours * 60 + mins)
    if total <= 0:
        raise ValueError(f"не понял время: {spec}. Примеры: 2ч, 90м, 1ч30м")
    return total


def minutes_label(minutes: int | None) -> str:
    """Минуты по-человечески: 95 -> «1ч35м»."""
    if not minutes:
        return ""
    hours, mins = divmod(int(minutes), 60)
    if hours and mins:
        return f"{hours}ч{mins}м"
    if hours:
        return f"{hours}ч"
    return f"{mins}м"


# --- повторы -----------------------------------------------------------

_WEEKDAYS = {
    "пн": 1, "понедельник": 1,
    "вт": 2, "вторник": 2,
    "ср": 3, "среда": 3,
    "чт": 4, "четверг": 4,
    "пт": 5, "пятница": 5,
    "сб": 6, "суббота": 6,
    "вс": 7, "воскресенье": 7,
}
_WEEK_NAMES = {1: "пн", 2: "вт", 3: "ср", 4: "чт", 5: "пт", 6: "сб", 7: "вс"}
_REC_DAYS = re.compile(r"^(?:каждые|через)\s+(\d+)\s*(?:дн\w?|д|days?)$")
_REC_EACH = re.compile(r"^каждый\s+(\S+)$")


def parse_recurrence(spec: str | None) -> str | None:
    """Правило повтора из человеческой строки; «нет» и пустота снимают повтор."""
    s = (spec or "").strip().lower()
    if not s or s in NONE_WORDS:
        return None
    if s in ("каждый день", "ежедневно", "каждодневно", "день"):
        return "день"
    if s in ("по будням", "каждый будний день", "будни"):
        return "будни"
    if s in ("каждый месяц", "ежемесячно", "месяц"):
        return "месяц"
    if m := _REC_DAYS.match(s):
        return f"дни:{int(m.group(1))}"
    if s in _WEEKDAYS:
        return f"неделя:{_WEEKDAYS[s]}"
    if m := _REC_EACH.match(s):
        if m.group(1) in _WEEKDAYS:  # «каждый понедельник»
            return f"неделя:{_WEEKDAYS[m.group(1)]}"
        if m.group(1) in ("день", "месяц"):
            return None  # «каждый день/месяц» разобраны выше
    raise ValueError(
        f"не понял повтор: {spec}. Примеры: каждый день, по будням, каждый пн, каждые 3 дня"
    )


def recurrence_label(rule: str | None) -> str:
    """Правило по-человечески — для карточки и ленты."""
    if not rule:
        return ""
    kind, _, arg = rule.partition(":")
    if kind == "день":
        return "каждый день"
    if kind == "будни":
        return "по будням"
    if kind == "месяц":
        return "каждый месяц"
    if kind == "дни":
        return f"каждые {arg} дн."
    if kind == "неделя":
        return f"каждый {_WEEK_NAMES.get(int(arg), '?')}"
    return rule


def next_occurrence(rule: str, base_ts: int, tz: ZoneInfo) -> int:
    """Следующий заход после base_ts: та же отметка времени, следующий подходящий день."""
    local = datetime.fromtimestamp(int(base_ts), tz)
    clock = local.time()
    if clock < time(8, 0) or clock > time(21, 0):
        clock = time(9, 0)  # ночной или поздний базис превращаем в утро
    day = local.date()
    kind, _, arg = rule.partition(":")
    if kind == "день":
        nxt = day + timedelta(days=1)
    elif kind == "будни":
        nxt = day + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
    elif kind == "дни":
        nxt = day + timedelta(days=max(int(arg), 1))
    elif kind == "неделя":
        target = int(arg)
        nxt = day + timedelta(days=1)
        while nxt.isoweekday() != target:
            nxt += timedelta(days=1)
    elif kind == "месяц":
        year, month = (day.year, day.month + 1) if day.month < 12 else (day.year + 1, 1)
        last = calendar.monthrange(year, month)[1]
        nxt = date(year, month, min(day.day, last))
    else:
        raise ValueError(f"неизвестное правило повтора: {rule}")
    naive = datetime.combine(nxt, clock)
    return int(naive.replace(tzinfo=tz).timestamp())
