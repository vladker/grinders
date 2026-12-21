"""Картинка борда: колонки столбцами, задачи плитками.

Русские буквы рисуются только если найден TTF-шрифт с кириллицей; без него
подписи переводим в транслит, иначе вместо слов квадраты.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

from . import board
from .render import stamp

COL_W = 262
CARD_H = 78
GAP = 14
PAD = 20
HEAD_H = 52
MAX_CARDS = 12

BG = (246, 231, 203)
INK = (46, 34, 24)
CARD_BG = (255, 252, 246)
MUTED = (120, 128, 140)
LATE = (226, 76, 66)
PRIO_COLOR = {0: (86, 132, 208), 1: (172, 172, 172), 2: (240, 158, 58), 3: (226, 76, 66)}

# Рамка карточки в цвет темы: приглушённая палитра, цвет детерминирован по id
# темы (id % len), ручной выбор не нужен — все задачи темы получают один цвет.
THEME_PALETTE = (
    (196, 96, 96),
    (96, 132, 196),
    (108, 158, 100),
    (198, 148, 78),
    (150, 110, 180),
    (86, 160, 160),
    (180, 110, 150),
    (120, 140, 100),
    (110, 120, 160),
    (170, 130, 90),
)


def theme_color(theme_id: int) -> tuple[int, int, int]:
    """Цвет рамки карточки темы: одна тема — один цвет, детерминированно по id."""
    return THEME_PALETTE[int(theme_id) % len(THEME_PALETTE)]

FONT_FILES = (
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)
TRANSLIT = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "д": "d",
    "е": "e",
    "ё": "e",
    "ж": "zh",
    "з": "z",
    "и": "i",
    "й": "y",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "h",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "sch",
    "ъ": "",
    "ы": "y",
    "ь": "",
    "э": "e",
    "ю": "yu",
    "я": "ya",
}


def font_path() -> str:
    """Какой TTF с кириллицей реально найден (для диагностики в check)."""
    for path in FONT_FILES:
        if Path(path).exists():
            return path
    return ""


def _font(size: int) -> Any:
    """TTF с кириллицей, если есть; иначе bitmap-шрифт Pillow."""
    for path in FONT_FILES:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _has_cyrillic(font: Any) -> bool:
    return bool(getattr(font, "path", ""))


def _latin(text: str) -> str:
    out = []
    for ch in str(text).lower():
        out.append(TRANSLIT.get(ch, ch))
    return "".join(out)


def _wrap(text: str, limit: int, lines: int = 2) -> list[str]:
    out: list[str] = []
    line = ""
    for word in str(text).split():
        if len(line) + len(word) + 1 > limit:
            out.append(line.strip())
            line = word
        else:
            line = f"{line} {word}"
        if len(out) == lines:
            break
    if len(out) < lines and line.strip():
        out.append(line.strip())
    return out


def draw_board(conn: sqlite3.Connection, board_id: int, path: str | Path, tz: ZoneInfo, ts: int) -> str:
    """Сохранить PNG борда и вернуть путь к нему."""
    columns = board.columns_of(conn, board_id)
    data: list[tuple[dict[str, Any], list[dict[str, Any]]]] = [
        (column, board.column_tasks(conn, int(column["id"]))) for column in columns
    ]
    rows = min(MAX_CARDS, max([1] + [len(tasks) for _, tasks in data]))
    width = PAD * 2 + len(columns) * COL_W + (len(columns) - 1) * GAP
    height = PAD * 2 + HEAD_H + rows * (CARD_H + GAP) + 24

    img = Image.new("RGB", (width, height), BG)
    d = ImageDraw.Draw(img)
    big, small = _font(19), _font(14)
    cyrillic = _has_cyrillic(big)

    def label(text: str) -> str:
        return str(text) if cyrillic else _latin(str(text))

    for index, (column, tasks) in enumerate(data):
        x = PAD + index * (COL_W + GAP)
        d.rounded_rectangle([x, PAD, x + COL_W, PAD + HEAD_H], radius=12, fill=INK)
        limit = column.get("wip_limit")
        head = f"{label(column['name'])}  {len(tasks)}" + (f"/{limit}" if limit else "")
        d.text((x + 14, PAD + 16), head, font=big, fill=BG)

        if not tasks:
            top = PAD + HEAD_H + 10
            d.rounded_rectangle([x, top, x + COL_W, top + 48], radius=10, outline=MUTED, width=2)
            d.text((x + 14, top + 16), label("пусто"), font=small, fill=MUTED)
            continue

        for row, task in enumerate(tasks[:MAX_CARDS]):
            y = PAD + HEAD_H + 10 + row * (CARD_H + GAP)
            _card(d, big, small, x, y, task, conn, tz, ts, cyrillic)

        if len(tasks) > MAX_CARDS:
            y = PAD + HEAD_H + 10 + MAX_CARDS * (CARD_H + GAP) + 4
            d.text((x + 14, y), f"+{len(tasks) - MAX_CARDS}", font=small, fill=MUTED)

    info = board.board_info(conn, board_id)
    d.text((width - PAD, height - 8), label(str(info["name"])), font=small, fill=MUTED, anchor="rs")

    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, "PNG")
    return str(out)


def _card(
    d: ImageDraw.ImageDraw,
    big: Any,
    small: Any,
    x: int,
    y: int,
    task: dict[str, Any],
    conn: sqlite3.Connection,
    tz: ZoneInfo,
    ts: int,
    cyrillic: bool,
) -> None:
    # Рамка: тема — цвет темы (шире), без темы — обычный цвет чернил.
    theme_id = task["theme_id"]
    if theme_id is None:
        d.rounded_rectangle([x, y, x + COL_W, y + CARD_H], radius=10, fill=CARD_BG, outline=INK, width=2)
    else:
        d.rounded_rectangle(
            [x, y, x + COL_W, y + CARD_H],
            radius=10,
            fill=CARD_BG,
            outline=theme_color(int(theme_id)),
            width=3,
        )
    color = PRIO_COLOR[int(task["priority"] or 1)]
    d.rounded_rectangle([x, y, x + 10, y + CARD_H], radius=5, fill=color)
    who = board.display_name(conn, task["assignee_id"])
    d.text((x + 20, y + 8), f"#{task['id']}", font=small, fill=MUTED)
    d.text((x + 74, y + 8), who[:20], font=small, fill=MUTED)
    for i, line in enumerate(_wrap(str(task["title"]), 32, 2)):
        text = line if cyrillic else _latin(line)
        d.text((x + 20, y + 30 + i * 19), text, font=big, fill=INK)
    if task["due_at"] is not None:
        late = int(task["due_at"]) < ts
        mark = stamp(task["due_at"], tz, "%d.%m")
        d.text((x + 20, y + CARD_H - 22), mark, font=small, fill=LATE if late else MUTED)
    if task["blocked_reason"]:
        d.text((x + COL_W - 30, y + CARD_H - 24), "!", font=big, fill=LATE)
