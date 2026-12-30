# Тексты обращаются к человеку по-русски и попутно называют команды латиницей:
# для линтера такие строки «смешанные», но именно так они и звучат.
"""Слой мессенджера: команды, кнопки, карточки, закреплённые ленты, напоминания."""

from __future__ import annotations

import asyncio
import contextlib
import csv
import inspect
import io
import json
import logging
import os
import re
import secrets
import sqlite3
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    Chat,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    User,
    WebAppInfo,
)

from . import api, backup, board, boardpic, lifecycle, ocr, plan, render, tgnet, xlsxio
from .db import now, save_file, tx
from .times import get_tz, minutes_label, parse_due, parse_minutes, recurrence_label

log = logging.getLogger("tgkanban")


# хук доменных событий задачи: очередь вебхуков + уведомления подписчиков («🔔 следить»)
def _on_task_event(conn: sqlite3.Connection, task_id: int, kind: str) -> None:
    lifecycle.queue_webhooks(conn, task_id, kind)
    lifecycle.queue_watch_notices(conn, task_id, kind)


board.EVENT_HOOK = _on_task_event

MY_COMMANDS = [
    BotCommand(command="add", description="новая задача в очередь"),
    BotCommand(command="show", description="колонка задач"),
    BotCommand(command="pin", description="закрепить колонку в чате"),
    BotCommand(command="next", description="взять следующее из очереди"),
    BotCommand(command="mine", description="мои задачи"),
    BotCommand(command="find", description="поиск по задачам"),
    BotCommand(command="move", description="переместить задачу"),
    BotCommand(command="prio", description="приоритет задачи"),
    BotCommand(command="due", description="срок задачи"),
    BotCommand(command="note", description="комментарий к задаче"),
    BotCommand(command="edit", description="переименовать задачу: /edit 12 новое имя"),
    BotCommand(command="watch", description="следить за задачей: /watch 12"),
    BotCommand(command="helper", description="соисполнитель задачи: /helper 12 @anna"),
    BotCommand(command="sub", description="подзадача: /sub 12 текст"),
    BotCommand(command="back", description="вернуть задачу выдавшему: /back 12 причина"),
    BotCommand(command="theme", description="тема задачи: /theme 12 Название"),
    BotCommand(command="themes", description="темы области: список с прогрессом"),
    BotCommand(command="labels", description="ярлыки области: словарь и цвета"),
    BotCommand(command="repeat", description="повтор задачи: /repeat 12 каждый пн"),
    BotCommand(command="focus", description="где борд сейчас: лимиты и застои"),
    BotCommand(command="plan", description="план борда: расставить даты по зависимостям"),
    BotCommand(command="baseline", description="зафиксировать бейзлайн плана (снимок дат)"),
    BotCommand(command="load", description="загрузка людей борда"),
    BotCommand(command="calendar", description="сроки и вехи тем: что горит"),
    BotCommand(command="notify", description="личные уведомления и стендап"),
    BotCommand(command="review", description="приёмка: /review 12 @anna"),
    BotCommand(command="away", description="отпуск: /away 20.01"),
    BotCommand(command="bulk", description="массовые операции над задачами"),
    BotCommand(command="type", description="типы задач: /type 12 bug"),
    BotCommand(command="tpl", description="шаблоны задач: /tpl Название"),
    BotCommand(command="archive", description="архив задач: /archive, /archive 12"),
    BotCommand(command="del", description="удалить задачу: /del 12 (спросит)"),
    BotCommand(command="template", description="Excel-форма импорта: /template [задачи]"),
    BotCommand(command="web", description="веб-борд: ссылка на Mini App"),
    BotCommand(command="views", description="сохранённые фильтры: список"),
    BotCommand(command="view", description="фильтр: создать, запустить, share"),
    BotCommand(command="people", description="кто в области и с какой ролью"),
    BotCommand(command="board", description="доски области: создать, перевести чат"),
    BotCommand(command="share", description="задача в личку: /share 12 @anna"),
    BotCommand(command="ocr", description="текст со скриншота задачи: /ocr 12"),
    BotCommand(command="menu", description="меню со всеми действиями"),
    BotCommand(command="link", description="ссылка на задачу"),
    BotCommand(command="help", description="справка"),
]
ROLE_TO_KEY = {label: key for key, label in board.ROLE_LABEL.items() if key != "guest"}
PIC_DIR = Path(os.environ.get("TGKANBAN_PIC_DIR", ".tmp"))

DIGEST_AT = "digest_time"
DIGEST_LAST = "digest_last"
BOSS_REPORT = "boss_report"
BOSS_LAST = "boss_last"
BOSS_TIMES = (("morning", "10:00"), ("evening", "18:00"))
WEEKLY_REPORT = "weekly_report"
WEEKLY_LAST = "weekly_last"
WEEKLY_AT = "10:00"
STALE_ALERTS = "stale_alerts"
STALE_DAYS = float(os.environ.get("TGKANBAN_STALE_DAYS", "5"))


class State:
    """Один процесс — одно соединение, один часовой пояс и имя бота для ссылок."""

    def __init__(self, conn: sqlite3.Connection, tz_name: str, bot_username: str = "") -> None:
        self.conn = conn
        self.tz_name = tz_name
        self.tz: ZoneInfo = get_tz(tz_name)
        self.bot_username = bot_username


class Ctx(NamedTuple):
    """Кто пишет, в какую область и борд, и что по ходу пришлось создать."""

    who: User
    area_id: int
    board_id: int
    created: bool
    joined: bool = False


_STATE: State | None = None


def configure(conn: sqlite3.Connection, tz_name: str, bot_username: str = "") -> State:
    global _STATE
    _STATE = State(conn, tz_name, bot_username)
    return _STATE


def st() -> State:
    if _STATE is None:
        raise RuntimeError("слой мессенджера не настроен")
    return _STATE


# --- разбор команд ----------------------------------------------------

_TAG = re.compile(r"#([\wа-яА-ЯёЁ-]{2,24})")
_MENTION = re.compile(r"@([A-Za-z][A-Za-z0-9_]{3,31})")
_PRI = re.compile(r"(?:приоритет|при|prio)\s+(\S+)", re.IGNORECASE)
_DUE = re.compile(r"(?:срок|due)\s+(\S+)", re.IGNORECASE)


def parse_add(args: str) -> dict[str, Any]:
    """Достаёт из строки исполнителя, ярлыки, приоритет и срок; остаток — название."""
    out: dict[str, Any] = {"labels": [], "mention": None, "priority": 1, "due_raw": None, "title": ""}
    text = args or ""
    out["labels"] = [m.lower() for m in _TAG.findall(text)]
    text = _TAG.sub(" ", text)
    mentions = _MENTION.findall(text)
    if mentions:
        out["mention"] = mentions[0]
        text = _MENTION.sub(" ", text, count=1)
    if m := _PRI.search(text):
        out["priority"] = board.PRIO_ALIASES.get(m.group(1).lower(), 1)
        text = _PRI.sub(" ", text, count=1)
    if m := _DUE.search(text):
        out["due_raw"] = m.group(1)
        text = _DUE.sub(" ", text, count=1)
    out["title"] = re.sub(r"\s+", " ", text).strip()
    return out


def _id_of(args: str) -> int:
    parts = (args or "").split()
    if not parts:
        raise board.BadInput("нужен номер задачи, например /move 12 в работе")
    head = parts[0].lstrip("#")
    if not head.isdigit():
        raise board.BadInput(f"{head} — не номер задачи")
    return int(head)


# --- карточки и ленты -------------------------------------------------


def keyboard(t: dict[str, Any]) -> InlineKeyboardMarkup:
    conn = st().conn
    cols = board.columns_of(conn, int(t["board_id"]))
    here = next(i for i, c in enumerate(cols) if int(c["id"]) == int(t["column_id"]))
    rows: list[list[InlineKeyboardButton]] = []
    nav: list[InlineKeyboardButton] = []
    if here > 0:
        name = cols[here - 1]["name"]
        nav.append(InlineKeyboardButton(text=f"⬅ {name}", callback_data=f"mv:{t['id']}:-1"))
    if here + 1 < len(cols):
        name = cols[here + 1]["name"]
        nav.append(InlineKeyboardButton(text=f"{name} ➡", callback_data=f"mv:{t['id']}:1"))
    if nav:
        rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton(text="👤 на себя", callback_data=f"me:{t['id']}"),
            InlineKeyboardButton(text="⏫ приоритет", callback_data=f"pr:{t['id']}"),
            InlineKeyboardButton(text="🗂 тема", callback_data=f"thb:{t['id']}"),
            InlineKeyboardButton(text="🔁 повтор", callback_data=f"rp:{t['id']}"),
            InlineKeyboardButton(text="🔎 приёмка", callback_data=f"ac:{t['id']}"),
            InlineKeyboardButton(text="↩ вернуть", callback_data=f"bk:{t['id']}"),
            InlineKeyboardButton(text="⏰ завтра", callback_data=f"du:{t['id']}:завтра"),
            InlineKeyboardButton(text="🔗 ссылка", callback_data=f"lk:{t['id']}"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="⏱ оценка", callback_data=f"es:{t['id']}"),
            InlineKeyboardButton(text="⏳ время", callback_data=f"sp:{t['id']}"),
            InlineKeyboardButton(text="📤 человеку", callback_data=f"sh:{t['id']}"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="📝 комментарий", callback_data=f"nt:{t['id']}"),
            InlineKeyboardButton(text="👤 назначить", callback_data=f"as:{t['id']}"),
            InlineKeyboardButton(text="⛔ блок", callback_data=f"bl:{t['id']}"),
            InlineKeyboardButton(text="✅ разблок", callback_data=f"ub:{t['id']}"),
            InlineKeyboardButton(text="🔗 связь", callback_data=f"dp:{t['id']}"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="✏️ название", callback_data=f"ed:{t['id']}"),
            InlineKeyboardButton(text="📄 описание", callback_data=f"de:{t['id']}"),
            InlineKeyboardButton(text="📋 дублировать", callback_data=f"dpl:{t['id']}"),
            InlineKeyboardButton(text="👥 соисполнители", callback_data=f"hm:{t['id']}"),
            InlineKeyboardButton(text="🔔 следить", callback_data=f"wt:{t['id']}"),
        ]
    )
    if _ocr_target(int(t["id"])) is not None:
        # строка появляется только там, где есть читаемый скриншот
        rows.append([InlineKeyboardButton(text="🔤 прочитать скриншот", callback_data=f"oc:{t['id']}")])
    rows.append(
        [
            InlineKeyboardButton(text="⬆", callback_data=f"ro:{t['id']}:-1"),
            InlineKeyboardButton(text="⬇", callback_data=f"ro:{t['id']}:1"),
            InlineKeyboardButton(text="🏷 ярлык", callback_data=f"lb:{t['id']}"),
            InlineKeyboardButton(text="🗄 архив", callback_data=f"ar:{t['id']}"),
            InlineKeyboardButton(text="🗑 удалить", callback_data=f"rd:{t['id']}"),
        ]
    )
    rows.append([InlineKeyboardButton(text="🧩 подзадача", callback_data=f"sb:{t['id']}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def task_link(task_id: int) -> str:
    """Ссылка, которую можно кинуть в любой чат: открывает карточку у бота."""
    name = st().bot_username
    if not name:
        return ""
    return f"https://t.me/{name}?start=task-{task_id}"


def with_link(text: str, task_id: int) -> str:
    link = task_link(task_id)
    return f'{text}\n\n<a href="{link}">открыть задачу</a>' if link else text


def card_view(t: dict[str, Any]) -> str:
    conn = st().conn
    column = board.column(conn, int(t["column_id"]))
    task_id = int(t["id"])
    theme_row = (
        conn.execute("SELECT title FROM themes WHERE id = ?", (t["theme_id"],)).fetchone()
        if t["theme_id"] is not None
        else None
    )
    return render.card_text(
        t,
        column,
        assignee=board.display_name(conn, t["assignee_id"]),
        creator=board.display_name(conn, t["created_by"]),
        labels=board.labels_of(conn, task_id),
        checks=board.checks_of(conn, task_id),
        notes=len(board.notes_of(conn, task_id)),
        attachments=len(board.attachments_of(conn, task_id)),
        blockers=board.blockers_of(conn, task_id),
        dependents=board.dependents_of(conn, task_id),
        column_count=board.active_count(conn, int(column["id"])),
        tz=st().tz,
        ts=now(),
        description=t["description"],
        channel=t["result_channel"],
        theme=None if theme_row is None else str(theme_row["title"]),
        helpers=[board.display_name(conn, h["tg_user_id"]) for h in board.helpers_of(conn, task_id)],
        recurrence=recurrence_label(str(t["recurrence"])) if t.get("recurrence") else None,
        accept=None if t.get("accept_by_id") is None else board.display_name(conn, int(t["accept_by_id"])),
        effort=_effort_line(t),
        type_name=board.type_of(conn, task_id),
        parent_ref=_parent_ref(t),
        subtasks=board.children_of(conn, task_id) or None,
    )


def _parent_ref(t: dict[str, Any]) -> str | None:
    if t.get("parent_id") is None:
        return None
    parent = board.get_task(st().conn, int(t["parent_id"]))
    return f"#{int(parent['id'])} {parent['title']}"


def _effort_line(t: Any) -> str | None:
    planned, spent = t.get("planned_min"), t.get("spent_min")
    if not planned and not spent:
        return None
    parts = []
    if planned:
        parts.append(f"оценка {minutes_label(int(planned))}")
    if spent:
        parts.append(f"потрачено {minutes_label(int(spent))}")
    return " · ".join(parts)


async def send_link(bot: Bot, chat_id: int, task_id: int) -> None:
    """Ссылка на задачу отдельным сообщением — её удобно переслать сотруднику."""
    t = board.get_task(st().conn, task_id)
    title = render.esc(str(t["title"]))
    link = task_link(task_id)
    text = f'<a href="{link}">#{task_id}</a> {title}'
    await bot.send_message(chat_id, text)


MODE_WORDS = {
    "мои": "due",
    "мои по сроку": "due",
    "по сроку": "due",
    "due": "due",
    "мои по статусам": "status",
    "по статусам": "status",
    "статусы": "status",
    "status": "status",
}


def feed_view(column: dict[str, Any]) -> str:
    conn = st().conn
    tasks = board.column_tasks(conn, int(column["id"]))
    names: dict[int, str] = {}
    for t in tasks:
        if t["assignee_id"] is not None:
            names[int(t["assignee_id"])] = board.display_name(conn, int(t["assignee_id"]))
    body = render.feed_text(column, tasks, names, st().tz, now())
    return f"{body}\n\n{boards_line_for(int(column['board_id']))}"


def boards_line_for(board_id: int) -> str:
    conn = st().conn
    return render.boards_line(board.list_boards(conn, board.area_for_board(conn, board_id)), board_id)


def feed_body(feed: dict[str, Any]) -> str:
    """Что писать в закреплённую ленту: колонку борда или личные задачи человека."""
    conn = st().conn
    board_id = int(feed["board_id"])
    mode = str(feed.get("mode") or "column")
    boards = board.list_boards(conn, board.area_for_board(conn, board_id))
    if mode in ("due", "status"):
        owner_id = int(feed.get("owner_id") or 0)
        if not owner_id:
            return "это личная лента, но тот, кто её закрепил, исчез"
        order = [c["name"] for item in boards for c in board.columns_of(conn, int(item["id"]))]
        return render.mine_text(
            board.display_name(conn, owner_id),
            board.mine(conn, owner_id),
            st().tz,
            now(),
            mode=mode,
            order=order,
            boards=boards,
            current_board=board_id,
        )
    return feed_view(board.column(conn, int(feed["column_id"])))


def feed_keyboard(feed: dict[str, Any]) -> InlineKeyboardMarkup:
    """Под лентой: чем её показывать и какой борд."""
    feed_id = int(feed["id"])
    views = [
        InlineKeyboardButton(text="📋 колонка", callback_data=f"fv:{feed_id}:column"),
        InlineKeyboardButton(text="⏰ мои по сроку", callback_data=f"fv:{feed_id}:due"),
        InlineKeyboardButton(text="🗂 мои по статусам", callback_data=f"fv:{feed_id}:status"),
    ]
    nav = [
        InlineKeyboardButton(text="◀ доска", callback_data=f"fb:{feed_id}:-1"),
        InlineKeyboardButton(text="доска ▶", callback_data=f"fb:{feed_id}:1"),
    ]
    rows = [views, nav]
    boards = board.list_boards(st().conn, board.area_for_board(st().conn, int(feed["board_id"])))
    if len(boards) > 1:
        rows.append(
            [
                InlineKeyboardButton(text=f"{item['name']}", callback_data=f"fbd:{feed_id}:{int(item['id'])}")
                for item in boards[:4]
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def chat_of_board(conn: sqlite3.Connection, board_id: int) -> int:
    row = conn.execute("SELECT chat_id FROM chat_board WHERE board_id = ?", (board_id,)).fetchone()
    return int(row["chat_id"]) if row else 0


async def push_card(bot: Bot, task_id: int) -> None:
    t = board.get_task(st().conn, task_id)
    text, kb = card_view(t), keyboard(t)
    gone: list[tuple[int, int]] = []
    for row in st().conn.execute("SELECT chat_id, message_id FROM cards WHERE task_id = ?", (task_id,)):
        try:
            await bot.edit_message_text(
                text=text, chat_id=int(row["chat_id"]), message_id=int(row["message_id"]), reply_markup=kb
            )
        except TelegramBadRequest as exc:
            if "not modified" not in str(exc):
                gone.append((int(row["chat_id"]), int(row["message_id"])))
    for chat_id, message_id in gone:
        st().conn.execute(
            "DELETE FROM cards WHERE task_id = ? AND chat_id = ? AND message_id = ?",
            (task_id, chat_id, message_id),
        )


async def push_feeds(bot: Bot, board_id: int) -> None:
    dead: list[int] = []
    for row in st().conn.execute("SELECT * FROM feeds WHERE board_id = ?", (board_id,)):
        feed = dict(row)
        try:
            await bot.edit_message_text(
                text=feed_body(feed),
                chat_id=int(feed["chat_id"]),
                message_id=int(feed["message_id"]),
                reply_markup=feed_keyboard(feed),
            )
        except TelegramBadRequest as exc:
            if "not modified" not in str(exc):
                dead.append(int(row["id"]))
    for feed_id in dead:
        st().conn.execute("DELETE FROM feeds WHERE id = ?", (feed_id,))


def feed_messages_of(chat_id: int) -> list[int]:
    """Сообщения закреплённых лент чата: их снимают до того, как строки уйдут."""
    return [
        int(r["message_id"])
        for r in st().conn.execute("SELECT message_id FROM feeds WHERE chat_id = ?", (chat_id,))
    ]


async def unpin_feeds(bot: Bot, chat_id: int, message_ids: list[int]) -> int:
    """Смерть ленты: снимает пин Telegram и убирает кнопки; сообщение остаётся в чате."""
    for message_id in message_ids:
        with contextlib.suppress(TelegramBadRequest):
            await bot.unpin_chat_message(chat_id=chat_id, message_id=message_id)
            await bot.edit_message_reply_markup(
                chat_id=chat_id, message_id=message_id, reply_markup=_kb([])
            )
    return len(message_ids)


async def drop_feeds(bot: Bot, chat_id: int) -> int:
    ids = feed_messages_of(chat_id)
    st().conn.execute("DELETE FROM feeds WHERE chat_id = ?", (chat_id,))
    return await unpin_feeds(bot, chat_id, ids)


async def after_change(bot: Bot, task_id: int, freed: list[dict[str, Any]] | None = None) -> None:
    t = board.get_task(st().conn, task_id)
    board_id = int(t["board_id"])
    await push_card(bot, task_id)
    await push_feeds(bot, board_id)
    if freed:
        chat = chat_of_board(st().conn, board_id)
        if chat:
            names = ", ".join(f"#{f['id']} {f['title']}" for f in freed)
            await bot.send_message(chat, f"🔓 разблокировано: {names}")
    if t["closed_at"] is not None:
        await ask_finished_themes(bot, area_id=board.area_for_board(st().conn, board_id))


async def send_card(bot: Bot, chat_id: int, task_id: int) -> None:
    t = board.get_task(st().conn, task_id)
    try:
        sent = await bot.send_message(chat_id, text=card_view(t), reply_markup=keyboard(t))
    except TelegramBadRequest as exc:
        log.warning("карточка %s не отправлена: %s", task_id, exc)
        return
    st().conn.execute(
        "INSERT OR REPLACE INTO cards (task_id, chat_id, message_id, created_at) VALUES (?, ?, ?, ?)",
        (task_id, chat_id, int(sent.message_id), now()),
    )


async def retire_cards(bot: Bot, card_rows: list[tuple[int, int]]) -> None:
    """Удалённая задача не оставляет карточек с битными кнопками."""
    for chat_id, message_id in card_rows:
        with contextlib.suppress(TelegramBadRequest):
            await bot.edit_message_text(
                render.DELETED_CARD, chat_id=chat_id, message_id=message_id, reply_markup=_kb([])
            )


def card_rows_of(task_id: int) -> list[tuple[int, int]]:
    """Физические карточки задачи: их чистят до hard-удаления строки tasks."""
    return [
        (int(r["chat_id"]), int(r["message_id"]))
        for r in st().conn.execute("SELECT chat_id, message_id FROM cards WHERE task_id = ?", (task_id,))
    ]


async def _archived_cards(
    bot: Bot, card_rows: list[tuple[int, int]], task: dict[str, Any], archived: bool
) -> None:
    """Карточка уехавшей в архив задачи гаснет до кнопки «вернуть»; возврат оживляет её."""
    task_id = int(task["id"])
    for chat_id, message_id in card_rows:
        with contextlib.suppress(TelegramBadRequest):
            if archived:
                await bot.edit_message_text(
                    f"🗄 #{task_id} {task['title']}\nв архиве: /archive off {task_id}",
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=_kb(
                        [[InlineKeyboardButton(text="↩ вернуть", callback_data=f"au:{task_id}")]]
                    ),
                )
            else:
                fresh = board.get_task(st().conn, task_id)
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=card_view(fresh),
                    reply_markup=keyboard(fresh),
                )


# --- общий вход в команду --------------------------------------------


async def _scope(chat: Chat, who: User) -> Ctx | None:
    """Кто пишет, куда его это приводит, и надо ли впускать его в область."""
    with tx(st().conn):
        board.ensure_user(st().conn, int(who.id), who.username, who.full_name)
        if str(chat.type) == "private":
            # личный чат — личная область и доска «Личная», человек в ней владелец
            area_id, board_id, created = board.ensure_personal_board(st().conn, int(who.id), int(chat.id))
            joined = False
        else:
            title = chat.title or f"личный чат {who.id}"
            area_id, board_id, created = board.ensure_board_for_chat(
                st().conn, int(chat.id), title, int(who.id)
            )
            # В групповом чате участник = человек, который в нём пишет: роль поднимут отдельно.
            joined = False
            if not created:
                joined = board.autojoin(st().conn, area_id, int(who.id))
    return Ctx(who, area_id, board_id, created, joined)


async def scope(message: Message) -> Ctx | None:
    """Область и борд текущего чата; при первом обращении создаётся своя область."""
    if message.from_user is None:
        return None
    return await _scope(message.chat, message.from_user)


async def scope_cb(cb: CallbackQuery) -> Ctx | None:
    if cb.message is None or cb.from_user is None:
        return None
    return await _scope(cb.message.chat, cb.from_user)


def _freed(result: Any) -> list[dict[str, Any]]:
    return list(result[1]) if isinstance(result, tuple) else []


def _mention_notices(who: int, task_id: int, text: str) -> None:
    """@упоминания в заметке уходят человеку в личку (если он не отказался)."""
    task = board.get_task(st().conn, task_id)
    actor = board.display_name(st().conn, who)
    for handle in sorted(set(re.findall(r"@([a-z0-9_]{3,32})", text.lower()))):
        person = board.user_by_username(st().conn, handle)
        if person is None or int(person["tg_user_id"]) == who:
            continue
        lifecycle.enqueue(
            st().conn, int(person["tg_user_id"]), "mention",
            {"task": task_id, "title": task["title"], "actor": actor}, task_id,
        )


async def mutate(message: Message, bot: Bot, action: Callable[[], Any], task_id: int) -> None:
    """Один шаг правки: одна транзакция, один перерисованный борд."""
    try:
        with tx(st().conn):
            freed = _freed(action())
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, task_id, freed)


# --- команды ----------------------------------------------------------

router = Router()


@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot, command: CommandObject) -> None:
    payload = (command.args or "").strip()
    if payload.startswith("g") and len(payload) > 4 and message.from_user is not None:
        person = message.from_user
        board.ensure_user(st().conn, int(person.id), person.username, person.full_name)
        with tx(st().conn):
            joined = board.join_by_token(st().conn, int(person.id), payload[1:])
        if joined is not None:
            area = board.area(st().conn, int(joined["area_id"]))
            await message.answer(
                f"ты наблюдатель доски «{render.esc(str(joined['name']))}» "
                f"в области «{render.esc(str(area['name']))}» — только чтение",
                reply_markup=menu_main(),
            )
            return
        await message.answer("ссылка не найдена — попроси новую у руководителя")
        return
    ctx = await scope(message)
    if ctx is None:
        return
    if payload.startswith("task-"):
        await open_task_link(bot, message, int(payload[5:]), ctx)
        return
    if board.invites_for(st().conn, int(ctx.who.id)):
        await _ping_invites(bot, int(ctx.who.id))
        return
    if ctx.joined:
        area = board.area(st().conn, ctx.area_id)
        await message.answer(f"ты в области «{render.esc(str(area['name']))}», роль — участник")
    await message.answer(render.help_text(), reply_markup=menu_main())


@router.message(Command("help"))
async def cmd_help(message: Message, command: CommandObject) -> None:
    topic = (command.args or "").strip().lower()
    full = render.help_text()
    if not topic:
        await message.answer(full, reply_markup=menu_main())
        return
    blocks = render.help_blocks()
    hits = {name: text for name, text in blocks.items() if topic in name}
    if not hits:
        names = " · ".join(blocks)
        await message.answer(f"нет такой темы справки. Домены: {names}", reply_markup=menu_main())
        return
    await message.answer("\n\n".join(f"<b>{n}</b>\n{t}" for n, t in hits.items()), reply_markup=menu_main())


@router.message(Command("menu"))
async def cmd_menu(message: Message) -> None:
    if await scope(message) is None:
        return
    await message.answer("что делаем?", reply_markup=menu_main())


@router.message(Command("add"))
async def cmd_add(message: Message, bot: Bot, command: CommandObject, skip_dup: bool = False) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    if ctx.created:
        await message.answer("здесь появилась своя область и доска; пригласи людей через /invite")
    parsed = parse_add(command.args or "")
    if not parsed["title"]:
        # /add без текста в ответе на сообщение берёт название из процитированного
        reply = message.reply_to_message
        if reply is not None:
            row = (
                st()
                .conn.execute(
                    "SELECT task_id FROM cards WHERE chat_id = ? AND message_id = ?",
                    (int(message.chat.id), int(reply.message_id)),
                )
                .fetchone()
            )
            if row is not None:
                card_id = int(row["task_id"])
                await message.answer(
                    f"это карточка #{card_id}: /note {card_id} текст — комментарий к задаче"
                )
                return
            parsed = parse_add(str(reply.text or reply.caption or ""))
        if not parsed["title"]:
            await message.answer("нужен текст задачи: /add починить экспорт")
            return
    if not skip_dup:
        hit = board.similar_open_task(st().conn, ctx.board_id, str(parsed["title"]))
        if hit is not None:
            st().conn.execute(
                "INSERT OR REPLACE INTO flows (chat_id, action, arg, updated_at) VALUES (?, 'dup', ?, ?)",
                (int(message.chat.id), command.args or "", now()),
            )
            await message.answer(
                f"похожая задача уже есть: #{hit[0]['id']} «{render.esc(str(hit[0]['title']))}» — "
                "добавить всё равно?",
                reply_markup=_kb([[_btn("✅ добавить", "dup:yes"), _btn("✖ не надо", "dup:no")]]),
            )
            return
    assignee_id = None
    if parsed["mention"]:
        person = board.user_by_username(st().conn, str(parsed["mention"]))
        if person is None:
            await message.answer(f"не знаю @{parsed['mention']}: позови его в область через /invite")
            return
        assignee_id = int(person["tg_user_id"])
    due_raw = parsed.get("due_raw")
    try:
        due_at = parse_due(str(due_raw) if due_raw else None, st().tz)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    try:
        with tx(st().conn):
            task = board.create_task(
                st().conn,
                board_id=ctx.board_id,
                actor_id=int(ctx.who.id),
                title=str(parsed["title"]),
                priority=int(parsed["priority"]),
                assignee_id=assignee_id,
                due_at=due_at,
                labels=tuple(parsed["labels"]),
            )
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await send_card(bot, int(message.chat.id), int(task["id"]))
    await push_feeds(bot, ctx.board_id)


@router.message(Command("show"))
async def cmd_show(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    ref = (command.args or "").strip()
    mode = MODE_WORDS.get(ref.lower())
    if mode:
        await message.answer(
            feed_body({"board_id": ctx.board_id, "mode": mode, "owner_id": int(ctx.who.id), "id": 0})
        )
        return
    try:
        column = board.pick_column(st().conn, ctx.board_id, ref or "queue")
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await message.answer(feed_view(column))


@router.message(Command("pin"))
async def cmd_pin(message: Message, bot: Bot, command: CommandObject) -> None:
    """Закрепить ленту: колонку борда или свои задачи по сроку/статусам."""
    ctx = await scope(message)
    if ctx is None:
        return
    ref = (command.args or "").strip()
    if ref.lower() in ("off", "выкл", "снял", "снять"):
        gone = await drop_feeds(bot, int(message.chat.id))
        await message.answer("снял закрепление" if gone else "в этом чате нечего снимать")
        return
    mode = MODE_WORDS.get(ref.lower(), "column")
    chat_id = int(message.chat.id)
    try:
        column = board.pick_column(st().conn, ctx.board_id, ref if mode == "column" else "queue")
        draft = {
            "id": 0,
            "board_id": ctx.board_id,
            "column_id": int(column["id"]),
            "mode": mode,
            "owner_id": int(ctx.who.id),
        }
        sent = await bot.send_message(chat_id, text=feed_body(draft), reply_markup=feed_keyboard(draft))
        message_id = int(sent.message_id)
        await bot.pin_chat_message(chat_id, message_id, disable_notification=True)
    except (board.BoardError, TelegramBadRequest) as exc:
        await message.answer(str(exc))
        return
    st().conn.execute(
        "INSERT INTO feeds (board_id, chat_id, message_id, column_id, mode, owner_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (ctx.board_id, chat_id, message_id, int(column["id"]), mode, int(ctx.who.id)),
    )
    row = (
        st()
        .conn.execute("SELECT * FROM feeds WHERE chat_id = ? AND message_id = ?", (chat_id, message_id))
        .fetchone()
    )
    if row is not None:
        await bot.edit_message_text(
            text=feed_body(dict(row)),
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=feed_keyboard(dict(row)),
        )
    hint = "колонка «" + str(column["name"]) + "»" if mode == "column" else f"свои задачи: {mode}"
    await message.answer(f"закрепил: {hint}; переключить вид — кнопки под лентой")


@router.message(Command("next"))
async def cmd_next(message: Message, bot: Bot) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    task = board.next_task(st().conn, ctx.board_id, int(ctx.who.id))
    if task is None:
        await message.answer("очередь пуста")
        return
    task_id = int(task["id"])
    who = int(ctx.who.id)
    try:
        with tx(st().conn):
            board.assign(st().conn, task_id, who, who)
            board.move_task(st().conn, task_id, who, to="doing")
    except board.BoardError as exc:
        await message.answer(f"взял #{task_id}, но не смог положить в «В работе»: {exc}")
        await send_card(bot, int(message.chat.id), task_id)
        return
    await send_card(bot, int(message.chat.id), task_id)
    await push_feeds(bot, ctx.board_id)


@router.message(Command("mine"))
async def cmd_mine(message: Message) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    rows = board.mine(st().conn, int(ctx.who.id))
    if not rows:
        await message.answer("на тебе ничего нет")
        return
    lines = [
        f"<b>#{t['id']}</b> {render.esc(t['title'])} · {render.esc(t['column_name'])}" for t in rows[:20]
    ]
    await message.answer("<b>на тебе</b>\n" + "\n".join(lines))


@router.message(Command("find"))
async def cmd_find(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None or not (command.args or "").strip():
        await message.answer("/find экспорт")
        return
    rows = board.search(st().conn, ctx.board_id, command.args or "")
    if not rows:
        await message.answer("ничего не нашлось")
        return
    lines = [f"#{t['id']} {render.esc(str(t['title'])[:60])} · {render.esc(t['column_name'])}" for t in rows]
    await message.answer("\n".join(lines))


@router.message(Command("stale"))
async def cmd_stale(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    days = float((command.args or "5").split()[0] or 5)
    rows = board.stale_tasks(st().conn, ctx.board_id, days)
    if not rows:
        await message.answer(f"за {days:.0f} дней ничего не застряло")
        return
    lines = []
    for t in rows:
        where = render.esc(t["column_name"])
        lines.append(f"⌛ #{t['id']} {render.esc(str(t['title'])[:50])} — {t['age_days']} дн. в «{where}»")
    await message.answer("\n".join(lines))


@router.message(Command("move"))
async def cmd_move(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    args = (command.args or "").split(None, 1)
    if len(args) < 2:
        await message.answer("/move 12 в работе · /move 12 вперёд")
        return
    task_id, who, ref = _id_of(args[0]), int(ctx.who.id), args[1].strip()
    if ref in ("вперёд", "дальше", "next"):
        await mutate(message, bot, lambda: board.move_task(st().conn, task_id, who, step=1), task_id)
    elif ref in ("назад", "back"):
        await mutate(message, bot, lambda: board.move_task(st().conn, task_id, who, step=-1), task_id)
    else:
        await mutate(message, bot, lambda: board.move_task(st().conn, task_id, who, to=ref), task_id)
    await push_feeds(bot, ctx.board_id)


@router.message(Command("prio"))
async def cmd_prio(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    args = (command.args or "").split(None, 1)
    if len(args) < 2:
        await message.answer("/prio 12 высокий")
        return
    level = board.PRIO_ALIASES.get(args[1].lower())
    if level is None:
        await message.answer("приоритет: низкий, обычный, высокий, критичный")
        return
    task_id, who = _id_of(args[0]), int(ctx.who.id)
    await mutate(message, bot, lambda: board.set_priority(st().conn, task_id, who, level), task_id)


@router.message(Command("due"))
async def cmd_due(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    args = (command.args or "").split(None, 1)
    if not args:
        await message.answer("/due 12 завтра · /due 12 12.12 · /due 12 нет")
        return
    try:
        when = parse_due(args[1] if len(args) > 1 else None, st().tz)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    task_id, who = _id_of(args[0]), int(ctx.who.id)
    await mutate(message, bot, lambda: board.set_due(st().conn, task_id, who, when), task_id)


@router.message(Command("assign"))
async def cmd_assign(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    args = (command.args or "").split(None, 1)
    if not args:
        await message.answer("/assign 12 @anna · /assign 12 снять")
        return
    task_id, who = _id_of(args[0]), int(ctx.who.id)
    target = (args[1] if len(args) > 1 else "").strip()
    if target.lower() in ("снять", "none", "никто"):
        await mutate(message, bot, lambda: board.assign(st().conn, task_id, who, None), task_id)
        return
    person = board.user_by_username(st().conn, target)
    if person is None:
        await message.answer(f"не знаю {target}: сначала /invite {target}")
        return

    def _assign_and_notice() -> None:
        board.assign(st().conn, task_id, who, int(person["tg_user_id"]))
        if int(person["tg_user_id"]) != who:
            task = board.get_task(st().conn, task_id)
            lifecycle.enqueue(
                st().conn, int(person["tg_user_id"]), "assign",
                {"task": task_id, "title": task["title"], "actor": board.display_name(st().conn, who)},
                task_id,
            )

    await mutate(message, bot, _assign_and_notice, task_id)


def _helper_keyboard(ctx: Ctx, task_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Кнопки соисполнителей: ✅ — уже помогает, жми снова, чтобы снять."""
    helpers = {int(h["tg_user_id"]) for h in board.helpers_of(st().conn, task_id)}
    assignee = int(board.get_task(st().conn, task_id)["assignee_id"] or 0)
    rows = []
    for person in board.members(st().conn, ctx.area_id)[:16]:
        uid = int(person["user_id"])
        if uid == assignee:
            continue
        mark = "✅ " if uid in helpers else ""
        name = render.plain(board.display_name(st().conn, uid))
        rows.append([_btn(f"{mark}{name}", f"hmt:{task_id}:{uid}")])
    rows.append([_btn("✖ готово", "hmd:done")])
    who = ", ".join(
        render.esc(n) for n in sorted(board.display_name(st().conn, uid) for uid in helpers)
    ) or "<i>пока никто</i>"
    text = (
        f"<b>👥 соисполнители #{task_id}</b>\nсейчас помогают: {who}\n"
        "жми человека — добавится, жми снова — снимется"
    )
    return text, _kb(rows)


@router.message(Command("helper"))
async def cmd_helper(message: Message, bot: Bot, command: CommandObject) -> None:
    """Соисполнитель: /helper 12 @anna — добавить (или снять, если уже); /helper 12 — кнопки."""
    ctx = await scope(message)
    if ctx is None:
        return
    args = (command.args or "").split(None, 1)
    if not args or not args[0].isdigit():
        await message.answer("/helper 12 @anna — добавить или снять · /helper 12 — выбрать кнопками")
        return
    task_id, who = _id_of(args[0]), int(ctx.who.id)
    target = (args[1] if len(args) > 1 else "").strip()
    if not target:
        text, keys = _helper_keyboard(ctx, task_id)
        await message.answer(text, reply_markup=keys)
        return
    person = board.user_by_username(st().conn, target)
    if person is None:
        await message.answer(f"не знаю {target}: сначала /invite {target}")
        return
    uid = int(person["tg_user_id"])
    already = uid in {int(h["tg_user_id"]) for h in board.helpers_of(st().conn, task_id)}

    def _helper_toggle() -> None:
        if already:
            board.remove_helper(st().conn, task_id, who, uid)
            return
        board.add_helper(st().conn, task_id, who, uid)
        if uid != who:
            task = board.get_task(st().conn, task_id)
            lifecycle.enqueue(
                st().conn, uid, "helper",
                {"task": task_id, "title": task["title"], "actor": board.display_name(st().conn, who)},
                task_id,
            )

    await mutate(message, bot, _helper_toggle, task_id)


def _sub_hint() -> str:
    return "/sub 12 текст — добавить подзадачу к #12 · /sub 12 — список подзадач"


@router.message(Command("sub"))
async def cmd_sub(message: Message, bot: Bot, command: CommandObject) -> None:
    """Подзадача: /sub 12 купить доступы — создать; /sub 12 — список."""
    ctx = await scope(message)
    if ctx is None:
        return
    args = (command.args or "").split(None, 1)
    if not args or not args[0].isdigit():
        await message.answer(_sub_hint())
        return
    task_id, who = _id_of(args[0]), int(ctx.who.id)
    title = (args[1] if len(args) > 1 else "").strip()
    if not title:
        kids = board.children_of(st().conn, task_id)
        if not kids:
            await message.answer(f"у #{task_id} подзадач нет — {_sub_hint()}")
            return
        lines = [f"🧩 подзадачи #{task_id}:"]
        for s in kids:
            mark = "✅" if s["closed_at"] is not None else "⬜"
            lines.append(f"{mark} #{int(s['id'])} {render.esc(str(s['title']))}")
        await message.answer("\n".join(lines))
        return
    await mutate(message, bot, lambda: board.create_subtask(st().conn, task_id, who, title), task_id)


@router.message(Command("back"))
async def cmd_back(message: Message, bot: Bot, command: CommandObject) -> None:
    """Вернуть задачу выдавшему (автору): /back 12 [причина — станет заметкой]."""
    ctx = await scope(message)
    if ctx is None:
        return
    args = (command.args or "").split(None, 1)
    if not args:
        await message.answer("/back 12 жду доступ к тестам — вернуть задачу выдавшему")
        return
    task_id, who = _id_of(args[0]), int(ctx.who.id)
    reason = args[1].strip() if len(args) > 1 else ""

    def _back_and_notice() -> None:
        task, _moved = board.return_task(st().conn, task_id, who, reason or None)
        creator = int(task["created_by"])
        if creator != who:
            lifecycle.enqueue(
                st().conn, creator, "back",
                {"task": task_id, "title": task["title"], "actor": board.display_name(st().conn, who),
                 "reason": reason},
                task_id,
            )

    await mutate(message, bot, _back_and_notice, task_id)


@router.message(Command("ask"))
async def cmd_ask(message: Message, bot: Bot, command: CommandObject) -> None:
    """Запрос статуса: /ask @ivan [о чём] или /ask all — по всем сразу.

    Человеку в личку уходит список его открытых задач с кнопками; ответ по
    каждой сохраняется заметкой на задаче и прилетает заказчику.
    """
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split(None, 1)
    if not parts:
        await message.answer(
            "/ask @ivan нужен статус — спрошу в личке по всем его задачам · /ask all — по всем сразу"
        )
        return
    who = int(ctx.who.id)
    handle = parts[0].lstrip("@")
    intro = parts[1].strip() if len(parts) > 1 else "как продвигается?"
    try:
        with tx(st().conn):
            board.require(st().conn, who, ctx.area_id, "task.update.any")
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    if handle.lower() in ("all", "все", "всех", "всеми"):
        asked, missed, total = 0, [], 0
        for person_id in board.open_assignees(st().conn, ctx.area_id):
            tasks = board.open_tasks_by(st().conn, ctx.area_id, person_id)
            total += len(tasks)
            if await _ask_person(bot, person_id, who, tasks, intro):
                asked += 1
            else:
                missed.append(str(board.display_name(st().conn, person_id)))
        if not asked:
            await message.answer("никто из исполнителей не отвечает боту — запросы не дойдут")
            return
        tail = f"; не дошло до: {render.esc(', '.join(missed))}" if missed else ""
        await message.answer(f"спросил {asked} чел. суммарно по {total} задачам{tail}")
        return
    person = board.user_by_username(st().conn, handle)
    if person is None:
        await message.answer(f"я ещё не видел @{handle}: пусть человек напишет мне /start")
        return
    target = int(person["tg_user_id"])
    with tx(st().conn):
        tasks = board.open_tasks_by(st().conn, ctx.area_id, target)
    if not tasks:
        await message.answer(f"на {render.esc(board.display_name(st().conn, target))} открытых задач нет")
        return
    if not await _ask_person(bot, target, who, tasks, intro):
        await message.answer(f"{board.display_name(st().conn, target)} не отвечает боту — запрос не дойдёт")
        return
    await message.answer(
        f"спросил {render.esc(board.display_name(st().conn, target))} "
        f"по {len(tasks)} задачам — он ответит в личке"
    )


async def _ask_person(bot: Bot, target: int, asker: int, tasks: list[dict[str, Any]], intro: str) -> bool:
    """Личка с задачами и кнопками: True, если человек её получил."""
    lines = [
        f"❓ {render.esc(board.display_name(st().conn, asker))} спрашивает про задачи\n"
        f"{render.esc(intro)}",
    ]
    for t in tasks[:10]:
        line = f"#{t['id']} {render.esc(str(t['title']))} · {render.esc(str(t['column_name']))}"
        if t["due_at"] is not None:
            line += f" · срок {render.stamp(int(t['due_at']), st().tz, '%d.%m')}"
        lines.append(line)
    lines.append("нажми на задачу и напиши короткий ответ — он попадёт на задачу "
                 "и в ответ заказчику")
    rows = [
        [
            InlineKeyboardButton(
                text=f"#{t['id']} {str(t['title'])[:24]}", callback_data=f"aq:{int(t['id'])}:{asker}"
            )
        ]
        for t in tasks[:10]
    ]
    try:
        await bot.send_message(
            target, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
        )
    except (TelegramForbiddenError, TelegramBadRequest):
        return False
    return True


async def _person_card(cb: CallbackQuery, bot: Bot, chat_id: int, area_id: int, target: int) -> None:
    """Карточка человека: роль, отпуск, его открытые задачи и типовые действия."""
    conn = st().conn
    name = board.display_name(conn, target)
    role = board.role_of(conn, target, area_id)
    role_label = board.ROLE_LABEL.get(str(role), "гость")
    lines = [f"👤 {render.esc(name)} — {role_label}"]
    if board.on_vacation(conn, target, now()):
        lines.append("🏖 в отпуске — назначения и напоминания ждут")
    tasks = board.open_tasks_by(conn, area_id, target)
    if not tasks:
        lines.append("открытых задач нет")
    for t in tasks[:10]:
        line = f"#{t['id']} {render.esc(str(t['title']))} · {render.esc(str(t['column_name']))}"
        if t["due_at"] is not None:
            line += f" · срок {render.stamp(int(t['due_at']), st().tz, '%d.%m')}"
        lines.append(line)
    if len(tasks) > 10:
        lines.append(f"…и ещё {len(tasks) - 10}")
    row: list[InlineKeyboardButton] = []
    handle = conn.execute(
        "SELECT username FROM users WHERE tg_user_id = ?", (target,)
    ).fetchone()
    if handle is not None and handle["username"]:
        row = [
            _btn("❓ спросить", f"do:ask:@{handle['username']}"),
            _btn("🤝 передать дела", f"gvn:{target}"),
            _btn("🏖 в отпуск", f"avn:{target}"),
        ]
    await bot.send_message(chat_id, "\n".join(lines), reply_markup=_kb([row] if row else []))
    await cb.answer()


async def _person_flow(message: Message, bot: Bot, chat_id: int, action: str, text: str) -> None:
    """Однострочник после кнопки карточки человека: «@nick <дело>» в команду."""
    name_cmd = "give" if action.startswith("gvn:") else "away"
    target = int(action.split(":", 1)[1])
    flow_clear(chat_id)
    if text.lower() in ("отмена", "cancel", "/cancel"):
        await message.answer("отменил", reply_markup=menu_main())
        return
    handle = st().conn.execute(
        "SELECT username FROM users WHERE tg_user_id = ?", (target,)
    ).fetchone()
    if handle is None or not handle["username"]:
        await message.answer("у человека нет @username — команда не выйдет")
        return
    await run_command(message, bot, name_cmd, f"@{handle['username']} {text}".strip())


async def _status_answer(message: Message, bot: Bot, chat_id: int, action: str, text: str) -> None:
    """Ответ исполнителя на запрос статуса: комментарий → задача + заказчику."""
    _, asker, task_id = action.split(":")
    flow_clear(chat_id)
    if text.lower() in ("отмена", "cancel", "/cancel"):
        await message.answer("отменил")
        return
    who = int(message.from_user.id) if message.from_user else chat_id
    try:
        with tx(st().conn):
            board.add_note(st().conn, int(task_id), who, text)
            task = board.get_task(st().conn, int(task_id))
            lifecycle.enqueue(
                st().conn, int(asker), "status",
                {"task": int(task_id), "title": task["title"],
                 "actor": board.display_name(st().conn, who), "text": text},
                int(task_id),
            )
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await message.answer(
        "отправил: комментарий лежит на задаче, заказчик уведомлён.\n"
        "по остальным задачам — жми кнопки в сообщении выше"
    )


async def _task_text(message: Message, bot: Bot, chat_id: int, action: str, name: str) -> None:
    """Однострочный ответ после кнопки карточки: «номер + текст» в команду."""
    task_id = int(action.split(":", 1)[1])
    flow_clear(chat_id)
    text = (message.text or "").strip()
    if text.lower() in ("отмена", "cancel", "/cancel"):
        await message.answer("отменил", reply_markup=menu_main())
        return
    await run_command(message, bot, name, f"{task_id} {text}".strip())


@router.message(Command("block"))
async def cmd_block(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    args = (command.args or "").split(None, 1)
    if not args:
        await message.answer("/block 12 ждём доступ к тестам")
        return
    task_id, who = _id_of(args[0]), int(ctx.who.id)
    reason = args[1] if len(args) > 1 else None
    await mutate(message, bot, lambda: board.block_task(st().conn, task_id, who, reason), task_id)


@router.message(Command("unblock"))
async def cmd_unblock(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    task_id, who = _id_of(command.args or ""), int(ctx.who.id)
    await mutate(message, bot, lambda: board.unblock_task(st().conn, task_id, who), task_id)


@router.message(Command("depends"))
async def cmd_depends(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split()
    if len(parts) < 2:
        await message.answer("/depends 12 8 — задача 12 ждёт 8 · /depends 12 -8 — снять")
        return
    task_id, who = _id_of(parts[0]), int(ctx.who.id)
    try:
        blocker_id = int(parts[1].lstrip("-"))
    except ValueError:
        await message.answer("блокёр — номер задачи: /depends 12 8")
        return
    try:
        with tx(st().conn):
            if parts[1].startswith("-"):
                left = board.unlink(st().conn, task_id, blocker_id, who)[1]
            else:
                board.depend(st().conn, task_id, blocker_id, who)
                left = False
    except (board.BoardError, ValueError) as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, task_id)
    await push_card(bot, blocker_id)
    if left:
        await message.answer(
            f"зависимость снята; задача в «Блоке» — причину теперь правь сам: /block {task_id}"
        )


@router.message(Command("edit"))
async def cmd_edit(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split(None, 1)
    if len(parts) < 2:
        await message.answer("/edit 12 новый заголовок")
        return
    task_id = _id_of(parts[0])
    await mutate(
        message, bot, lambda: board.set_title(st().conn, task_id, int(ctx.who.id), parts[1]), task_id
    )


@router.message(Command("desc"))
async def cmd_desc(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split(None, 1)
    if not parts:
        await message.answer("/desc 12 что сделать и как понять, что готово · «нет» — очистить")
        return
    task_id = _id_of(parts[0])
    text = None if len(parts) < 2 or parts[1].strip().lower() in ("нет", "off", "-") else parts[1].strip()
    await mutate(
        message, bot, lambda: board.set_description(st().conn, task_id, int(ctx.who.id), text), task_id
    )


@router.message(Command("watch"))
async def cmd_watch(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split()
    if not parts:
        await message.answer("/watch 12 — следить; /watch off 12 — снять")
        return
    off = parts[0].lower() in ("off", "выкл")
    task_id = _id_of(parts[1] if off and len(parts) > 1 else parts[0])
    on = not off
    with tx(st().conn):
        board.set_watch(st().conn, task_id, int(ctx.who.id), on)
    await message.answer(
        f"следишь за #{task_id}: закрытие и комментарии придут в личку"
        if on
        else f"с подписки снял #{task_id}"
    )


@router.message(Command("note"))
async def cmd_note(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    args = (command.args or "").split(None, 1)
    if not args:
        await message.answer("/note 12 что выяснилось · /note del 34 — снять заметку")
        return
    who = int(ctx.who.id)
    if args[0].lower() in ("del", "delete", "удалить"):
        if len(args) < 2 or not args[1].strip().isdigit():
            await message.answer("/note del 34 — id заметки виден в /history 12")
            return
        task_id = 0
        try:
            with tx(st().conn):
                row = board.delete_note(st().conn, int(args[1].strip()), who)
                task_id = int(row["task_id"])
        except board.BoardError as exc:
            await message.answer(str(exc))
            return
        await after_change(bot, task_id)
        return
    if len(args) < 2:
        await message.answer("/note 12 что выяснилось · /note del 34 — снять заметку")
        return
    task_id = _id_of(args[0])
    try:
        with tx(st().conn):
            board.add_note(st().conn, task_id, who, args[1])
            _mention_notices(who, task_id, args[1])
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, task_id)


@router.message(Command("check"))
async def cmd_check(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split(None, 2)
    if len(parts) < 2:
        await message.answer("/check 12 add пункт · /check 12 2 · /check 12 del 2")
        return
    task_id, who = _id_of(parts[0]), int(ctx.who.id)
    try:
        with tx(st().conn):
            if parts[1].lower() == "add":
                board.add_check(st().conn, task_id, parts[2] if len(parts) > 2 else "?", actor_id=who)
            elif parts[1].lower() in ("del", "delete", "удалить"):
                board.delete_check(st().conn, task_id, int(parts[2] if len(parts) > 2 else parts[1]), who)
            else:
                board.toggle_check(st().conn, task_id, int(parts[1]), who)
    except (board.BoardError, ValueError) as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, task_id)


def _pick_label(conn: sqlite3.Connection, area_id: int, name: str) -> dict[str, Any]:
    """Ярлык словаря области по имени; имя нормализуется, как при создании."""
    clean = name.lstrip("#").strip().lower()
    row = conn.execute("SELECT * FROM labels WHERE area_id = ? AND name = ?", (area_id, clean)).fetchone()
    if row is None:
        raise board.NotFound(f"ярлыка «{clean}» в области нет")
    return dict(row)


@router.message(Command("labels"))
async def cmd_labels(message: Message) -> None:
    """Словарь ярлыков области: имя, цвет, сколько задач висит."""
    ctx = await scope(message)
    if ctx is None:
        return
    rows = board.list_labels(st().conn, ctx.area_id)
    if not rows:
        await message.answer(
            "ярлыков нет: /label 12 hotfix или /label create hotfix", reply_markup=menu_main()
        )
        return
    lines = []
    for row in rows:
        mark = " · словарь" if int(row["explicit"] or 0) else ""
        lines.append(
            f"#{row['id']} {row['color'] or '⚪'} <b>{render.esc(str(row['name']))}</b>: "
            f"{row['usage']} задач{mark}"
        )
    hint = "/label rename старое новое · /label delete имя · /label color имя 🔴"
    await message.answer("\n".join(lines) + f"\n\n<code>{render.esc(hint)}</code>")


@router.message(Command("label"))
async def cmd_label(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split()
    who = int(ctx.who.id)
    dict_step = bool(parts) and parts[0].lower() in (
        "create",
        "rename",
        "del",
        "delete",
        "удалить",
        "color",
    )
    if dict_step:
        try:
            with tx(st().conn):
                if parts[0].lower() == "create" and len(parts) > 1:
                    made = board.create_label(st().conn, ctx.area_id, parts[1], who)
                    await message.answer(f"ярлык «{made['name']}» в словаре")
                elif parts[0].lower() == "rename" and len(parts) > 2:
                    row = _pick_label(st().conn, ctx.area_id, parts[1])
                    made = board.rename_label(st().conn, int(row["id"]), parts[2], who)
                    await message.answer(f"ярлык «{row['name']}» → «{made['name']}»")
                elif parts[0].lower() in ("del", "delete", "удалить") and len(parts) > 1:
                    row = _pick_label(st().conn, ctx.area_id, parts[1])
                    board.delete_label(st().conn, int(row["id"]), who)
                    await message.answer(f"ярлык «{row['name']}» удалён из словаря")
                elif parts[0].lower() == "color" and len(parts) > 2:
                    row = _pick_label(st().conn, ctx.area_id, parts[1])
                    made = board.set_label_color(st().conn, int(row["id"]), parts[2], who)
                    await message.answer(f"ярлык «{made['name']}» — {made['color']}")
                else:
                    await message.answer(
                        "/label create hotfix · /label rename старое новое · "
                        "/label delete имя · /label color имя 🔴"
                    )
        except board.BoardError as exc:
            await message.answer(str(exc))
        return
    if len(parts) < 2:
        await message.answer(
            "/label 12 hotfix · /label 12 -hotfix · /label create hotfix · /labels — словарь"
        )
        return
    task_id, name = _id_of(parts[0]), parts[1]
    try:
        with tx(st().conn):
            if name.startswith("-"):
                board.remove_label(st().conn, task_id, name[1:], who)
            else:
                board.add_label(st().conn, task_id, name, who)
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, task_id)


@router.message(Command("limit"))
async def cmd_limit(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split()
    if len(parts) < 2:
        await message.answer("/limit doing 3 · /limit review off")
        return
    limit = None if parts[1].lower() in ("off", "нет", "-") else int(parts[1])
    try:
        with tx(st().conn):
            column = board.set_wip(st().conn, ctx.board_id, parts[0], limit, int(ctx.who.id))
    except (board.BoardError, ValueError) as exc:
        await message.answer(str(exc))
        return
    shown = column["wip_limit"] if column["wip_limit"] is not None else "без лимита"
    await message.answer(f"лимит «{column['name']}»: {shown}")


@router.message(Command("undo"))
async def cmd_undo(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    if (command.args or "").strip().lower() in ("list", "список"):
        steps = board.undo_history(st().conn, int(ctx.who.id))
        if not steps:
            await message.answer("нечего отменять")
            return
        lines = [
            f"{s['id']} · {s['kind']} · #{s['task_id']} {s['title'][:40]}" for s in steps[:10]
        ]
        rows = [[InlineKeyboardButton(text=f"↩ {s['id']}", callback_data=f"ud:{s['id']}")] for s in steps[:8]]
        await message.answer(
            "что можно отменить (жми или /undo без выбора):\n" + "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        return
    try:
        with tx(st().conn):
            note = board.undo_last(st().conn, int(ctx.who.id))
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await message.answer(note)
    await push_feeds(bot, ctx.board_id)


@router.message(Command("archive"))
async def cmd_archive(message: Message, bot: Bot, command: CommandObject) -> None:
    """Архив доски: список, прятание задачи и возврат."""
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split()
    who = int(ctx.who.id)
    conn = st().conn
    if not parts:
        rows = board.archived_tasks(conn, ctx.board_id)
        if not rows:
            await message.answer("архив пуст")
            return
        lines = [f"🗄 #{t['id']} {t['title'][:50]}" for t in rows[:20]]
        kb_rows = [
            [InlineKeyboardButton(text=f"↩ #{t['id']}", callback_data=f"au:{int(t['id'])}")] for t in rows[:8]
        ]
        await message.answer(
            "архив доски:\n" + "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows)
        )
        return
    try:
        card_rows: list[tuple[int, int]] = []
        with tx(conn):
            if parts[0].lower() in ("off", "верни", "вернуть"):
                if len(parts) < 2:
                    raise board.BadInput("вернуть из архива: /archive off 12")
                task = board.unarchive_task(conn, int(parts[1]), who)
                card_rows = card_rows_of(int(task["id"]))
                note = f"вернул из архива: #{task['id']} {task['title']}"
            else:
                task = board.archive_task(conn, int(parts[0]), who)
                card_rows = card_rows_of(int(task["id"]))
                note = f"🗄 в архиве: #{task['id']} {task['title']}"
        await _archived_cards(bot, card_rows, task, task["archived_at"] is not None)
    except (board.BoardError, ValueError) as exc:
        await message.answer(str(exc))
        return
    await message.answer(note)
    await push_feeds(bot, ctx.board_id)


@router.message(Command("views"))
async def cmd_views(message: Message) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    rows = board.list_views(st().conn, ctx.area_id, int(ctx.who.id))
    if not rows:
        await message.answer(
            "сохранённых фильтров нет: /view create имя [колонка очередь ярлык #важное "
            "приоритет высокий для @anna все архив текст]"
        )
        return
    lines = [f"{v['id']} · {v['name']} · {_view_line(v)}" for v in rows]
    await message.answer("фильтры:\n" + "\n".join(lines))


def _view_line(view_row: dict[str, Any]) -> str:
    """Описание фильтров одной строкой."""
    filters = json.loads(str(view_row["filters"] or "{}"))
    bits = []
    if filters.get("column"):
        bits.append(f"колонка {filters['column']}")
    if filters.get("label"):
        bits.append(f"ярлык #{filters['label']}")
    if filters.get("priority") is not None:
        bits.append(f"приоритет {board.PRIO_LABEL[int(filters['priority'])]}")
    if filters.get("assignee_id") is not None:
        bits.append(f"для {board.display_name(st().conn, int(filters['assignee_id']))}")
    if filters.get("q"):
        bits.append(f"текст «{filters['q']}»")
    if not filters.get("only_open", True):
        bits.append("все")
    if filters.get("archived"):
        bits.append("архив")
    return ", ".join(bits) or "без условий"


def _view_filters_from_text(text: str, who: int) -> dict[str, Any]:
    """Фильтры из человеческой строки: колонка/ярлык/приоритет/для/все/архив + остаток как текст."""
    filters: dict[str, Any] = {}
    free: list[str] = []
    words = text.split()
    i = 0
    while i < len(words):
        word = words[i].lower()
        nxt = words[i + 1] if i + 1 < len(words) else ""
        if word in ("колонка", "колонке") and nxt:
            filters["column"] = nxt.lower()
            i += 2
        elif word in ("ярлык", "ярлыку", "метка", "метку") and nxt:
            filters["label"] = nxt.lstrip("#").lower()
            i += 2
        elif word == "приоритет" and nxt.lower() in board.PRIO_ALIASES:
            filters["priority"] = board.PRIO_ALIASES[nxt.lower()]
            i += 2
        elif word in ("для", "исполнитель") and nxt:
            handle = nxt.lstrip("@").lower()
            if handle in ("мне", "меня", "себе"):
                filters["assignee_id"] = who
            else:
                person = board.user_by_username(st().conn, handle)
                if person is None:
                    raise board.BadInput(f"не знаю человека @{handle}")
                filters["assignee_id"] = int(person["tg_user_id"])
            i += 2
        elif word in ("все", "закрытые"):
            filters["only_open"] = False
            i += 1
        elif word in ("архив", "архивные"):
            filters["archived"] = True
            i += 1
        else:
            free.append(words[i])
            i += 1
    if free:
        filters["q"] = " ".join(free)
    return filters


@router.message(Command("view"))
async def cmd_view(message: Message, command: CommandObject) -> None:
    """Сохранённый фильтр: создать, запустить, поделиться, удалить."""
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split()
    who = int(ctx.who.id)
    conn = st().conn
    action = parts[0].lower() if parts else "run"
    try:
        if action in ("create", "создать"):
            if len(parts) < 2:
                raise board.BadInput("название фильтра: /view create имя [условия]")
            filters = _view_filters_from_text(" ".join(parts[2:]), who)
            made = board.create_view(conn, ctx.area_id, who, parts[1], filters)
            await message.answer(
                f"фильтр {made['id']}: {made['name']} · {_view_line(made)} — /view run {made['id']}"
            )
            return
        if action in ("share", "поделиться") and len(parts) > 2:
            person = board.user_by_username(conn, parts[2].lstrip("@"))
            if person is None:
                raise board.BadInput(f"не знаю человека @{parts[2].lstrip('@')}")
            role = "edit" if len(parts) > 3 and parts[3].lower() in ("правка", "edit") else "view"
            board.share_view(conn, int(parts[1]), who, int(person["tg_user_id"]), role)
            await message.answer(f"фильтр {parts[1]} открыт для @{person['username']}")
            return
        if action in ("del", "delete", "удалить") and len(parts) > 1:
            gone = board.delete_view(conn, int(parts[1]), who)
            await message.answer(f"фильтр удалён: {gone['name']}")
            return
        view_id = int(parts[1]) if action in ("run", "запуск") and len(parts) > 1 else int(action)
        tasks = board.run_view(conn, view_id, who)
    except (board.BoardError, ValueError) as exc:
        await message.answer(str(exc))
        return
    if not tasks:
        await message.answer("фильтр не дал задач")
        return
    lines = [f"#{t['id']} [{t['column_name']}] {str(t['title'])[:50]}" for t in tasks]
    await message.answer("\n".join(lines))


@router.message(Command("repeat"))
async def cmd_repeat(message: Message, bot: Bot, command: CommandObject) -> None:
    """Повтор задачи: /repeat 12 каждый пн · /repeat 12 нет."""
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split(None, 1)
    if not parts or not parts[0].isdigit():
        await message.answer(
            "повтор: /repeat 12 каждый день · по будням · каждый пн · каждые 3 дня · "
            "каждый месяц · нет"
        )
        return
    task_id = int(parts[0])
    spec = parts[1] if len(parts) > 1 else "нет"
    try:
        with tx(st().conn):
            t = board.set_recurrence(st().conn, task_id, int(ctx.who.id), spec, st().tz)
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, task_id)
    label = recurrence_label(str(t["recurrence"])) if t["recurrence"] else ""
    await message.answer(f"#{task_id}: повтор — {label}" if label else f"#{task_id}: повтор снят")


async def _repeat_text(message: Message, bot: Bot, chat_id: int, action: str, text: str) -> None:
    """Ответ на вопрос «как повторять» с кнопки 🔁."""
    task_id = int(action.split(":", 1)[1])
    if text.lower() in ("отмена", "cancel", "/cancel"):
        flow_clear(chat_id)
        await message.answer("отменил", reply_markup=menu_main())
        return
    ctx = await scope(message)
    if ctx is None:
        flow_clear(chat_id)
        return
    try:
        with tx(st().conn):
            t = board.set_recurrence(st().conn, task_id, int(ctx.who.id), text, st().tz)
    except board.BoardError as exc:
        await message.answer(f"{exc}\nнапиши правило ещё раз или «отмена»")
        return
    flow_clear(chat_id)
    await after_change(bot, task_id)
    label = recurrence_label(str(t["recurrence"])) if t["recurrence"] else ""
    await message.answer(f"#{task_id}: повтор — {label}" if label else f"#{task_id}: повтор снят")


# --- приёмка, время, отпуск, передача, масса ------------------------------


async def _set_accept_answer(message: Message, bot: Bot, task_id: int, who: int, target: str) -> None:
    """Общая часть /review и ответа с кнопки «🔎 приёмка»."""
    if target.strip().lower() in ("-", "нет", "снять", "off"):
        person_id = None
    else:
        person = board.user_by_username(st().conn, target)
        if person is None:
            await message.answer(f"не знаю {target}: сначала /invite {target}")
            return
        person_id = int(person["tg_user_id"])
    try:
        with tx(st().conn):
            t = board.set_acceptance(st().conn, task_id, who, person_id)
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, task_id)
    if t["accept_by_id"] is None:
        await message.answer(f"#{task_id}: приёмка снята")
    else:
        name = board.display_name(st().conn, int(t["accept_by_id"]))
        await message.answer(f"#{task_id}: закрывает только {name}")


@router.message(Command("review"))
async def cmd_review(message: Message, bot: Bot, command: CommandObject) -> None:
    """Приёмка: /review 12 @anna · /review 12 -."""
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split(None, 1)
    if not parts or not parts[0].isdigit():
        await message.answer("/review 12 @anna — закрывать только заказчику · /review 12 - — снять")
        return
    await _set_accept_answer(message, bot, int(parts[0]), int(ctx.who.id), parts[1] if len(parts) > 1 else "")


async def _accept_text(message: Message, bot: Bot, chat_id: int, action: str, text: str) -> None:
    """Ответ на вопрос «кто принимает» с кнопки 🔎."""
    task_id = int(action.split(":", 1)[1])
    if text.lower() in ("отмена", "cancel", "/cancel"):
        flow_clear(chat_id)
        await message.answer("отменил", reply_markup=menu_main())
        return
    ctx = await scope(message)
    if ctx is None:
        flow_clear(chat_id)
        return
    flow_clear(chat_id)
    await _set_accept_answer(message, bot, task_id, int(ctx.who.id), text)


async def _back_text(message: Message, bot: Bot, chat_id: int, action: str, text: str) -> None:
    """Ответ на вопрос «зачем возвращаешь» с кнопки ↩."""
    task_id = int(action.split(":", 1)[1])
    flow_clear(chat_id)
    if text.lower() in ("отмена", "cancel", "/cancel"):
        await message.answer("отменил", reply_markup=menu_main())
        return
    reason = "" if text.lower() in ("вернуть", "без причины") else text
    await run_command(message, bot, "back", f"{task_id} {reason}".strip())


async def _block_note_text(message: Message, bot: Bot, chat_id: int, action: str, text: str) -> None:
    """Ответ на вопрос «новая причина блока?» с кнопки ✏️."""
    task_id = int(action.split(":", 1)[1])
    flow_clear(chat_id)
    if text.lower() in ("отмена", "cancel", "/cancel"):
        await message.answer("отменил", reply_markup=menu_main())
        return
    who = int(message.from_user.id) if message.from_user else 0
    with tx(st().conn):
        board.add_note(st().conn, task_id, who, f"блок обновлён: {text}")
        st().conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now(), task_id))
        st().conn.execute("DELETE FROM reminders WHERE task_id = ? AND kind = 'blockedask'", (task_id,))
    await after_change(bot, task_id, [])
    await message.answer(f"причина #{task_id} обновлена", reply_markup=menu_main())


async def _sub_text(message: Message, bot: Bot, chat_id: int, action: str, text: str) -> None:
    """Ответ на вопрос «как назвать подзадачу?» с кнопки 🧩."""
    task_id = int(action.split(":", 1)[1])
    flow_clear(chat_id)
    if text.lower() in ("отмена", "cancel", "/cancel"):
        await message.answer("отменил", reply_markup=menu_main())
        return
    await run_command(message, bot, "sub", f"{task_id} {text}")


@router.message(Command("est"))
async def cmd_est(message: Message, bot: Bot, command: CommandObject) -> None:
    """Оценка: /est 12 2ч · /est 12 нет."""
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split(None, 1)
    if not parts or not parts[0].isdigit():
        await message.answer("/est 12 2ч · 90м · 1ч30м · нет — снять оценку")
        return
    try:
        minutes = parse_minutes(parts[1] if len(parts) > 1 else None)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    try:
        with tx(st().conn):
            board.set_estimate(st().conn, int(parts[0]), int(ctx.who.id), minutes)
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, int(parts[0]))
    label = minutes_label(minutes) if minutes else "снята"
    await message.answer(f"#{parts[0]}: оценка {label}" if minutes else f"#{parts[0]}: оценка снята")


@router.message(Command("spent"))
async def cmd_spent(message: Message, bot: Bot, command: CommandObject) -> None:
    """Приписать время: /spent 12 1ч30м · /spent 12 нет — обнулить."""
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split(None, 1)
    if not parts or not parts[0].isdigit():
        await message.answer("/spent 12 1ч30м — добавить к потраченному · /spent 12 нет — обнулить")
        return
    task_id = int(parts[0])
    try:
        minutes = parse_minutes(parts[1] if len(parts) > 1 else None)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    try:
        with tx(st().conn):
            t = board.add_spent(st().conn, task_id, int(ctx.who.id), minutes)
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, task_id)
    if minutes is None:
        await message.answer(f"#{task_id}: счётчик времени обнулён")
    else:
        await message.answer(
            f"#{task_id}: потрачено {minutes_label(int(t['spent_min'] or 0))}"
        )


@router.message(Command("away"))
async def cmd_away(message: Message, bot: Bot, command: CommandObject) -> None:
    """Отпуск: /away 20.01 · /away @anna 20.01 · /away нет."""
    ctx = await scope(message)
    if ctx is None:
        return
    who = int(ctx.who.id)
    parts = (command.args or "").split()
    if not parts:
        row = st().conn.execute(
            "SELECT vacation FROM area_members WHERE area_id = ? AND user_id = ?",
            (ctx.area_id, who),
        ).fetchone()
        if row and int(row["vacation"]) > now():
            until = render.stamp(int(row["vacation"]), st().tz, "%d.%m")
            await message.answer(f"ты в отпуске до {until} · /away нет — снять")
        else:
            await message.answer(
                "отпуска нет: /away 20.01 — до даты · /away @anna 20.01 — про коллегу",
                reply_markup=menu_main(),
            )
        return
    target = who
    if parts[0].startswith("@"):
        person = board.user_by_username(st().conn, parts[0])
        if person is None:
            await message.answer(f"не знаю {parts[0]}: сначала /invite {parts[0]}")
            return
        target = int(person["tg_user_id"])
        parts = parts[1:]
    spec = parts[0] if parts else ""
    try:
        until = parse_due(spec, st().tz)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    try:
        with tx(st().conn):
            board.set_vacation(st().conn, ctx.area_id, who, target, until)
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    name = board.display_name(st().conn, target)
    if until is None:
        await message.answer(f"{name}: отпуск снят")
        return
    until_txt = render.stamp(int(until), st().tz, "%d.%m")
    await message.answer(f"{name}: отпуск до {until_txt} · дела передаст /give {name} @ivan")


@router.message(Command("give"))
async def cmd_give(message: Message, bot: Bot, command: CommandObject) -> None:
    """Передача дел: /give @anna @ivan — все открытые задачи."""
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split()
    if len(parts) < 2:
        await message.answer("/give @anna @ivan — открытые задачи одной области другому")
        return
    src = board.user_by_username(st().conn, parts[0])
    dst = board.user_by_username(st().conn, parts[1])
    if src is None or dst is None:
        await message.answer("сначала /invite обоих: /give @anna @ivan")
        return
    try:
        with tx(st().conn):
            moved = board.transfer_tasks(st().conn, ctx.area_id, int(ctx.who.id),
                                         int(src["tg_user_id"]), int(dst["tg_user_id"]))
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await message.answer(
        f"{board.display_name(st().conn, int(src['tg_user_id']))} → "
        f"{board.display_name(st().conn, int(dst['tg_user_id']))}: передано {moved}",
        reply_markup=menu_main(),
    )
    await push_feeds(bot, ctx.board_id)


@router.message(Command("bulk"))
async def cmd_bulk(message: Message, bot: Bot, command: CommandObject) -> None:
    """Масса: /bulk close 3 5 7 · /bulk move «в работе» 3 5 · /bulk assign @ivan 3 5."""
    ctx = await scope(message)
    if ctx is None:
        return
    who = int(ctx.who.id)
    tokens = (command.args or "").split()
    if not tokens:
        await message.answer(
            "/bulk close 3 5 7 · /bulk move в_работе 3 5 · /bulk prio высокий 3 5 · "
            "/bulk assign @ivan 3 5 · /bulk unassign 3 5"
        )
        return
    action = tokens[0].lower()
    arg_parts, ids = [], []
    for tok in tokens[1:]:
        if tok.isdigit():
            ids.append(int(tok))
        else:
            arg_parts.append(tok.replace("_", " "))
    arg = " ".join(arg_parts)
    if not ids:
        await message.answer("укажи номера задач: /bulk close 3 5 7")
        return
    results = []
    for task_id in ids:
        try:
            with tx(st().conn):
                if action in ("close", "закрой", "готово"):
                    board.close_task(st().conn, task_id, who)
                elif action in ("move", "перенеси"):
                    board.move_task(st().conn, task_id, who, to=arg)
                elif action in ("prio", "приоритет"):
                    level = board.PRIO_ALIASES.get(arg.lower())
                    if level is None:
                        raise board.BadInput("приоритет: низкий, обычный, высокий, критичный")
                    board.set_priority(st().conn, task_id, who, level)
                elif action in ("assign", "назначь"):
                    person = board.user_by_username(st().conn, arg)
                    if person is None:
                        raise board.BadInput(f"не знаю {arg}: сначала /invite {arg}")
                    board.assign(st().conn, task_id, who, int(person["tg_user_id"]))
                elif action in ("unassign", "сними"):
                    board.assign(st().conn, task_id, who, None)
                else:
                    await message.answer(
                        "масса умеет: close, move, prio, assign, unassign"
                    )
                    return
            results.append(f"#{task_id} ок")
        except board.BoardError as exc:
            results.append(f"#{task_id}: {exc}")
    for task_id in ids:
        with contextlib.suppress(board.BoardError):
            await after_change(bot, task_id)
    await message.answer("\n".join(results))


@router.message(Command("type"))
async def cmd_type(message: Message, bot: Bot, command: CommandObject) -> None:
    """Типы задач: /type · /type create Bug · /type 12 bug · /type del Bug."""
    ctx = await scope(message)
    if ctx is None:
        return
    who = int(ctx.who.id)
    parts = (command.args or "").split(None, 1)
    head = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    try:
        if head == "create" and rest:
            with tx(st().conn):
                made = board.create_type(st().conn, ctx.area_id, who, rest)
            await message.answer(f"тип «{render.esc(str(made['name']))}» заведён")
            return
        if head == "del" and rest:
            found = board._pick_type(st().conn, ctx.area_id, rest)
            with tx(st().conn):
                name = board.delete_type(st().conn, int(found["id"]), who)
            await message.answer(f"тип «{render.esc(name)}» удалён")
            return
        if parts and parts[0].isdigit():
            task_id = int(parts[0])
            ref = rest
            type_id = None
            if ref and ref.lower() not in ("-", "нет"):
                type_id = int(board._pick_type(st().conn, ctx.area_id, ref)["id"])
            with tx(st().conn):
                board.set_task_type(st().conn, task_id, who, type_id)
            await after_change(bot, task_id)
            name = board.type_of(st().conn, task_id)
            await message.answer(f"#{task_id}: тип — {render.esc(name)}" if name else f"#{task_id}: тип снят")
            return
        items = board.list_types(st().conn, ctx.area_id)
    except (board.BoardError, ValueError) as exc:
        await message.answer(str(exc))
        return
    if not items:
        await message.answer(
            "типов нет: /type create Bug · /type 12 bug — повесить на задачу", reply_markup=menu_main()
        )
        return
    lines = [
        f"· <b>{render.esc(str(i['name']))}</b> ({i['slug']}) — {i['open_tasks']} открытых"
        for i in items
    ]
    await message.answer("\n".join(lines), reply_markup=menu_main())


@router.message(Command("tpl"))
async def cmd_tpl(message: Message, bot: Bot, command: CommandObject) -> None:
    """Шаблоны: /tpl save 12 Название · /tpl Название · /tpl del Название."""
    ctx = await scope(message)
    if ctx is None:
        return
    who = int(ctx.who.id)
    parts = (command.args or "").split(None, 2)
    head = parts[0].lower() if parts else ""
    try:
        if head == "save" and len(parts) > 2 and parts[1].isdigit():
            with tx(st().conn):
                made = board.save_template(st().conn, int(parts[1]), who, parts[2])
            await message.answer(f"шаблон «{render.esc(str(made['name']))}» сохранён с #{parts[1]}")
            return
        if head == "del" and len(parts) > 1:
            found = board._pick_template(st().conn, ctx.area_id, " ".join(parts[1:]))
            with tx(st().conn):
                name = board.delete_template(st().conn, int(found["id"]), who)
            await message.answer(f"шаблон «{render.esc(name)}» удалён")
            return
        if head in ("", "list"):
            items = board.list_templates(st().conn, ctx.area_id)
            if not items:
                await message.answer(
                    "шаблонов нет: /tpl save 12 Командировка — сохранить задачу как образец",
                    reply_markup=menu_main(),
                )
                return
            lines = [f"· <b>{render.esc(str(i['name']))}</b> #{i['id']}" for i in items]
            await message.answer("\n".join(lines), reply_markup=menu_main())
            return
        title = " ".join(parts[1:]) or None
        found = board._pick_template(st().conn, ctx.area_id, parts[0])
        with tx(st().conn):
            made = board.use_template(st().conn, int(found["id"]), who, ctx.board_id, title)
    except (board.BoardError, ValueError) as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, int(made["id"]))
    await message.answer(
        f"из шаблона «{render.esc(str(found['name']))}» родилась #{made['id']} «"
        f"{render.esc(str(made['title']))}»"
    )


@router.message(Command("flow"))
async def cmd_flow(message: Message, bot: Bot, command: CommandObject) -> None:
    """Правила переходов: /flow · /flow add Очередь В_работе исполнитель · /flow del 3."""
    ctx = await scope(message)
    if ctx is None:
        return
    who = int(ctx.who.id)
    parts = (command.args or "").split()
    head = parts[0].lower() if parts else ""
    try:
        if head == "add" and len(parts) >= 4:
            role = parts[-1]
            with tx(st().conn):
                rule = board.add_transition(
                    st().conn, ctx.board_id, who, parts[1], parts[2], role, "move"
                )
            await message.answer(
                f"переход «{render.esc(rule['from'])} → {render.esc(rule['to'])}» "
                f"теперь только для роли {render.esc(rule['role'])}"
            )
            return
        if head == "del" and len(parts) > 1 and parts[1].isdigit():
            with tx(st().conn):
                board.delete_transition(st().conn, int(parts[1]), who)
            await message.answer("правило снято")
            return
        if head in ("off", "clear"):
            with tx(st().conn):
                for item in board.list_transitions(st().conn, ctx.board_id):
                    board.delete_transition(st().conn, int(item["id"]), who)
            await message.answer("все правила сняты")
            return
        items = board.list_transitions(st().conn, ctx.board_id)
    except (board.BoardError, ValueError) as exc:
        await message.answer(str(exc))
        return
    if not items:
        await message.answer(
            "правил нет — переходы свободные. /flow add Очередь В_работе исполнитель",
            reply_markup=menu_main(),
        )
        return
    lines = [
        f"#{i['id']}: {render.esc(str(i['from_name']))} → {render.esc(str(i['to_name']))} "
        f"— только {i['role']}"
        for i in items
    ]
    await message.answer(
        "\n".join(lines) + "\n/flow del N — снять · /flow clear — все", reply_markup=menu_main()
    )


@router.message(Command("hook"))
async def cmd_hook(message: Message, bot: Bot, command: CommandObject) -> None:
    """Вебхуки: /hook add URL [create,move,close] · /hook · /hook del 3."""
    ctx = await scope(message)
    if ctx is None:
        return
    who = int(ctx.who.id)
    parts = (command.args or "").split()
    head = parts[0].lower() if parts else ""
    try:
        if head == "add" and len(parts) >= 2:
            events = parts[2] if len(parts) > 2 else "*"
            with tx(st().conn):
                made = lifecycle.create_webhook(st().conn, ctx.area_id, who, parts[1], events)
            await message.answer(
                f"вебхук #{made['id']} на «{render.esc(str(made['events']))}» добавлен"
            )
            return
        if head == "del" and len(parts) > 1 and parts[1].isdigit():
            with tx(st().conn):
                lifecycle.delete_webhook(st().conn, int(parts[1]), who)
            await message.answer("вебхук выключен")
            return
        items = lifecycle.list_webhooks(st().conn, ctx.area_id)
    except (board.BoardError, ValueError) as exc:
        await message.answer(str(exc))
        return
    if not items:
        await message.answer(
            "вебхуков нет: /hook add https://example.com/hook create,move,close",
            reply_markup=menu_main(),
        )
        return
    lines = [f"#{i['id']}: {render.esc(str(i['url']))} — {i['events']}" for i in items]
    await message.answer("\n".join(lines) + "\n/hook del N — выключить", reply_markup=menu_main())


@router.message(Command("apikey"))
async def cmd_apikey(message: Message, bot: Bot, command: CommandObject) -> None:
    """Ключи HTTP-API: /apikey create Название · /apikey · /apikey del 3."""
    ctx = await scope(message)
    if ctx is None:
        return
    who = int(ctx.who.id)
    parts = (command.args or "").split(None, 2)
    head = parts[0].lower() if parts else ""
    try:
        if head == "create" and len(parts) > 1:
            scopes = "read"
            name = parts[1]
            if len(parts) > 2 and parts[2].lower() in ("read", "write"):
                scopes = parts[2].lower()
            with tx(st().conn):
                made, plain = board.create_api_key(st().conn, ctx.area_id, who, name, scopes)
            await message.answer(
                f"ключ «{render.esc(str(made['name']))}»: <code>{plain}</code>\n"
                "показать ещё раз нельзя — сохрани сейчас"
            )
            return
        if head == "del" and len(parts) > 1 and parts[1].isdigit():
            with tx(st().conn):
                name = board.revoke_api_key(st().conn, int(parts[1]), who)
            await message.answer(f"ключ «{render.esc(name)}» отозван")
            return
        items = board.list_api_keys(st().conn, ctx.area_id)
    except (board.BoardError, ValueError) as exc:
        await message.answer(str(exc))
        return
    if not items:
        await message.answer(
            "ключей нет: /apikey create Superset — и спроси у администратора порт API",
            reply_markup=menu_main(),
        )
        return
    lines = [f"#{i['id']}: {render.esc(str(i['name']))} ({i['scopes']})" for i in items]
    await message.answer("\n".join(lines) + "\n/apikey del N — отозвать", reply_markup=menu_main())


@router.message(Command("export"))
async def cmd_export(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    rows = board.export_rows(st().conn, ctx.board_id)
    fields = ("id", "title", "column", "priority", "assignee", "labels", "due_at", "parent",
              "created_at", "closed_at")
    fmt = (command.args or "").strip().lower()
    if fmt == "json":
        data = json.dumps(rows, ensure_ascii=False, indent=1, default=str).encode("utf-8")
        name = "tasks.json"
    elif fmt in ("xlsx", "excel"):
        data, name = board.export_xlsx(st().conn, ctx.board_id, st().tz), "board.xlsx"
    else:
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(fields), delimiter=";", lineterminator="\r\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key) for key in fields})
        data, name = buf.getvalue().encode("utf-8-sig"), "tasks.csv"
    await message.answer_document(BufferedInputFile(data, filename=name), caption=f"задач: {len(rows)}")


@router.message(Command("web"))
async def cmd_web(message: Message) -> None:
    """Ссылка на веб-борд (Telegram Mini App): адрес даёт туннель на сервере."""
    url = await api.public_url()
    if not url:
        await message.answer(
            "веб-борд не настроен: на сервере нужен HTTPS-туннель до порта борда "
            "(DEPLOY.md, раздел «Веб-борд»)"
        )
        return
    await message.answer(
        "🖥 веб-борд — задачи, карточки и подзадачи в окне Telegram "
        "(ещё есть кнопка «🖥 борд» в меню бота):",
        reply_markup=_kb([[InlineKeyboardButton(text="открыть борд", web_app=WebAppInfo(url=url))]]),
    )


@router.message(Command("del"))
async def cmd_del(message: Message, bot: Bot, command: CommandObject) -> None:
    if await scope(message) is None:
        return
    ref = (command.args or "").strip()
    if not ref.isdigit():
        await message.answer("номер задачи: /del 12 · или кнопка «🗑 удалить» на карточке")
        return
    task_id = int(ref)
    try:
        task = board.get_task(st().conn, task_id)
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await message.answer(
        f"удалить #{task_id} «{render.esc(str(task['title']))}»?\nполный снимок останется в /undo",
        reply_markup=_kb([[
            _btn("✅ удалить", f"del:yes:{task_id}"),
            _btn("✖ отмена", "del:no"),
        ]]),
    )


@router.message(Command("import"))
async def cmd_import(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    text = (command.args or "").strip()
    if text:
        await _finish_import(message, bot, ctx, text)
        return
    flow_set(int(message.chat.id), "import")
    await message.answer(
        "скинь CSV или заполненную Excel-форму файлом, или вставь текстом: "
        "«задача;исполнитель;ярлыки;приоритет;срок;колонка» · "
        "шапка принимает и русские имена, и английские из /export csv · "
        "пустую форму с плановыми колонками даст /template (или кнопка «⬇ форма» на борду)"
    )


@router.message(Command("template"))
async def cmd_template(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    mode = (command.args or "").strip().lower()
    with_tasks = mode in ("задачи", "tasks", "план", "plan")
    data = xlsxio.form_xlsx(st().conn, ctx.board_id, st().tz, with_tasks=with_tasks)
    name = "board-plan.xlsx" if with_tasks else "board-form.xlsx"
    caption = (
        "заполни и пришли обратно в /import · ID заполнен — обновит задачу, пустой — создаст"
        if with_tasks
        else "пустая форма: заполни и пришли сюда в /import · справочники — в выпадашках"
    )
    await message.answer_document(BufferedInputFile(data, filename=name), caption=caption)


async def _download_file(bot: Bot, file_id: str) -> bytes:
    tg_file = await bot.get_file(file_id)
    return await bot.download_file(str(tg_file.file_path))  # type: ignore[union-attr]


async def _import_document(message: Message, bot: Bot) -> None:
    ctx = await scope(message)
    if ctx is None or message.document is None:
        return
    try:
        data = await _download_file(bot, message.document.file_id)
    except Exception:  # сеть рвётся — просим повторить, а не роняем приём
        await message.answer("файл не дошёл — попробуй ещё раз")
        return
    flow_clear(int(message.chat.id))
    name = (message.document.file_name or "").lower()
    if name.endswith(".xlsx") or data[:2] == b"PK":  # Excel-форма борда
        try:
            rows = xlsxio.rows_from_xlsx(data)
        except Exception:  # битый файл не должен ронять приём
            await message.answer("лист не читается — возьми форму через /template или пришли CSV")
            return
        await _finish_import_rows(message, bot, ctx, rows)
        return
    await _finish_import(message, bot, ctx, data.decode("utf-8-sig", errors="replace"))


async def _finish_import(message: Message, bot: Bot, ctx: Ctx, text: str) -> None:
    await _finish_import_rows(message, bot, ctx, board.parse_import(text))


async def _finish_import_rows(message: Message, bot: Bot, ctx: Ctx, rows: list[dict]) -> None:
    if not rows:
        await message.answer("в файле нет понятных строк", reply_markup=menu_main())
        return
    try:
        with tx(st().conn):
            created, updated, skipped = board.import_tasks(
                st().conn, ctx.board_id, int(ctx.who.id), rows, st().tz
            )
    except board.BoardError as exc:
        await message.answer(f"импорт не вышел: {exc}")
        return
    parts = []
    if created:
        parts.append(f"создано {created}")
    if updated:
        parts.append(f"обновлено {updated}")
    lines = ["импортировано: " + (", ".join(parts) if parts else "ничего")]
    if skipped:
        lines.append("пропущено: " + "; ".join(skipped[:8]))
    await message.answer("\n".join(lines), reply_markup=menu_main())
    await push_feeds(bot, ctx.board_id)


@router.message(Command("digest"))
async def cmd_digest(message: Message, command: CommandObject | None = None) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    spec = ((command.args if command else "") or "").strip().lower()
    if spec in ("area", "область"):
        area = board.area(st().conn, ctx.area_id)
        data = board.area_digest(st().conn, ctx.area_id, now())
        await message.answer(render.area_digest_text(str(area["name"]), data, st().tz, now()))
        return
    if spec in ("off", "нет", "выкл"):
        with tx(st().conn):
            st().conn.execute(
                "INSERT OR REPLACE INTO board_settings (board_id, key, value) VALUES (?, ?, ?)",
                (ctx.board_id, DIGEST_AT, "off"),
            )
        await message.answer("сводку в этот чат выключил")
        return
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", spec)
    if m and 0 <= int(m.group(1)) < 24 and 0 <= int(m.group(2)) < 60:
        at = f"{int(m.group(1)):02}:{m.group(2)}"
        with tx(st().conn):
            st().conn.execute(
                "INSERT OR REPLACE INTO board_settings (board_id, key, value) VALUES (?, ?, ?)",
                (ctx.board_id, DIGEST_AT, at),
            )
        await message.answer(f"сводка в этот чат теперь в {at}")
        return
    current = board.board_for_chat(st().conn, int(message.chat.id)) or {}
    summary = board.digest(st().conn, ctx.board_id, now())
    area = board.area(st().conn, ctx.area_id)
    text = render.digest_text(str(area["name"]), str(current.get("name", "")), summary, st().tz, now())
    await message.answer(text)


@router.message(Command("quiet"))
async def cmd_quiet(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    spec = (command.args or "").strip().lower()
    if not spec:
        await message.answer(
            f"ночные тихие часы: {lifecycle.quiet_hours_of(st().conn)} · "
            "/quiet 22-09 · /quiet off (выходные тихие всегда)"
        )
        return
    if spec in ("off", "нет", "выкл"):
        value = "off"
    else:
        m = re.fullmatch(r"(\d{1,2})\s*[\-–]\s*(\d{1,2})", spec)
        if not m or not all(0 <= int(g) < 24 for g in m.groups()):
            await message.answer("формат: «22-09» (часы, от и до) или «off»")
            return
        value = f"{int(m.group(1)):02}-{int(m.group(2)):02}"
    with tx(st().conn):
        board.set_setting(
            st().conn, "quiet_hours", value, actor_id=int(ctx.who.id), area_id=ctx.area_id
        )
    await message.answer(f"тихие часы: {value}")


@router.message(Command("focus"))
async def cmd_focus(message: Message) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    current = board.board_for_chat(st().conn, int(message.chat.id)) or {}
    data = lifecycle.focus(st().conn, ctx.board_id, now())
    stuck = lifecycle.aging(st().conn, ctx.board_id, now())[:6]
    await message.answer(
        render.focus_text(
            str(current.get("name", "")),
            data,
            stuck,
            st().tz,
            now(),
            lifecycle.block_reasons(st().conn, ctx.board_id, now()),
        )
    )


@router.message(Command("plan"))
async def cmd_plan(message: Message) -> None:
    """План борда: расстановка дат по зависимостям; кнопка «⟳ пересчёт» делает то же."""
    ctx = await scope(message)
    if ctx is None:
        return
    try:
        board.require(st().conn, int(ctx.who.id), ctx.area_id, "plan.run")
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    current = board.board_for_chat(st().conn, int(message.chat.id)) or {}
    data = plan.reschedule_board(st().conn, int(ctx.board_id), int(ctx.who.id), ts=now())
    await message.answer(render.plan_text(str(current.get("name", "")), data, st().tz, now()))


@router.message(Command("baseline"))
async def cmd_baseline(message: Message) -> None:
    """Бейзлайн: снимок текущего расчёта; отклонение считается от него."""
    ctx = await scope(message)
    if ctx is None:
        return
    try:
        board.require(st().conn, int(ctx.who.id), ctx.area_id, "plan.run")
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    current = board.board_for_chat(st().conn, int(message.chat.id)) or {}
    data = plan.set_baseline(st().conn, int(ctx.board_id), int(ctx.who.id), ts=now())
    await message.answer(render.baseline_text(str(current.get("name", "")), data, st().tz, now()))


@router.message(Command("load"))
async def cmd_load(message: Message) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    ts = now()
    holders = st().conn.execute(
        "SELECT DISTINCT assignee_id AS uid FROM tasks "
        "WHERE board_id = ? AND closed_at IS NULL AND archived_at IS NULL AND assignee_id IS NOT NULL "
        "UNION SELECT h.user_id FROM task_helpers h JOIN tasks t ON t.id = h.task_id "
        "WHERE t.board_id = ? AND t.closed_at IS NULL AND t.archived_at IS NULL",
        (ctx.board_id, ctx.board_id),
    ).fetchall()
    people = []
    for row in holders:
        person = lifecycle.workload(st().conn, int(row["uid"]), 5, ts)
        person["name"] = board.display_name(st().conn, int(row["uid"]))
        people.append(person)
    people.sort(key=lambda p: (-int(p["open"]), -int(p["late"])))
    current = board.board_for_chat(st().conn, int(message.chat.id)) or {}
    keys: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for person in people[:20]:
        row.append(_btn(str(person["name"]), f"pn:{int(person['user_id'])}"))
        if len(row) == 2:
            keys.append(row)
            row = []
    if row:
        keys.append(row)
    await message.answer(
        render.load_text(str(current.get("name", "")), people, st().tz, ts),
        reply_markup=_kb(keys),
    )


@router.message(Command("calendar"))
async def cmd_calendar(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    ts = now()
    horizon = 14
    ref = (command.args or "").strip()
    if ref.lower() in ("ics", "календарь", "file"):
        data = board.ics_export(st().conn, ctx.board_id, st().tz)
        await message.answer_document(BufferedInputFile(data, filename="board.ics"),
                                      caption="сроки открытых задач и вехи тем — откроется в календаре")
        return
    if ref.isdigit():
        horizon = max(int(ref), 1)
    cal = lifecycle.calendar_of(st().conn, ctx.board_id, ts)
    for bucket in ("late", "soon", "done"):
        cal[bucket] = [x for x in cal[bucket] if bucket == "late" or int(x["due_at"]) <= ts + horizon * 86400]
    themes = [
        dict(r)
        for r in st().conn.execute(
            "SELECT title, due_at FROM themes "
            "WHERE area_id = ? AND due_at IS NOT NULL AND closed_at IS NULL "
            "AND due_at <= ? ORDER BY due_at",
            (ctx.area_id, ts + horizon * 86400),
        )
    ]
    current = board.board_for_chat(st().conn, int(message.chat.id)) or {}
    await message.answer(render.calendar_text(str(current.get("name", "")), cal, themes, st().tz, ts))


@router.message(Command("notify"))
async def cmd_notify(message: Message, command: CommandObject) -> None:
    """Личные уведомления: /notify off · /notify standup 09:30."""
    ctx = await scope(message)
    if ctx is None:
        return
    who = int(ctx.who.id)
    args = (command.args or "").strip().lower()
    if args in ("on", "всё"):
        board.set_setting(st().conn, "notify", {"kinds": "*"}, scope="user", scope_id=who)
        await message.answer("личные уведомления включены")
        return
    if args in ("off", "никто"):
        board.set_setting(st().conn, "notify", {"kinds": "off"}, scope="user", scope_id=who)
        await message.answer("личные уведомления выключены")
        return
    if args.startswith("standup"):
        tail = args[len("standup"):].strip()
        if tail in ("", "off", "нет"):
            at = ""
        elif re.fullmatch(r"\d{1,2}:\d{2}", tail):
            at = f"{int(tail.split(':')[0]):02d}:{tail.split(':')[1]}"
        else:
            await message.answer("время ЧЧ:ММ: /notify standup 09:30 · /notify standup off")
            return
        board.set_setting(st().conn, "standup", {"at": at}, scope="user", scope_id=who)
        await message.answer(
            f"стендап в личку каждый день в {at}" if at else "стендап выключен"
        )
        return
    notify = board.settings_for(st().conn, "notify", who)
    standup = board.settings_for(st().conn, "standup", who)
    kinds = str(notify.get("kinds", "*"))
    state_on = "выключены" if kinds in ("", "off", "none") else "включены"
    at = str(standup.get("at", ""))
    await message.answer(
        f"личные уведомления: {state_on} · стендап: {at or 'не задан'}\n"
        "/notify on · /notify off · /notify standup 09:30 · /notify standup off",
        reply_markup=menu_main(),
    )


@router.message(Command("area"))
async def cmd_area(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split(None, 1)
    who = int(ctx.who.id)
    action = parts[0].lower() if parts else "list"
    try:
        if action == "create" and len(parts) > 1:
            with tx(st().conn):
                made = board.create_area(st().conn, parts[1], who)
            await message.answer(f"область «{made['name']}» создана, слаг {made['slug']}")
        elif action == "rename" and len(parts) > 1:
            with tx(st().conn):
                made = board.rename_area(st().conn, ctx.area_id, parts[1], who)
            await message.answer(f"область переименована в «{made['name']}»")
        elif action == "archive":
            with tx(st().conn):
                board.archive_area(st().conn, ctx.area_id, who)
            await message.answer("область в архиве: читается, не меняется; вернуть — /area unarchive")
        elif action == "unarchive":
            with tx(st().conn):
                board.unarchive_area(st().conn, ctx.area_id, who)
            await message.answer("область снова работает")
        elif action == "transfer" and len(parts) > 1:
            person = board.user_by_username(st().conn, parts[1].lstrip("@"))
            if person is None:
                await message.answer(f"не знаю {parts[1]}")
                return
            with tx(st().conn):
                board.transfer_owner(st().conn, ctx.area_id, int(person["tg_user_id"]), who)
            shown = board.display_name(st().conn, int(person["tg_user_id"]))
            await message.answer(f"область передана: {shown}; ты теперь админ")
        elif action == "delete":
            counts = board.area_counts(st().conn, ctx.area_id)
            info = board.area(st().conn, ctx.area_id)
            await ask_confirm(
                message,
                "area",
                ctx.area_id,
                f"⚠️ удалю область «{render.esc(str(info['name']))}» со всем внутри: "
                f"{counts['tasks']} задач, {counts['boards']} досок, {counts['themes']} тем, "
                f"{counts['labels']} ярлыков. Копию сделаю заранее.",
            )
        elif action in ("list", "all") or not parts:
            rows = board.list_areas(st().conn, who, include_archived=True)
            if not rows:
                await message.answer("ты пока ни в одной области")
                return
            lines = [
                f"#{a['id']} {'🔒' if a['archived'] else '🗂'} "
                f"{render.esc(a['name'])} ({render.esc(a['slug'])})"
                for a in rows
            ]
            await message.answer("\n".join(lines))
        else:
            await message.answer(
                "/area create Название · /area rename Новое имя · /area archive · /area unarchive · "
                "/area delete · /area transfer @anna"
            )
    except board.BoardError as exc:
        await message.answer(str(exc))


# хвостовое слово «/team create <имя> все» — команда из всех участников чата
TEAM_ALL_WORDS = frozenset({"все", "всех", "all", "@all"})


def _pick_team(conn: sqlite3.Connection, area_id: int, ref: str) -> dict[str, Any]:
    """Команда области по имени, слогу или номеру — для rename/delete/leave."""
    ref = (ref or "").strip().lower()
    if ref.isdigit():
        row = conn.execute("SELECT * FROM teams WHERE id = ? AND area_id = ?", (int(ref), area_id)).fetchone()
        if row is not None:
            return dict(row)
    for item in board.list_teams(conn, area_id):
        if str(item["name"]).lower() == ref or str(item.get("slug", "")).lower() == ref:
            return item
    raise board.NotFound(f"в области нет такой команды: {ref}")


@router.message(Command("team"))
async def cmd_team(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split(None, 1)
    who = int(ctx.who.id)
    try:
        if parts and parts[0].lower() == "create" and len(parts) > 1:
            rest = parts[1].strip()
            words = rest.split()
            all_flag = bool(words) and words[-1].lower() in TEAM_ALL_WORDS
            if all_flag:
                rest = " ".join(words[:-1]).strip()
            if not rest:
                await message.answer("нужно название: /team create бэкенд [все]")
                return
            with tx(st().conn):
                team = board.create_team(st().conn, ctx.area_id, rest, who)
                added = board.add_all_members(st().conn, int(team["id"]), ctx.area_id) if all_flag else 0
            name = render.esc(str(team["name"]))
            if all_flag:
                hint = f"команда «{name}» создана; в ней все участники чата: {added}"
            else:
                hint = f"команда «{name}» создана; зови: /invite @user участник {name}"
            await message.answer(hint)
            return
        if parts and parts[0].lower() == "leave" and len(parts) > 1:
            found = _pick_team(st().conn, ctx.area_id, parts[1])
            with tx(st().conn):
                board.leave_team(st().conn, int(found["id"]), who, who)
            await message.answer(f"из команды «{render.esc(str(found['name']))}» вышел; роль области та же")
            return
        if parts and parts[0].lower() == "delete" and len(parts) > 1:
            found = _pick_team(st().conn, ctx.area_id, parts[1])
            await ask_confirm(
                message,
                "team",
                int(found["id"]),
                f"⚠️ удалю команду «{render.esc(str(found['name']))}»; "
                "люди останутся участниками области",
            )
            return
        if parts and parts[0].lower() == "rename" and len(parts) > 2:
            words = parts[1].split()
            old = _pick_team(st().conn, ctx.area_id, " ".join(words[:-1]))
            with tx(st().conn):
                made = board.rename_team(st().conn, int(old["id"]), words[-1], who)
            await message.answer(
                f"команда «{render.esc(str(old['name']))}» → «{render.esc(str(made['name']))}»"
            )
            return
        rows = board.list_teams(st().conn, ctx.area_id)
        if not rows:
            await message.answer("команд нет; /team create бэкенд")
            return
        lines = []
        for team in rows:
            people = ", ".join(
                f"{board.display_name(st().conn, int(m['user_id']))} ({board.ROLE_LABEL[m['role']]})"
                for m in team["members"]
            )
            lines.append(f"<b>{render.esc(team['name'])}</b>: {render.esc(people)}")
        hint = "/team rename старое новое · /team delete имя · /team leave имя"
        await message.answer("\n".join(lines) + f"\n\n<code>{render.esc(hint)}</code>")
    except board.BoardError as exc:
        await message.answer(str(exc))


@router.message(Command("invite"))
async def cmd_invite(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split()
    if not parts:
        await message.answer("/invite @anna участник [название команды]")
        return
    handle = parts[0].lstrip("@")
    role = ROLE_TO_KEY.get(parts[1].lower() if len(parts) > 1 else "участник", "member")
    person = board.user_by_username(st().conn, handle)
    if person is None:
        await message.answer(f"я ещё не видел @{handle}: пусть человек напишет мне /start")
        return
    team_id = None
    if len(parts) > 2:
        named = parts[2].lower()
        for team in board.list_teams(st().conn, ctx.area_id):
            if str(team["name"]).lower() == named:
                team_id = int(team["id"])
    target = int(person["tg_user_id"])
    try:
        with tx(st().conn):
            invitation = board.invite(st().conn, ctx.area_id, target, role, int(ctx.who.id), team_id)
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await message.answer(f"звал {handle} как {board.ROLE_LABEL[role]}")
    await _ping_invites(bot, target, int(invitation["id"]))


@router.message(Command("people"))
async def cmd_people(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split()
    who = int(ctx.who.id)
    step = parts[0].lower() if parts else ""
    try:
        if step == "leave":
            with tx(st().conn):
                board.leave_area(st().conn, ctx.area_id, who, who)
            await message.answer("ты вышел из области; вернуться — через /invite или новую доску")
            return
        if step in ("remove", "kick") and len(parts) > 1:
            person = board.user_by_username(st().conn, parts[1].lstrip("@"))
            if person is None:
                await message.answer(f"не знаю {parts[1]}")
                return
            target = int(person["tg_user_id"])
            with tx(st().conn):
                was = board.kick(st().conn, ctx.area_id, who, target)
            shown = board.display_name(st().conn, target)
            await message.answer(f"{shown} больше не в области (был: {board.ROLE_LABEL[was]})")
            return
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    rows = board.members(st().conn, ctx.area_id)
    if not rows:
        await message.answer("в области никого")
        return
    lines = []
    keys: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for person in rows:
        role = board.ROLE_LABEL.get(str(person["role"]), "гость")
        user_id = int(person["user_id"])
        name = board.display_name(st().conn, user_id)
        teams = ", ".join(person["teams"]) if person["teams"] else ""
        lines.append(f"{render.esc(name)} — {role}" + (f" · {render.esc(teams)}" if teams else ""))
        row.append(_btn(name, f"pn:{user_id}"))
        if len(row) == 2:
            keys.append(row)
            row = []
    if row:
        keys.append(row)
    hint = "/people leave — выйти · /people remove @bob — выселить"
    await message.answer(
        "<b>состав области</b>\n" + "\n".join(lines) + f"\n\n<code>{render.esc(hint)}</code>\n"
        "имя — кнопка: покажет человека и его задачи",
        reply_markup=_kb(keys[:10]),
    )


@router.message(Command("role"))
async def cmd_role(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split()
    if parts and parts[0].lower() == "transfer":
        handle = [p for p in parts[1:] if p.lower() != "owner"]
        if not handle:
            await message.answer("/role transfer @anna — передать область владельцем")
            return
        person = board.user_by_username(st().conn, handle[-1].lstrip("@"))
        if person is None:
            await message.answer(f"не знаю {handle[-1]}")
            return
        try:
            with tx(st().conn):
                board.transfer_owner(st().conn, ctx.area_id, int(person["tg_user_id"]), int(ctx.who.id))
        except board.BoardError as exc:
            await message.answer(str(exc))
            return
        shown = board.display_name(st().conn, int(person["tg_user_id"]))
        await message.answer(f"область передана: {shown}; ты теперь админ")
        return
    if len(parts) < 3 or parts[0].lower() != "set":
        await message.answer("/role set @bob руководитель · /role transfer @anna")
        return
    person = board.user_by_username(st().conn, parts[1].lstrip("@"))
    if person is None:
        await message.answer(f"не знаю {parts[1]}")
        return
    role = ROLE_TO_KEY.get(parts[2].lower())
    if role is None:
        await message.answer("роли: наблюдатель, проситель, участник, руководитель, админ")
        return
    try:
        with tx(st().conn):
            board.set_role(st().conn, ctx.area_id, int(person["tg_user_id"]), role, int(ctx.who.id))
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    shown = board.display_name(st().conn, int(person["tg_user_id"]))
    await message.answer(f"{shown} — {board.ROLE_LABEL[role]}")


@router.message(Command("history"))
async def cmd_history(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None or not (command.args or "").strip():
        await message.answer("/history 12")
        return
    rows = board.history(st().conn, _id_of(command.args or ""))
    lines = []
    for row in rows:
        at = render.stamp(int(row["created_at"]), st().tz, "%d.%m %H:%M")
        actor = board.display_name(st().conn, int(row["actor_id"]))
        detail = render.esc(row["detail"] or "")
        lines.append(f"{at} {actor}: {render.esc(row['action'])} {detail}".rstrip())
    await message.answer("\n".join(lines) or "пусто")


@router.message(Command("usage"))
async def cmd_usage(message: Message, command: CommandObject) -> None:
    """Журнал области: что и с кем происходило; до 50 последних записей."""
    ctx = await scope(message)
    if ctx is None:
        return
    limit = 20
    ref = (command.args or "").strip()
    if ref.isdigit():
        limit = max(1, min(int(ref), 50))
    rows = board.read_audit(st().conn, ctx.area_id, limit=limit)
    if not rows:
        await message.answer("в журнале пока пусто")
        return
    lines = []
    for row in rows:
        at = render.stamp(int(row["created_at"]), st().tz, "%d.%m %H:%M")
        target = f" {row['target_type']}#{row['target_id']}" if row["target_id"] is not None else ""
        lines.append(f"{at} {render.esc(str(row['actor']))}: {render.esc(str(row['action']))}{target}")
    await message.answer("<b>журнал области</b>\n" + "\n".join(lines))


@router.message(Command("id"))
async def cmd_id(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    task_id = _id_of(command.args or "")
    try:
        board.get_task(st().conn, task_id)
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await send_card(bot, int(message.chat.id), task_id)


# --- задача из ответа или пересланного сообщения -------------------------

# предложения создать задачу живут в памяти: в кнопке — токен, а не текст
# (callback_data ограничен ~64 байтами); после рестарта бота кнопка протухает.
_PROPOSALS: dict[str, tuple[str, int]] = {}
_PROPOSAL_LIMIT = 500


def _propose_store(source: str, chat_id: int) -> str:
    if len(_PROPOSALS) >= _PROPOSAL_LIMIT:
        for old in list(_PROPOSALS)[: _PROPOSAL_LIMIT // 2]:
            del _PROPOSALS[old]
    token = secrets.token_hex(4)
    _PROPOSALS[token] = (source, chat_id)
    return token


def _proposal_keyboard(token: str) -> InlineKeyboardMarkup:
    return _kb([[_btn("✅ создать", f"tp:ok:{token}"), _btn("✖️ не сейчас", f"tp:no:{token}")]])


async def _propose_task(message: Message, source: str) -> None:
    """Предложить создать задачу из текста: подтверждение кнопками, не автосоздание."""
    source = re.sub(r"\s+", " ", source).strip()
    if not source:
        return
    token = _propose_store(source, int(message.chat.id))
    preview = source if len(source) <= 160 else f"{source[:157]}…"
    await message.answer(
        f"📝 создать задачу из сообщения?\n<b>{render.esc(preview)}</b>",
        reply_markup=_proposal_keyboard(token),
    )


def _is_from_bot(reply: Message, bot: Bot) -> bool:
    """Цитата — сообщение самого бота: предлагать задачу из него не нужно."""
    return reply.from_user is not None and int(reply.from_user.id) == int(bot.id)


def _is_forward(message: Message) -> bool:
    """Пересланное сообщение; /attach-подписи уходят в on_media (вложения к задаче)."""
    if message.forward_origin is None and message.forward_date is None:
        return False
    return not (message.caption or "").startswith("/attach")


@router.message(_is_forward)
async def on_forward(message: Message) -> None:
    """Пересылка текста или подписи — предложение создать задачу из неё."""
    source = str(message.text or message.caption or "")
    if not source.strip():
        return
    await _propose_task(message, source)


async def _drop_markup(message: Message, text: str) -> None:
    """Заменить текст предложения и снять кнопки."""
    with contextlib.suppress(TelegramBadRequest):
        await message.edit_text(text, reply_markup=_kb([]))


async def _task_proposal(cb: CallbackQuery, bot: Bot, rest: str, ctx: Ctx) -> None:
    """Кнопка под предложением: создать задачу из сохранённого текста или отменить."""
    action, _, token = rest.partition(":")
    message = cb.message
    if not isinstance(message, Message):
        await cb.answer()
        return
    entry = _PROPOSALS.get(token)
    if entry is None or int(entry[1]) != int(message.chat.id):
        await cb.answer("это предложение устарело")
        await _drop_markup(message, "предложение устарело — /add заново")
        return
    source = str(entry[0])
    if action != "ok":
        _PROPOSALS.pop(token, None)
        await cb.answer("отменил")
        await _drop_markup(message, "не создавал — /add когда понадобится")
        return
    parsed = parse_add(source)
    if not parsed["title"]:
        await cb.answer("в сообщении не осталось названия", show_alert=True)
        return
    assignee_id = None
    if parsed["mention"]:
        person = board.user_by_username(st().conn, str(parsed["mention"]))
        if person is None:
            await cb.answer(f"не знаю @{parsed['mention']}: позови его через /invite", show_alert=True)
            return
        assignee_id = int(person["tg_user_id"])
    try:
        due_at = parse_due(parsed["due_raw"] or None, st().tz)
    except ValueError as exc:
        await cb.answer(str(exc), show_alert=True)
        return
    try:
        with tx(st().conn):
            task = board.create_task(
                st().conn,
                board_id=ctx.board_id,
                actor_id=int(ctx.who.id),
                title=str(parsed["title"]),
                priority=int(parsed["priority"]),
                assignee_id=assignee_id,
                due_at=due_at,
                labels=tuple(parsed["labels"]),
            )
    except board.BoardError as exc:
        await cb.answer(str(exc), show_alert=True)
        return
    _PROPOSALS.pop(token, None)
    await send_card(bot, int(message.chat.id), int(task["id"]))
    await push_feeds(bot, ctx.board_id)
    title = render.esc(str(task["title"])[:100])
    await _drop_markup(message, f"✅ создано #{task['id']}: <b>{title}</b>")
    await cb.answer(f"создано #{task['id']}")


@router.message(F.content_type.in_({"photo", "document", "video", "voice", "audio", "video_note"}))
async def on_media(message: Message, bot: Bot) -> None:
    caption = message.caption or ""
    if message.document:
        flow = flow_get(int(message.chat.id))
        if caption.strip().lower() == "/import" or (
            flow is not None and str(flow["action"]) == "import"
        ):
            await _import_document(message, bot)
            return
    if not caption.startswith("/attach"):
        # ответ на сообщение без своей подписи — предложение задачи из процитированного
        quoted = message.reply_to_message
        if quoted is not None and not caption:
            await _propose_task(message, str(quoted.text or quoted.caption or ""))
        return
    ctx = await scope(message)
    if ctx is None:
        return
    task_id = _id_of(caption.split(None, 1)[1] if " " in caption else "")
    file_id = ""
    name = ""
    if message.photo:
        file_id = str(message.photo[-1].file_id)
        name = f"{file_id}.png"
    elif message.document:
        file_id = str(message.document.file_id)
        name = str(message.document.file_name or file_id)
    parts = caption.split(None, 2)
    note = parts[2] if len(parts) > 2 else None
    # файл сохраняем рядом с базой: «распознать» читает то, что осталось, а не то,
    # что Telegram отдаёт по file_id несколько дней
    local: str | None = None
    with suppress(Exception):  # сеть рвётся — вложение без файла всё равно принимается
        local = str(save_file(await _download_file(bot, file_id), name))
    try:
        with tx(st().conn):
            kind = str(message.content_type)
            board.add_attachment(st().conn, task_id, int(ctx.who.id), file_id, kind, note, local)
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, task_id)


@router.message(F.reply_to_message)
async def on_reply(message: Message, bot: Bot) -> None:
    """Ответ на карточку = комментарий к задаче; чистый ответ = предложить задачу."""
    reply = message.reply_to_message
    if reply is None:
        return
    row = (
        st()
        .conn.execute(
            "SELECT task_id FROM cards WHERE chat_id = ? AND message_id = ?",
            (int(message.chat.id), int(reply.message_id)),
        )
        .fetchone()
    )
    if row is not None:
        if not message.text:
            return
        ctx = await scope(message)
        if ctx is None:
            return
        task_id = int(row["task_id"])
        try:
            with tx(st().conn):
                board.add_note(st().conn, task_id, int(ctx.who.id), message.text)
        except board.BoardError as exc:
            await message.answer(str(exc))
            return
        await after_change(bot, task_id)
        return
    # процитированное — не карточка
    own = str(message.text or message.caption or "").strip()
    if own:
        # свой текст: если идёт меню — отдать текст меню, иначе молчим
        if flow_get(int(message.chat.id)) is not None:
            await on_text(message, bot)
        return
    if _is_from_bot(reply, bot):
        return
    await _propose_task(message, str(reply.text or reply.caption or ""))


# --- кнопки -----------------------------------------------------------


@router.callback_query()
async def on_callback(cb: CallbackQuery, bot: Bot) -> None:
    ctx = await scope_cb(cb)
    if ctx is None or cb.message is None:
        return
    data = cb.data or ""
    chat_id = int(cb.message.chat.id)
    who = int(ctx.who.id)
    head, _, rest = data.partition(":")
    try:
        if head in ("mn", "do", "ask"):
            await _menu_action(cb, bot, head, rest)
            return
        if head == "fl":
            await _flood_button(cb, rest)
            return
        if head == "tp":
            await _task_proposal(cb, bot, rest, ctx)
            return
        if head in ("fv", "fb", "fbd"):
            await _feed_button(cb, bot, head, rest)
            return
        if head == "pic":
            await send_board_pic(bot, chat_id, int(rest))
            await cb.answer("картинка борда в чате")
            return
        if head == "tpl":
            await _tpl_button(cb, bot, rest)
            return
        if head in ("th", "thq"):
            await _theme_button(cb, bot, head, rest, ctx)
            return
        if head in ("thb", "ths", "thn", "thx"):
            await _theme_task_button(cb, bot, head, rest, ctx, chat_id)
            return
        if head == "oc":
            await run_command(cb.message, bot, "ocr", rest)
            await cb.answer("читаю картинку")
            return
        if head == "lk":
            await send_link(bot, chat_id, int(rest))
            await cb.answer("ссылка в чате — перешли её коллеге")
            return
        if head in ("ok", "no"):
            await _resolve_invite(cb, bot, int(rest), head == "ok")
            return
        if head == "ud":
            with tx(st().conn):
                note = board.undo_entry(st().conn, who, int(rest))
            await cb.answer(note[:60])
            await push_feeds(bot, ctx.board_id)
            return
        if head in ("ar", "au"):
            task_id, _ = _split_tail(rest)
            card_rows = card_rows_of(task_id)
            with tx(st().conn):
                if head == "ar":
                    task = board.archive_task(st().conn, task_id, who)
                else:
                    task = board.unarchive_task(st().conn, task_id, who)
            await _archived_cards(bot, card_rows, task, head == "ar")
            await push_feeds(bot, ctx.board_id)
            await cb.answer("задача в архиве" if head == "ar" else "вернул из архива")
            return
        if head == "rp":
            flow_set(chat_id, f"rpn:{int(rest)}")
            await bot.send_message(
                chat_id, f"как повторять #{int(rest)}? «каждый пн», «каждые 3 дня», «нет»"
            )
            await cb.answer("ждём правило повтора")
            return
        if head == "ac":
            flow_set(chat_id, f"apn:{int(rest)}")
            await bot.send_message(
                chat_id, f"кто принимает #{int(rest)}? «@anna» или «нет» — снять приёмку"
            )
            await cb.answer("ждём заказчика приёмки")
            return
        if head == "bk":
            flow_set(chat_id, f"bkn:{int(rest)}")
            await bot.send_message(
                chat_id,
                f"вернуть #{int(rest)} выдавшему? напиши причину — она станет заметкой "
                "(или «отмена») — можно и без причины: просто напиши «вернуть»",
            )
            await cb.answer("ждём причину возврата")
            return
        if head == "aq":
            task_id, _, asker = rest.partition(":")
            flow_set(chat_id, f"aqa:{asker or who}:{int(task_id)}")
            task = board.get_task(st().conn, int(task_id))
            await bot.send_message(
                chat_id,
                f"что с задачей #{task_id} «{render.esc(str(task['title']))}»?\n"
                "напиши короткий ответ — он попадёт на задачу и заказчику (или «отмена»)",
            )
            await cb.answer("ждём ответ по задаче")
            return
        if head in ("es", "sp", "sh"):
            task_id = int(rest)
            flow_set(chat_id, f"{head}n:{task_id}")
            ask = {
                "es": f"сколько по оценке займёт #{task_id}? «2ч», «90м» или «нет» — снять",
                "sp": f"сколько времени уже ушло на #{task_id}? например «1ч30м»",
                "sh": f"кому отправить карточку #{task_id}? напиши @username",
            }[head]
            await bot.send_message(chat_id, ask)
            await cb.answer("ждём ответ")
            return
        if head in ("nt", "as", "bl", "dp", "ed", "de"):
            task_id = int(rest)
            flow_set(chat_id, f"{head}n:{task_id}")
            ask = {
                "nt": f"комментарий к #{task_id}? напиши текст — ляжет заметкой на задачу",
                "as": f"назначить на #{task_id}? напиши @username",
                "bl": f"заблокировать #{task_id}? напиши причину",
                "dp": f"#{task_id} ждёт какую задачу? номер (минус снимет связь)",
                "ed": f"новое название #{task_id}? напиши текст",
                "de": (
                    f"описание к #{task_id}? что сделать и как понять, что готово · «нет» — очистить"
                ),
            }[head]
            await bot.send_message(chat_id, ask)
            await cb.answer("ждём ответ")
            return
        if head == "wt":
            task_id = int(rest)
            with tx(st().conn):
                on = board.toggle_watch(st().conn, task_id, who)
            await cb.answer(
                f"следишь за #{task_id}" if on else f"с подписки снял #{task_id}"
            )
            return
        if head == "ub":
            await _cb_action(cb, bot, lambda: board.unblock_task(st().conn, int(rest), who))
            return
        if head == "brt":
            cur = st().conn.execute(
                "SELECT value FROM board_settings WHERE board_id = ? AND key = ?",
                (ctx.board_id, BOSS_REPORT),
            ).fetchone()
            off = cur is not None and str(cur["value"]) == "off"
            with tx(st().conn):
                st().conn.execute(
                    "INSERT OR REPLACE INTO board_settings (board_id, key, value) VALUES (?, ?, ?)",
                    (ctx.board_id, BOSS_REPORT, "on" if off else "off"),
                )
            await cb.answer("включены: будни 10:00 и 18:00" if off else "выключены")
            return
        if head == "wrt":
            off = _area_flag(st(), ctx.area_id, WEEKLY_REPORT) == "off"
            with tx(st().conn):
                _area_flag_set(st(), ctx.area_id, WEEKLY_REPORT, "on" if off else "off")
            await cb.answer("включён: понедельник 10:00" if off else "выключен")
            return
        if head == "dup":
            row = flow_get(chat_id)
            flow_clear(chat_id)
            origin = cb.message
            if rest == "yes" and row is not None and str(row["action"]) == "dup" and origin:
                await cmd_add(
                    origin, bot, CommandObject(command="add", args=str(row["arg"])), True
                )
            await cb.answer("добавил" if rest == "yes" else "как скажешь")
            return
        if head == "del":
            verdict, _, tid = rest.partition(":")
            if verdict == "yes" and tid.isdigit():
                doomed = board.get_task(st().conn, int(tid))
                card_rows = card_rows_of(int(tid))
                with tx(st().conn):
                    title = board.delete_task(st().conn, int(tid), who)
                await retire_cards(bot, card_rows)
                await push_feeds(bot, int(doomed["board_id"]))
                if cb.message is not None:
                    with suppress(Exception):  # сообщение мог съесть retire — не роняем приём
                        await cb.message.edit_reply_markup(reply_markup=None)
                await cb.answer(f"удалил #{tid}: {title[:40]}")
            else:
                await cb.answer("отменил")
            return
        if head == "sqa":
            cur = str(board.settings_for(st().conn, STALE_ALERTS, board_id=ctx.board_id).get("on", "on"))
            with tx(st().conn):
                board.set_setting(
                    st().conn, STALE_ALERTS, {"on": "off" if cur != "off" else "on"},
                    scope="board", scope_id=ctx.board_id,
                )
            await cb.answer("застой-алерты выключены" if cur != "off" else "застой-алерты включены")
            return
        if head == "bqa":
            await _blocked_question(cb, bot, chat_id, rest)
            return
        if head == "hm":
            text, keys = _helper_keyboard(ctx, task_id)
            await bot.send_message(chat_id, text, reply_markup=keys)
            await cb.answer()
            return
        if head in ("hmt", "hmd"):
            if head == "hmd":
                if cb.message is not None:
                    with suppress(Exception):
                        await cb.message.edit_text("соисполнители обновлены", reply_markup=None)
                await cb.answer()
                return
            tid, _, uid = rest.partition(":")
            if not (tid.isdigit() and uid.isdigit()):
                await cb.answer("не понял нажатие")
                return
            target_uid, actor = int(uid), int(cb.from_user.id)
            already = target_uid in {
                int(h["tg_user_id"]) for h in board.helpers_of(st().conn, int(tid))
            }
            try:
                with tx(st().conn):
                    if already:
                        board.remove_helper(st().conn, int(tid), actor, target_uid)
                    else:
                        board.add_helper(st().conn, int(tid), actor, target_uid)
                        if target_uid != actor:
                            task = board.get_task(st().conn, int(tid))
                            lifecycle.enqueue(
                                st().conn, target_uid, "helper",
                                {"task": int(tid), "title": task["title"],
                                 "actor": board.display_name(st().conn, actor)},
                                int(tid),
                            )
            except board.BoardError as exc:
                await cb.answer(str(exc), show_alert=True)
                return
            await after_change(bot, int(tid), [])
            text, keys = _helper_keyboard(ctx, int(tid))
            if cb.message is not None:
                with suppress(Exception):
                    await cb.message.edit_text(text, reply_markup=keys)
            await cb.answer("снял" if already else "добавил")
            return
        if head == "pn":
            await _person_card(cb, bot, chat_id, ctx.area_id, int(rest))
            return
        if head in ("gvn", "avn"):
            flow_set(chat_id, f"{head}:{int(rest)}")
            tip = (
                f"дела {board.display_name(st().conn, int(rest))}: кому передать? напиши @username"
                if head == "gvn"
                else "отпуск до когда? например «09.02» · «нет» — снять"
            )
            await bot.send_message(chat_id, tip)
            await cb.answer("ждём ответ")
            return
        task_id, tail = _split_tail(rest)
        if head == "mv":
            await _cb_action(cb, bot, lambda: board.move_task(st().conn, task_id, who, step=int(tail or "1")))
        elif head == "me":
            await _cb_action(cb, bot, lambda: board.assign(st().conn, task_id, who, who))
        elif head == "pr":
            current = int(board.get_task(st().conn, task_id)["priority"])
            await _cb_action(cb, bot, lambda: board.set_priority(st().conn, task_id, who, (current + 1) % 4))
        elif head == "du":
            when = parse_due(tail or "завтра", st().tz)
            await _cb_action(cb, bot, lambda: board.set_due(st().conn, task_id, who, when))
        elif head == "ro":
            await _cb_action(cb, bot, lambda: board.reorder(st().conn, task_id, who, tail == "-1"))
        elif head == "lbs":
            await _cb_action(cb, bot, lambda: board.add_label(st().conn, task_id, tail, who))
        elif head == "lb":
            await _label_buttons(cb, bot, chat_id, ctx.board_id, task_id)
        elif head == "rm":
            card_rows = card_rows_of(task_id)
            title = board.delete_task(st().conn, task_id, who)
            await retire_cards(bot, card_rows)
            await push_feeds(bot, ctx.board_id)
            await cb.answer(f"удалено: {title[:40]}")
        elif head == "rd":
            t = board.get_task(st().conn, task_id)
            await bot.send_message(
                chat_id,
                f"удалить #{task_id} «{render.esc(str(t['title']))}»?\n"
                "полный снимок останется в /undo",
                reply_markup=_kb([[
                    _btn("✅ удалить", f"del:yes:{task_id}"),
                    _btn("✖ отмена", "del:no"),
                ]]),
            )
            await cb.answer("подтверди удаление")
        elif head == "dpl":
            with tx(st().conn):
                copy = board.duplicate_task(st().conn, task_id, who)
            await push_feeds(bot, ctx.board_id)
            await cb.answer(f"копия #{int(copy['id'])} уже в очереди")
        elif head == "sb":
            flow_set(chat_id, f"sbn:{task_id}")
            await bot.send_message(chat_id, f"как назвать подзадачу #{task_id}? (или «отмена»)")
            await cb.answer("ждём название")
        else:
            await cb.answer("не понимаю эту кнопку")
    except board.BoardError as exc:
        await cb.answer(str(exc), show_alert=True)
    except (ValueError, IndexError) as exc:
        log.info("кривая кнопка %s: %s", data, exc)
        await cb.answer("не понял нажатие")


def _split_tail(rest: str) -> tuple[int, str]:
    parts = rest.split(":", 1)
    return int(parts[0]), (parts[1] if len(parts) > 1 else "")


async def _blocked_question(cb: CallbackQuery, bot: Bot, chat_id: int, rest: str) -> None:
    """Ответ на вопрос «причина блока ещё актуальна?» — кнопками."""
    verdict, _, tid = rest.partition(":")
    if not tid.isdigit():
        await cb.answer("не понял нажатие")
        return
    task_id = int(tid)
    if verdict == "wait":
        with tx(st().conn):
            st().conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now(), task_id))
            st().conn.execute("DELETE FROM reminders WHERE task_id = ? AND kind = 'blockedask'", (task_id,))
        await cb.answer("приняли, ждём дальше")
    elif verdict == "un":
        try:
            with tx(st().conn):
                board.unblock_task(st().conn, task_id, int(cb.from_user.id))
        except board.BoardError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        await after_change(bot, task_id, [])
        await cb.answer("разблокировал")
    else:
        flow_set(chat_id, f"bqn:{task_id}")
        await bot.send_message(
            chat_id,
            f"почему #{task_id} на блоке сейчас? напиши причину — станет заметкой (или «отмена»)",
        )
        await cb.answer("ждём причину")


async def _resolve_invite(cb: CallbackQuery, bot: Bot, invite_id: int, accept: bool) -> None:
    ctx = await scope_cb(cb)
    if ctx is None:
        return
    with tx(st().conn):
        if accept:
            board.accept_invite(st().conn, invite_id, int(ctx.who.id))
        else:
            board.decline_invite(st().conn, invite_id, int(ctx.who.id))
    await cb.answer("принято" if accept else "отказался")
    if accept:
        await _ping_invites(bot, int(ctx.who.id))


async def _label_buttons(cb: CallbackQuery, bot: Bot, chat_id: int, board_id: int, task_id: int) -> None:
    found = st().conn.execute(
        "SELECT l.name FROM labels l WHERE l.area_id = "
        "(SELECT area_id FROM boards WHERE id = ?) ORDER BY l.name LIMIT 8",
        (board_id,),
    )
    names = [str(row["name"]) for row in found]
    if not names:
        await cb.answer("ярлыков пока нет: /label 12 hotfix", show_alert=True)
        return
    rows = [[InlineKeyboardButton(text=name, callback_data=f"lbs:{task_id}:{name}") for name in names[:4]]]
    hint = f"#{task_id}: нажми ярлык или /label {task_id} <имя>"
    await bot.send_message(chat_id, hint, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


async def _cb_action(cb: CallbackQuery, bot: Bot, action: Callable[[], Any]) -> None:
    try:
        with tx(st().conn):
            freed = _freed(action())
    except board.BoardError as exc:
        await cb.answer(str(exc), show_alert=True)
        return
    task_id = _split_tail((cb.data or "").partition(":")[2])[0]
    await after_change(bot, task_id, freed)
    await cb.answer("готово")


async def _ping_invites(bot: Bot, user_id: int, invite_id: int | None = None) -> None:
    pending = [i for i in board.pending_invites(st().conn) if int(i["invitee_id"]) == user_id]
    if not pending:
        return
    chosen = [i for i in pending if invite_id is None or int(i["id"]) == int(invite_id)] or pending
    rows = [
        [
            InlineKeyboardButton(text="Принять", callback_data=f"ok:{i['id']}"),
            InlineKeyboardButton(text="Пас", callback_data=f"no:{i['id']}"),
        ]
        for i in chosen
    ]
    lines = [f"тебя зовут в область «{i['area_name']}» как {board.ROLE_LABEL[i['role']]}" for i in chosen]
    try:
        await bot.send_message(
            user_id, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
        )
    except (TelegramForbiddenError, TelegramBadRequest):
        log.info("человек %s пока не открывал бота: приглашение висит", user_id)


# --- фон: напоминания и сводки ---------------------------------------


async def tick(bot: Bot, state: State) -> None:
    ts = now()
    born = board.recurrence_catchup(state.conn, ts, state.tz)
    if born:
        log.info("повторяющиеся серии пополнились: %d задач", born)
    if not lifecycle.quiet(ts, state.tz, state.conn):  # выходные и ночь: ни звонка
        for task, kind in board.due_reminders(state.conn, ts):
            due_at = render.stamp(int(task["due_at"]), state.tz)
            text = f"⏰ #{task['id']} {render.esc(task['title'])} · срок {due_at}"
            target = int(task["assignee_id"] or 0) or chat_of_board(state.conn, int(task["board_id"]))
            if task["assignee_id"] is not None and board.on_vacation(state.conn, int(target), ts):
                continue  # в отпуске не трогаем; напоминание догонит после отпуска
            try:
                if target:
                    await bot.send_message(target, text)
            except (TelegramForbiddenError, TelegramBadRequest) as exc:
                log.info("напоминание %s не дошло: %s", task["id"], exc)
            board.mark_reminder(state.conn, int(task["id"]), kind, ts)
        await send_stale_alerts(bot, state, ts)
        await ask_long_blocked(bot, state, ts)
    await flush_notifications(bot, state, ts)
    await flush_webhooks(state)
    await send_standups(bot, state, ts)
    await send_digests(bot, state, ts)
    await send_boss_reports(bot, state, ts)
    await send_weekly_reports(bot, state, ts)
    await auto_backup(bot, state, ts)
    await ensure_web_menu(bot, state)
    keep_house(state, ts)
    if not lifecycle.quiet(ts, state.tz, state.conn):
        await ask_finished_themes(bot)


RETENTION_LAST = "retention_last"


def keep_house(state: State, ts: int) -> None:
    """Раз в сутки: смотритель хранения по политикам + просроченные шаги меню."""
    today = datetime.fromtimestamp(ts, state.tz).strftime("%Y-%m-%d")
    if backup.get_setting(state.conn, RETENTION_LAST) == today:
        return
    backup.set_setting(state.conn, RETENTION_LAST, today)
    lifecycle.run_retention(state.conn, ts)
    state.conn.execute("DELETE FROM flows WHERE updated_at < ?", (ts - FLOW_TTL,))


async def send_stale_alerts(bot: Bot, state: State, ts: int) -> None:
    """🚨 Застой: задача без движения несколько дней в «В работе»/«Ревью» — записка руководителям."""
    for t in board.stale_alerts(state.conn, STALE_DAYS, ts):
        prefs = board.settings_for(state.conn, STALE_ALERTS, board_id=int(t["board_id"]))
        if str(prefs.get("on", "on")) != "off":
            age = int(t["age_days"])
            holder = int(t["assignee_id"] or 0)
            text = (
                f"🚨 #{int(t['id'])} {render.esc(str(t['title']))}: {age} "
                f"дн{'ей' if age != 1 else 'ень'} без движения в «{t['column_name']}»"
                + (f", на ней {board.display_name(state.conn, holder)}" if holder else ", исполнителя нет")
                + f"\nдоска «{t['board_name']}» · /stale — все застои, /focus — борд целиком"
            )
            for boss in board.bosses_of(state.conn, int(t["area_id"])):
                try:
                    await bot.send_message(boss, text)
                except (TelegramForbiddenError, TelegramBadRequest) as exc:
                    log.info("застой-алерт %s до %s не дошёл: %s", t["id"], boss, exc)
        board.mark_reminder(state.conn, int(t["id"]), "stale", ts)


async def ask_long_blocked(bot: Bot, state: State, ts: int) -> None:
    """⛔ Длинный блок: спрашиваем «причина ещё актуальна?» кнопками, без текста."""
    for t in board.long_blocked(state.conn, STALE_DAYS, ts):
        prefs = board.settings_for(state.conn, STALE_ALERTS, board_id=int(t["board_id"]))
        if str(prefs.get("on", "on")) != "off":
            reason = render.esc(str(t["blocked_reason"] or "причина не записана"))
            text = (
                f"⛔ #{int(t['id'])} {render.esc(str(t['title']))} на блоке {int(t['age_days'])} дн, "
                f"причина «{reason}».\nВсё ещё ждём или ситуация изменилась?"
            )
            keys = _kb([[
                _btn("🕓 всё ещё ждём", f"bqa:wait:{int(t['id'])}"),
                _btn("✏️ новая причина", f"bqa:new:{int(t['id'])}"),
                _btn("✅ разблокирована", f"bqa:un:{int(t['id'])}"),
            ]])
            target = int(t["assignee_id"] or 0) or chat_of_board(state.conn, int(t["board_id"]))
            try:
                if target:
                    await bot.send_message(target, text, reply_markup=keys)
            except (TelegramForbiddenError, TelegramBadRequest) as exc:
                log.info("вопрос о блоке %s не дошёл: %s", t["id"], exc)
        board.mark_reminder(state.conn, int(t["id"]), "blockedask", ts)


async def send_digests(bot: Bot, state: State, ts: int) -> None:
    """Сводка по расписанию каждого борда; отметка живёт в настройках борда."""
    if lifecycle.quiet(ts, state.tz, state.conn):
        return  # в выходные и ночью сводки не будят чат
    local = datetime.fromtimestamp(ts, state.tz)
    today = local.strftime("%Y-%m-%d")
    rows = state.conn.execute(
        "SELECT cb.chat_id, cb.board_id, COALESCE(v.value, '09:00') AS at, COALESCE(s.value, '') AS last "
        "FROM chat_board cb LEFT JOIN board_settings v ON v.board_id = cb.board_id AND v.key = ? "
        "LEFT JOIN board_settings s ON s.board_id = cb.board_id AND s.key = ?",
        (DIGEST_AT, DIGEST_LAST),
    )
    for row in rows:
        if local.strftime("%H:%M") != row["at"] or row["last"] == today:
            continue
        current = board.board_for_chat(state.conn, int(row["chat_id"]))
        if current is None:
            continue
        summary = board.digest(state.conn, int(row["board_id"]), ts)
        text = render.digest_text(str(current["area_name"]), str(current["name"]), summary, state.tz, ts)
        try:
            await bot.send_message(int(row["chat_id"]), text)
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            log.info("сводка в %s не дошла: %s", row["chat_id"], exc)
        state.conn.execute(
            "INSERT OR REPLACE INTO board_settings (board_id, key, value) VALUES (?, ?, ?)",
            (int(row["board_id"]), DIGEST_LAST, today),
        )


async def send_boss_reports(bot: Bot, state: State, ts: int) -> None:
    """Отчёт руководителю в личку: 10:00 — что в работе, 18:00 — что сделано за день.

    Будни (выходные отсекает тихое окно); тумблер «📣 отчёты» в меню «🧰 профи».
    """
    if lifecycle.quiet(ts, state.tz, state.conn):
        return
    local = datetime.fromtimestamp(ts, state.tz)
    today = local.strftime("%Y-%m-%d")
    hhmm = local.strftime("%H:%M")
    day_start = int(datetime(local.year, local.month, local.day, tzinfo=state.tz).timestamp())
    rows = state.conn.execute(
        "SELECT cb.board_id, b.name AS board_name, b.area_id, a.name AS area_name "
        "FROM chat_board cb JOIN boards b ON b.id = cb.board_id JOIN areas a ON a.id = b.area_id"
    ).fetchall()
    for row in rows:
        board_id = int(row["board_id"])
        flag = state.conn.execute(
            "SELECT value FROM board_settings WHERE board_id = ? AND key = ?",
            (board_id, BOSS_REPORT),
        ).fetchone()
        if flag is not None and str(flag["value"]) == "off":
            continue
        last = state.conn.execute(
            "SELECT value FROM board_settings WHERE board_id = ? AND key = ?", (board_id, BOSS_LAST)
        ).fetchone()
        done_marks = f"{last['value']}" if last else ""
        for mode, at in BOSS_TIMES:
            if hhmm != at or f"{today}:{mode[0]}" in done_marks:
                continue
            bosses = [
                uid
                for uid in board.bosses_of(state.conn, int(row["area_id"]))
                if not board.on_vacation(state.conn, uid, ts)
            ]
            if not bosses:
                continue
            tasks = (
                board.tasks_in_progress(state.conn, board_id)
                if mode == "morning"
                else board.tasks_done_on(state.conn, board_id, day_start, ts)
            )
            text = render.boss_report_text(
                mode, str(row["area_name"]), str(row["board_name"]), tasks, state.tz, ts
            )
            arrived = False
            for uid in bosses:
                try:
                    await bot.send_message(uid, text)
                    arrived = True
                except (TelegramForbiddenError, TelegramBadRequest) as exc:
                    log.info("отчёт %s для %s не дошёл: %s", mode, uid, exc)
            if arrived:
                state.conn.execute(
                    "INSERT OR REPLACE INTO board_settings (board_id, key, value) VALUES (?, ?, ?)",
                    (board_id, BOSS_LAST, f"{done_marks} {today}:{mode[0]}".strip()),
                )
                done_marks = f"{done_marks} {today}:{mode[0]}".strip()


def _area_flag(state: State, area_id: int, key: str) -> str:
    row = state.conn.execute(
        "SELECT value FROM settings_scoped WHERE scope = 'area' AND scope_id = ? AND key = ?",
        (area_id, key),
    ).fetchone()
    return "" if row is None else str(row["value"])


def _area_flag_set(state: State, area_id: int, key: str, value: str) -> None:
    state.conn.execute(
        "INSERT INTO settings_scoped (scope, scope_id, key, value, updated_at) VALUES ('area', ?, ?, ?, ?) "
        "ON CONFLICT(scope, scope_id, key) DO UPDATE SET value = excluded.value, "
        "updated_at = excluded.updated_at",
        (area_id, key, value, now()),
    )


async def send_weekly_reports(bot: Bot, state: State, ts: int) -> None:
    """Понедельник 10:00 — неделя области цифрами в личку руководителям."""
    if lifecycle.quiet(ts, state.tz, state.conn):
        return
    local = datetime.fromtimestamp(ts, state.tz)
    if local.weekday() != 0 or local.strftime("%H:%M") != WEEKLY_AT:
        return
    week = local.strftime("%G-W%V")
    day_start = int(datetime(local.year, local.month, local.day, tzinfo=state.tz).timestamp())
    week_start = day_start - 7 * 86400
    rows = state.conn.execute(
        "SELECT id, name FROM areas WHERE archived = 0 ORDER BY id"
    ).fetchall()
    for row in rows:
        area_id = int(row["id"])
        if _area_flag(state, area_id, WEEKLY_REPORT) == "off":
            continue
        if _area_flag(state, area_id, WEEKLY_LAST) == week:
            continue
        bosses = [
            uid
            for uid in board.bosses_of(state.conn, area_id)
            if not board.on_vacation(state.conn, uid, ts)
        ]
        if not bosses:
            continue
        data = board.weekly_stats(state.conn, area_id, week_start, ts)
        text = render.weekly_report_text(str(row["name"]), data, state.tz, week_start, ts)
        arrived = False
        for uid in bosses:
            try:
                await bot.send_message(uid, text)
                arrived = True
            except (TelegramForbiddenError, TelegramBadRequest) as exc:
                log.info("недельный отчёт для %s не дошёл: %s", uid, exc)
        if arrived:
            with tx(state.conn):
                _area_flag_set(state, area_id, WEEKLY_LAST, week)


async def flush_notifications(bot: Bot, state: State, ts: int | None = None) -> None:
    """Личные уведомления очереди (назначили, упомянули) уходят в личку."""
    ts = ts or now()
    if lifecycle.quiet(ts, state.tz, state.conn):
        return  # выходные и ночь: очередь терпеливо ждёт
    for note in lifecycle.pending(state.conn):
        if board.on_vacation(state.conn, int(note["user_id"]), ts):
            continue  # в отпуске очередь ждёт
        try:
            await bot.send_message(
                int(note["user_id"]), render.notice_text(str(note["kind"]), note["payload"])
            )
            lifecycle.mark_sent(state.conn, int(note["id"]))
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            log.info("уведомление %s не дошло: %s", note["id"], exc)
            lifecycle.mark_sent(state.conn, int(note["id"]), failed=True)


async def flush_webhooks(state: State) -> None:
    """Исходящие вебхуки: пачками из очереди, с повторами и dead_letter."""
    import aiohttp

    for row in lifecycle.pending_deliveries(state.conn, 10):
        headers = {"Content-Type": "application/json"}
        if row["secret"]:
            headers["X-Kanban-Secret"] = str(row["secret"])
        ok, error = False, ""
        try:
            timeout = aiohttp.ClientTimeout(total=8)
            async with aiohttp.ClientSession(timeout=timeout) as sess, sess.post(
                str(row["url"]), json=row["payload"], headers=headers
            ) as resp:
                ok = resp.status < 300
                if not ok:
                    error = f"HTTP {resp.status}"
        except Exception as exc:  # сеть чужая: любые ошибки в журнал доставки
            error = str(exc)[:200]
        lifecycle.mark_delivery(state.conn, int(row["id"]), ok=ok, error=error)


STANDUP_LAST = "standup_last"


async def send_standups(bot: Bot, state: State, ts: int) -> None:
    """Утренний стендап в личку тем, кто поставил /notify standup ЧЧ:ММ."""
    if lifecycle.quiet(ts, state.tz, state.conn):
        return  # стендап — это про рабочие дни
    local = datetime.fromtimestamp(ts, state.tz)
    today = local.strftime("%Y-%m-%d")
    people = state.conn.execute(
        "SELECT DISTINCT am.user_id FROM area_members am "
        "JOIN users u ON u.tg_user_id = am.user_id"
    ).fetchall()
    for row in people:
        uid = int(row["user_id"])
        if board.on_vacation(state.conn, uid, ts):
            continue
        prefs = board.settings_for(state.conn, "standup", uid)
        at = str(prefs.get("at", ""))
        if not at or at != local.strftime("%H:%M"):
            continue
        last = board.settings_for(state.conn, STANDUP_LAST, uid)
        if str(last.get("day", "")) == today:
            continue
        doing = state.conn.execute(
            "SELECT t.*, c.name AS column_name FROM tasks t JOIN columns c ON c.id = t.column_id "
            "WHERE t.assignee_id = ? AND t.closed_at IS NULL AND t.archived_at IS NULL "
            "ORDER BY t.due_at IS NULL, t.due_at LIMIT 8",
            (uid,),
        ).fetchall()
        closed = state.conn.execute(
            "SELECT id, title FROM tasks WHERE assignee_id = ? AND closed_at >= ? "
            "AND archived_at IS NULL ORDER BY closed_at DESC LIMIT 8",
            (uid, ts - 86400),
        ).fetchall()
        late = [t for t in doing if t["due_at"] is not None and int(t["due_at"]) < ts]
        name = board.display_name(state.conn, uid)
        try:
            await bot.send_message(
                uid,
                render.standup_text(
                    name,
                    [dict(x) for x in closed],
                    [dict(x) for x in doing],
                    [dict(x) for x in late],
                    state.tz,
                    ts,
                ),
            )
            board.set_setting(state.conn, STANDUP_LAST, {"day": today}, scope="user", scope_id=uid)
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            log.info("стендап для %s не дошёл: %s", uid, exc)


WEB_MENU_KEY = "web_menu_url"  # адрес борда, на который уже повесили меню-кнопку
WEB_MENU_TEXT = "🖥 борд"


async def ensure_web_menu(bot: Bot, state: State) -> None:
    """Меню-кнопка бота открывает веб-борд: ставим её сами, без BotFather.

    Адрес берём из TGKANBAN_WEB_URL, а если он не задан — у туннеля (cloudflared
    отдаёт свой адрес на metrics-порту). Туннель может сменить адрес, поэтому
    проверяемся в каждом фоновом проходе, но Telegram дёргаем только при смене.
    """
    url = await api.public_url()
    if not url:
        return
    if backup.get_setting(state.conn, WEB_MENU_KEY) == url:
        return
    try:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text=WEB_MENU_TEXT, web_app=WebAppInfo(url=url))
        )
    except TelegramAPIError as exc:
        log.warning("кнопка борда в меню не поставлена: %s", exc)
        return
    backup.set_setting(state.conn, WEB_MENU_KEY, url)
    log.info("меню-кнопка бота ведёт на борд: %s", url)


async def _loop(bot: Bot, state: State) -> None:
    while True:
        try:
            await tick(bot, state)
        except Exception:  # фон не должен ронять бота
            log.exception("фоновый проход упал")
        await asyncio.sleep(60)


async def run_bot(token: str, state: State, ticker: bool = True) -> int:
    bot = Bot(token, session=tgnet.session(), default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    api_runner = await api.start_if_configured(state)
    worker: asyncio.Task[None] | None = None
    try:
        me = await bot.get_me()
        state.bot_username = str(me.username or "")
        log.info("вошёл как @%s", me.username)
        await bot.set_my_commands(MY_COMMANDS)
        await ensure_web_menu(bot, state)
        if not ticker:
            await tick(bot, state)
            return 0
        worker = asyncio.create_task(_loop(bot, state))
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        if worker is not None:
            worker.cancel()
        if api_runner is not None:
            await api_runner.cleanup()
        await bot.session.close()
    return 0


# --- меню: все действия кнопками -------------------------------------

# шаг меню -> (о чём попросить, какую команду вызвать, префикс аргументов)
ASKS: dict[str, tuple[str, str, str]] = {
    "new": ("напиши текст задачи: можно @anna #ярлык приоритет высокий срок завтра", "add", ""),
    "find": ("что искать в задачах?", "find", ""),
    "note": ("комментарий: номер и текст, например «12 ждём доступ к тестам»", "note", ""),
    "move": ("переместить: номер и колонка, например «12 в работе»", "move", ""),
    "prio": ("приоритет: номер и уровень — низкий, обычный, высокий, критичный", "prio", ""),
    "due": ("срок: номер и дата, например «12 завтра»", "due", ""),
    "assign": ("исполнитель: номер и @username, например «12 @anna»", "assign", ""),
    "block": ("блокировка: номер и причина, например «12 ждём сервер»", "block", ""),
    "status": ("о ком спрашиваем? @username — или напиши «все», чтобы спросить каждого", "ask", ""),
    "repeat": ("повтор: номер и правило — «12 каждый пн», «нет» — снять", "repeat", ""),
    "est": ("оценка: номер и время — «12 2ч» · «90м» · «нет» — снять", "est", ""),
    "spent": ("потрачено: номер и время — «12 1ч30м»", "spent", ""),
    "back": ("возврат: номер и причина — «12 не моё, нужен доступ»", "back", ""),
    "review": ("приёмка: номер и @username — «12 @anna» · «12 -» — снять", "review", ""),
    "share": ("карточку в личку: номер и @username — «12 @anna»", "share", ""),
    "away": ("отпуск до когда? например «09.02» · «нет» — снять", "away", ""),
    "give": ("кто кому передаёт дела? например «@anna @ivan»", "give", ""),
    "notify": (
        "что с уведомлениями? «on», «off», «standup 09:30», «standup off»", "notify", ""
    ),
    "label": ("ярлык: номер и имя, например «12 hotfix»", "label", ""),
    "check": ("пункт чек-листа: номер и текст, например «12 проверить на трёх машинах»", "check", "add"),
    "limit": ("лимит колонки: колонка и число, например «doing 3»", "limit", ""),
    "pin": ("какую колонку закрепить: очередь, в работе, ревью", "pin", ""),
    "invite": ("кого зовём? напиши @username — роль выдам следующим шагом", "invite", ""),
    "role": ("кому и какую роль: например «set @anna руководитель»", "role", ""),
    "team": ("как назвать команду?", "team", "create"),
    "teamall": ("как назвать команду для всех участников чата?", "team", "create"),
    "area": ("как назвать проектную область?", "area", "create"),
    "board": ("как назвать доску?", "board", "create"),
    "use": ("на какую доску перевести этот чат? список — кнопкой «доски области»", "board", "use"),
    "theme": ("как назвать тему?", "theme", ""),
    "unblock": ("снять блок: номер задачи, например «12»", "unblock", ""),
    "depends": ("связь: номер задачи и блокёр — «12 8»; «12 -8» — снять", "depends", ""),
    "archive": ("в архив: номер задачи, например «12»", "archive", ""),
    "bulk": ("массой: «close 3 5 7», «assign @ivan 3 5», «prio высокий 3 5»", "bulk", ""),
    "flowadd": ("правило перехода: «add Очередь В_работе исполнитель», «del 2»", "flow", ""),
    "hookadd": ("вебхук: «add URL create,move,close» или «del 3»", "hook", ""),
    "apikeyadd": ("ключ API: «create Имя» или «del 3»", "apikey", ""),
    "history": ("история задачи: номер, например «12»", "history", ""),
    "ocr": ("скриншот какой задачи прочитать? номер, например «12»", "ocr", ""),
    "digestat": ("время сводки в этот чат: «09:30» или «выкл»", "digest", ""),
    "quiethours": ("ночные тихие часы: «22-09» (с 22 до 9) или «off»", "quiet", ""),
    "import": ("скинь CSV файлом или вставь текст со строками задач", "import", ""),
}

# хвост аргументов для шагов меню, где команде нужен ключ (все участники сразу)
ASKS_TAIL: dict[str, str] = {"teamall": "все"}


# шаг меню протухает: дольше получаса вопрос ждать незачем (§10 v5)
FLOW_TTL = 30 * 60


def flow_set(chat_id: int, action: str) -> None:
    """Меню задало вопрос — ждём ответ текстом от этого чата."""
    st().conn.execute(
        "INSERT OR REPLACE INTO flows (chat_id, action, arg, updated_at) VALUES (?, ?, '', ?)",
        (chat_id, action, now()),
    )


def flow_get(chat_id: int) -> sqlite3.Row | None:
    """Активный шаг меню; просроченный вычищается при первом же взгляде."""
    row = st().conn.execute("SELECT * FROM flows WHERE chat_id = ?", (chat_id,)).fetchone()
    if row is None:
        return None
    if now() - int(row["updated_at"] or 0) > FLOW_TTL:
        flow_clear(chat_id)
        return None
    return row


def flow_clear(chat_id: int) -> None:
    st().conn.execute("DELETE FROM flows WHERE chat_id = ?", (chat_id,))


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def menu_main() -> InlineKeyboardMarkup:
    return _kb(
        [
            [_btn("✏️ новая задача", "ask:new"), _btn("🧩 по шаблону", "tpl:start")],
            [
                _btn("🛠 что-то поправить", "mn:tasks"),
                _btn("🗂 темы", "do:themes"),
                _btn("🎯 взять", "do:next"),
            ],
            [_btn("📋 очередь", "do:show:queue"), _btn("👤 мои задачи", "do:mine")],
            [_btn("🔎 поиск", "ask:find"), _btn("⏰ застрявшие", "do:stale:5")],
            [_btn("📊 где борд", "do:focus"), _btn("👥 загрузка людей", "do:load")],
            [_btn("📅 сроки и вехи", "do:calendar"), _btn("🌡 heatmap", "do:pic:heat")],
            [_btn("👥 люди и роли", "mn:people"), _btn("🗂 доски и области", "mn:boards")],
            [_btn("🧰 профи: связь, масса, вебхуки", "mn:tools")],
            [_btn("📊 сводка", "do:digest"), _btn("📤 csv", "do:export:csv"),
             _btn("📊 xlsx", "do:export:xlsx")],
            [_btn("🖼 борд картинкой", "do:pic:"), _btn("💾 копия в файлы", "do:backup:")],
            [_btn("↩️ отменить шаг", "do:undo"), _btn("🗂 история отмен", "do:undo:list")],
            [_btn("❓ справка", "mn:help")],
        ]
    )


def menu_tasks() -> InlineKeyboardMarkup:
    return _kb(
        [
            [_btn("➡️ переместить", "ask:move"), _btn("👤 назначить", "ask:assign")],
            [_btn("📝 комментарий", "ask:note"), _btn("✅ чек-лист", "ask:check")],
            [_btn("⏫ приоритет", "ask:prio"), _btn("⏰ срок", "ask:due")],
            [_btn("⛔ блокировка", "ask:block"), _btn("🔁 повтор", "ask:repeat")],
            [_btn("⏱ оценка", "ask:est"), _btn("⏳ потратил время", "ask:spent")],
            [_btn("↩ вернуть", "ask:back"), _btn("🔎 приёмка", "ask:review")],
            [_btn("🏷 ярлык", "ask:label"), _btn("📏 лимит колонки", "ask:limit")],
            [_btn("📌 закрепить колонку", "ask:pin"), _btn("📤 карточку человеку", "ask:share")],
            [_btn("🏷 словарь ярлыков", "do:labels"), _btn("🗂 типы задач", "do:type")],
            [_btn("⬅ назад", "mn:root")],
        ]
    )


def menu_tools() -> InlineKeyboardMarkup:
    return _kb(
        [
            [_btn("⛔ снять блок", "ask:unblock"), _btn("🔗 связь задач", "ask:depends")],
            [_btn("📐 пересчёт плана", "do:plan"), _btn("⛳ бейзлайн", "do:baseline")],
            [_btn("📏 план в .xlsx", "do:template:plan"), _btn("🗄 что в архиве", "do:archive")],
            [_btn("📦 массой", "ask:bulk")],
            [_btn("🕓 история задачи", "ask:history"), _btn("🧾 мои фильтры", "do:views")],
            [_btn("🔤 прочитать скриншот задачи", "ask:ocr")],
            [_btn("🚦 правила переходов", "do:flow"), _btn("✏️ правило", "ask:flowadd")],
            [_btn("🪝 вебхуки", "do:hook"), _btn("✏️ вебхук", "ask:hookadd")],
            [_btn("🔑 ключи API", "do:apikey"), _btn("✏️ ключ", "ask:apikeyadd")],
            [_btn("📊 журнал области", "do:usage"), _btn("🧩 мои шаблоны", "do:tpl")],
            [
                _btn("🗂 сводка по области", "do:digest:area"),
                _btn("📊 недельный отчёт пн 10:00", "wrt:toggle"),
            ],
            [_btn("📣 отчёт руководителю 10:00/18:00", "brt:toggle")],
            [_btn("🤫 тихие часы", "ask:quiethours")],
            [_btn("📥 импорт CSV", "ask:import"), _btn("📆 сроки в .ics", "do:calendar:ics")],
            [_btn("🚨 застой-алерты и вопросы о блоках", "sqa:toggle")],
            [_btn("🖥 веб-борд", "do:web")],
            [_btn("⬅ назад", "mn:root")],
        ]
    )


def menu_people() -> InlineKeyboardMarkup:
    return _kb(
        [
            [_btn("➕ позвать человека", "ask:invite"), _btn("👥 состав области", "do:people")],
            [_btn("🎭 выдать роль", "ask:role"), _btn("🏷 создать команду", "ask:team")],
            [_btn("👥 команда для всех", "ask:teamall"), _btn("⬅ назад", "mn:root")],
            [_btn("❓ спросить про задачи", "ask:status")],
            [_btn("🏖 я в отпуске", "ask:away"), _btn("🤝 передать дела", "ask:give")],
            [_btn("🔔 мои уведомления", "ask:notify")],
        ]
    )


def menu_boards() -> InlineKeyboardMarkup:
    return _kb(
        [
            [_btn("🆕 доска в области", "ask:board"), _btn("🔗 перевести чат на доску", "ask:use")],
            [_btn("🗂 доски области", "do:board:list"), _btn("📌 закрепить колонку", "ask:pin")],
            [
                _btn("⏰ мои по сроку в закреп", "do:pin:мои по сроку"),
                _btn("🗂 мои по статусам в закреп", "do:pin:мои по статусам"),
            ],
            [_btn("🏗 создать область", "ask:area"), _btn("📄 мои области", "do:area:list")],
            [_btn("⏰ время сводки в чат", "ask:digestat")],
            [_btn("⬅ назад", "mn:root")],
        ]
    )


async def run_command(target: Message, bot: Bot, name: str, args: str) -> None:
    """Кнопка меню делает ровно то же, что команда: тот же обработчик, те же аргументы."""
    fn = HANDLERS[name]
    kwargs: dict[str, Any] = {}
    params = inspect.signature(fn).parameters
    if "command" in params:
        kwargs["command"] = CommandObject(command=name, args=args)
    if "bot" in params:
        kwargs["bot"] = bot
    await fn(target, **kwargs)


async def _menu_action(cb: CallbackQuery, bot: Bot, head: str, rest: str) -> None:
    message = cb.message
    if not isinstance(message, Message):
        return
    if head == "do":
        name, _, extra = rest.partition(":")
        await run_command(message, bot, name, extra)
        await cb.answer()
        return
    if head == "mn":
        if rest == "tasks":
            await message.edit_text(
                "что делаем с задачей? номер — в начале ответа", reply_markup=menu_tasks()
            )
        elif rest == "people":
            await message.edit_text("люди и роли", reply_markup=menu_people())
        elif rest == "boards":
            await message.edit_text("доски и области", reply_markup=menu_boards())
        elif rest == "tools":
            await message.edit_text(
                "инструменты для тех, кто рулит бордом", reply_markup=menu_tools()
            )
        elif rest == "help":
            await message.edit_text(render.help_text(), reply_markup=menu_help())
        elif rest == "flood":
            await confirm_flood(message, st().conn)
        else:
            await message.edit_text("что делаем?", reply_markup=menu_main())
        await cb.answer()
        return
    prompt = ASKS.get(rest)
    if prompt is None:
        await cb.answer("не знаю такой шаг")
        return
    flow_set(int(message.chat.id), rest)
    await message.answer(prompt[0], reply_markup=_kb([[_btn("✖ отмена", "do:menu")]]))
    await cb.answer("ждём текст")


@router.message(F.text)
async def on_text(message: Message, bot: Bot) -> None:
    """Текст после кнопки меню уходит в ту же команду, что и ручная команда."""
    chat_id = int(message.chat.id)
    text = (message.text or "").strip()
    # команды, зарегистрированные после on_text, вручную тоже сюда: aiogram
    # пропускает первое совпавшее окно, поэтому раскладываем их сами
    if text.startswith("/"):
        head, _, tail = text[1:].partition(" ")
        name = head.split("@", 1)[0].lower()
        if name in HANDLERS:
            await run_command(message, bot, name, tail.strip())
            return
    row = flow_get(chat_id)
    if row is None:
        await message.answer("меню: /menu", reply_markup=menu_main())
        return
    if str(row["action"]) == FLOOD_FLOW:
        flow_clear(chat_id)
        await finish_flood(message, bot, text)
        return
    if str(row["action"]) == CONFIRM_FLOW:
        flow_clear(chat_id)
        await finish_confirm(message, row, text)
        return
    if str(row["action"]).startswith("tpl:"):
        await _tpl_text_step(message, chat_id, str(row["action"]), text)
        return
    if str(row["action"]).startswith("thnew:"):
        await _theme_new_text(message, bot, chat_id, str(row["action"]), text)
        return
    if str(row["action"]).startswith("rpn:"):
        await _repeat_text(message, bot, chat_id, str(row["action"]), text)
        return
    if str(row["action"]).startswith("apn:"):
        await _accept_text(message, bot, chat_id, str(row["action"]), text)
        return
    if str(row["action"]).startswith("bkn:"):
        await _back_text(message, bot, chat_id, str(row["action"]), text)
        return
    if str(row["action"]).startswith("sbn:"):
        await _sub_text(message, bot, chat_id, str(row["action"]), text)
        return
    if str(row["action"]).startswith("bqn:"):
        await _block_note_text(message, bot, chat_id, str(row["action"]), text)
        return
    if str(row["action"]).startswith("aqa:"):
        await _status_answer(message, bot, chat_id, str(row["action"]), text)
        return
    if str(row["action"]).startswith(("gvn:", "avn:")):
        await _person_flow(message, bot, chat_id, str(row["action"]), text)
        return
    for mark, name in (
        ("esn:", "est"),
        ("spn:", "spent"),
        ("shn:", "share"),
        ("ntn:", "note"),
        ("asn:", "assign"),
        ("bln:", "block"),
        ("dpn:", "depends"),
        ("edn:", "edit"),
        ("den:", "desc"),
    ):
        if str(row["action"]).startswith(mark):
            await _task_text(message, bot, chat_id, str(row["action"]), name)
            return
    prompt = ASKS.get(str(row["action"]))
    flow_clear(chat_id)
    if prompt is None or text.lower() in ("отмена", "cancel", "/cancel"):
        await message.answer("отменил", reply_markup=menu_main())
        return
    _, name, prefix = prompt
    args = f"{prefix} {text}".strip()
    tail = ASKS_TAIL.get(str(row["action"]))
    if tail:
        args = f"{args} {tail}"
    await run_command(message, bot, name, args)
    await message.answer("готово", reply_markup=menu_main())


@router.message(Command("board"))
async def cmd_board(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split(None, 1)
    action = parts[0].lower() if parts else "list"
    who = int(ctx.who.id)
    try:
        if action == "create" and len(parts) > 1:
            with tx(st().conn):
                made = board.create_board(st().conn, ctx.area_id, parts[1], who)
            await message.answer(f"доска «{render.esc(str(made['name']))}» создана", reply_markup=menu_main())
            return
        if action == "use" and len(parts) > 1:
            pinned = feed_messages_of(int(message.chat.id))
            with tx(st().conn):
                picked = board.pick_board(st().conn, ctx.area_id, parts[1])
                board.rebind_chat(st().conn, int(message.chat.id), int(picked["id"]), who)
            await unpin_feeds(bot, int(message.chat.id), pinned)
            await message.answer(
                f"этот чат ведёт доску «{render.esc(str(picked['name']))}»; "
                "закреплённые ленты сняты, закрепим заново: /pin очередь",
                reply_markup=menu_main(),
            )
            return
        if action == "rename" and len(parts) > 1:
            words = parts[1].split()
            old = board.pick_board(st().conn, ctx.area_id, " ".join(words[:-1]) or parts[1])
            with tx(st().conn):
                made = board.rename_board(st().conn, int(old["id"]), words[-1], who)
            await message.answer(
                f"доска «{render.esc(str(old['name']))}» → «{render.esc(str(made['name']))}»"
            )
            return
        if action in ("archive", "unarchive") and len(parts) > 1:
            picked = board.pick_board(st().conn, ctx.area_id, parts[1])
            with tx(st().conn):
                if action == "archive":
                    board.archive_board(st().conn, int(picked["id"]), who)
                else:
                    board.unarchive_board(st().conn, int(picked["id"]), who)
            mark = "в архиве: только чтение" if action == "archive" else "снова работает"
            await message.answer(f"доска «{render.esc(str(picked['name']))}» — {mark}")
            return
        if action == "delete" and len(parts) > 1:
            picked = board.pick_board(st().conn, ctx.area_id, parts[1])
            counts = board.board_counts(st().conn, int(picked["id"]))
            await ask_confirm(
                message,
                "board",
                int(picked["id"]),
                f"⚠️ удалю доску «{render.esc(str(picked['name']))}»: "
                f"{counts['tasks']} задач, {counts['columns']} колонок, {counts['feeds']} лент. "
                "С этой доски должен вести чат на другую доску: /board use. Копию сделаю заранее.",
            )
            return
        if action in ("link", "unlink") and len(parts) > 1:
            picked = board.pick_board(st().conn, ctx.area_id, parts[1])
            with tx(st().conn):
                token = board.set_guest_link(st().conn, int(picked["id"]), who, action == "link")
            if token is None:
                await message.answer(f"гостевая ссылка «{render.esc(str(picked['name']))}» выключена")
            else:
                username = st().bot_username or "kanban_grinders_bot"
                await message.answer(
                    f"гостевая ссылка доски «{render.esc(str(picked['name']))}»:\n"
                    f"https://t.me/{username}?start=g{token}\n"
                    "гость станет наблюдателем области"
                )
            return
        found = board.list_boards(st().conn, ctx.area_id)
    except (board.BoardError, ValueError) as exc:
        await message.answer(str(exc), reply_markup=menu_main())
        return
    if not found:
        await message.answer("досок нет", reply_markup=menu_main())
        return
    lines = []
    for item in found:
        bound = " · этот чат" if item["chat_id"] == int(message.chat.id) else ""
        archived = " · 🔒 архив" if item.get("archived_at") is not None else ""
        lines.append(
            f"<b>{render.esc(str(item['name']))}</b>: "
            f"{item['open_tasks']} открытых{bound}{archived}"
        )
    keys = _kb([[_btn("🆕 доска", "ask:board"), _btn("🔗 перевести чат", "ask:use")]])
    await message.answer("\n".join(lines), reply_markup=keys)


@router.message(Command("link"))
async def cmd_link(message: Message, bot: Bot, command: CommandObject) -> None:
    if await scope(message) is None:
        return
    try:
        task_id = _id_of(command.args or "")
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await send_link(bot, int(message.chat.id), task_id)


@router.message(Command("share"))
async def cmd_share(message: Message, bot: Bot, command: CommandObject) -> None:
    """Задача в личку человеку: он получает карточку со своими кнопками.

    Если человек ещё не открывал бота, ссылка уходит в текущий чат — её можно
    переслать, и по ней человек попадёт прямо в карточку.
    """
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split()
    if not parts:
        await message.answer("/share 12 @anna — кинуть задачу в личку, /share 12 — просто ссылку")
        return
    try:
        task_id = _id_of(parts[0])
        task = board.get_task(st().conn, task_id)
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    if len(parts) < 2:
        await send_link(bot, int(message.chat.id), task_id)
        return
    handle = parts[1].lstrip("@")
    person = board.user_by_username(st().conn, handle)
    if person is None:
        await message.answer(f"@{handle} ещё не открывал бота: перешли ссылку ниже")
        await send_link(bot, int(message.chat.id), task_id)
        return
    area_id = board.area_for_board(st().conn, int(task["board_id"]))
    with tx(st().conn):
        board.autojoin(st().conn, area_id, int(person["tg_user_id"]))
    await send_card(bot, int(person["tg_user_id"]), task_id)
    to = board.display_name(st().conn, int(person["tg_user_id"]))
    await message.answer(f"задача #{task_id} отправлена: {to}")


IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def _ocr_target(task_id: int) -> dict[str, Any] | None:
    """Свежий скриншот задачи: только то, что сохранено файлом и читается картинкой."""
    for row in reversed(board.attachments_of(st().conn, int(task_id))):
        path = Path(str(row.get("local_path") or ""))
        if not str(row.get("local_path") or ""):
            continue
        if path.exists() and (str(row.get("kind")) == "photo" or path.suffix.lower() in IMAGE_EXT):
            return row
    return None


def _ocr_keyboard(attachment_id: int) -> InlineKeyboardMarkup:
    return _kb(
        [
            [_btn("📄 как описание", f"do:ocr_apply:{int(attachment_id)}:replace")],
            [_btn("➕ дополнить описание", f"do:ocr_apply:{int(attachment_id)}:append")],
        ]
    )


@router.message(Command("ocr"))
async def cmd_ocr(message: Message, bot: Bot, command: CommandObject) -> None:
    """Текст со скриншота задачи; вставка в описание — отдельным шагом."""
    ctx = await scope(message)
    if ctx is None:
        return
    args = (command.args or "").strip()
    if not args:
        await message.answer("/ocr 12 — прочитать скриншот задачи", reply_markup=menu_tools())
        return
    try:
        task_id = _id_of(args)
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    row = _ocr_target(task_id)
    if row is None:
        await message.answer(
            f"у задачи #{task_id} нет сохранённого скриншота — пришли картинку с подписью «/attach {task_id}»"
        )
        return
    try:
        text = await ocr.recognize_image(Path(str(row["local_path"])))
    except Exception as exc:  # движок может быть недоступен — это не роняет приём
        log.warning("ocr #%s: %s", row["id"], exc)
        await message.answer("текст не читается: движок распознавания сейчас недоступен")
        return
    if not text:
        await message.answer("на картинке текста нет")
        return
    with tx(st().conn):
        row = board.set_ocr_text(st().conn, int(row["id"]), int(ctx.who.id), text)
    await message.answer(
        f"текст с картинки задачи #{task_id}:\n{render.esc(text[:3000])}",
        reply_markup=_ocr_keyboard(int(row["id"])),
    )


@router.message(Command("ocr_apply"))
async def cmd_ocr_apply(message: Message, bot: Bot, command: CommandObject) -> None:
    """Распознанный текст в описание: заменяет или дополняет."""
    ctx = await scope(message)
    if ctx is None:
        return
    raw = (command.args or "").strip().replace(" ", ":")
    ident, _, mode = raw.partition(":")
    if not ident.isdigit():
        await message.answer("/ocr_apply <вложение> replace|append — нужен распознанный текст")
        return
    try:
        row = board.get_attachment(st().conn, int(ident))
        text = str(row.get("ocr_text") or "").strip()
        if not text:
            await message.answer("текст ещё не распознан: /ocr <номер задачи>")
            return
        task_id = int(row["task_id"])
        old = str(board.get_task(st().conn, task_id).get("description") or "").strip()
        new = f"{old}\n\n{text}" if mode == "append" and old else text
        t = board.set_description(st().conn, task_id, int(ctx.who.id), new)
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, int(t["id"]))
    await message.answer(
        f"описание задачи #{int(t['id'])} обновлено", reply_markup=_ocr_keyboard(int(row["id"]))
    )


async def open_task_link(bot: Bot, message: Message, task_id: int, ctx: Ctx) -> None:
    """Человек пришёл по ссылке на задачу: пускаем в область и показываем карточку."""
    try:
        task = board.get_task(st().conn, task_id)
    except board.NotFound:
        await message.answer("такой задачи больше нет", reply_markup=menu_main())
        return
    area_id = board.area_for_board(st().conn, int(task["board_id"]))
    with tx(st().conn):
        joined = board.autojoin(st().conn, area_id, int(ctx.who.id))
    if joined:
        area = board.area(st().conn, area_id)
        await message.answer(f"задача из области «{render.esc(str(area['name']))}» — ты в ней участник")
    await send_card(bot, int(message.chat.id), task_id)


# --- вид ленты, потоп и копии ----------------------------------------

FLOOD_FLOW = "flood"
FLOOD_PASSWORD = "потоп"  # noqa: S105 - не секрет, а защита от случайного «начать сначала»
FLOOD_HINT = "второе переспрашивание: напиши пароль (он про наводнение, 5 букв)"


def menu_help() -> InlineKeyboardMarkup:
    rows = list(menu_main().inline_keyboard)
    rows.append([_btn("🌊 начать сначала", "mn:flood")])
    return _kb(rows)


def _column_with_slug(conn: sqlite3.Connection, board_id: int, slug: str) -> int:
    for column in board.columns_of(conn, board_id):
        if str(column["slug"]) == slug:
            return int(column["id"])
    return int(board.pick_column(conn, board_id, "queue")["id"])


async def _feed_button(cb: CallbackQuery, bot: Bot, head: str, rest: str) -> None:
    """Кнопки под лентой: чем её показывать и какой борд брать."""
    feed_id, _, tail = rest.partition(":")
    row = st().conn.execute("SELECT * FROM feeds WHERE id = ?", (int(feed_id),)).fetchone()
    if row is None or cb.from_user is None:
        await cb.answer("эту ленту уже сняли")
        return
    feed = dict(row)
    old_board = int(feed["board_id"])
    target = old_board
    if head == "fv":
        mode = tail if tail in ("column", "due", "status") else "column"
        st().conn.execute(
            "UPDATE feeds SET mode = ?, owner_id = ? WHERE id = ?",
            (mode, int(cb.from_user.id), int(feed_id)),
        )
    else:
        boards = board.list_boards(st().conn, board.area_for_board(st().conn, old_board))
        here = next((i for i, item in enumerate(boards) if int(item["id"]) == old_board), 0)
        if head == "fbd":
            target = int(tail)
        else:
            step = int(tail or "1")
            target = int(boards[max(0, min(len(boards) - 1, here + step))]["id"])
        slug = str(board.column(st().conn, int(feed["column_id"]))["slug"])
        st().conn.execute(
            "UPDATE feeds SET board_id = ?, column_id = ? WHERE id = ?",
            (target, _column_with_slug(st().conn, target, slug), int(feed_id)),
        )
    await push_feeds(bot, old_board)
    if head != "fv":
        await push_feeds(bot, target)
    await cb.answer("готово")


async def confirm_flood(message: Message, conn: sqlite3.Connection) -> None:
    """Первое переспрашивание: что именно уйдёт в топку."""
    stats = backup.counts(conn)
    lines = [
        "<b>🌊 Потоп</b>",
        f"удалю всё: {stats['tasks']} задач, {stats['boards']} досок, {stats['areas']} областей, "
        f"{stats['comments']} комментариев, {stats['labels']} ярлыков",
        "люди останутся, чтобы не звать их заново",
        "перед топкой сделаю копию в файлы",
    ]
    await message.answer(
        "\n".join(lines),
        reply_markup=_kb([[_btn("🌊 да, топить", "fl:yes"), _btn("✖ отмена", "fl:no")]]),
    )


async def _flood_button(cb: CallbackQuery, rest: str) -> None:
    message = cb.message
    if not isinstance(message, Message):
        return
    if rest != "yes":
        await message.edit_text("отбой", reply_markup=menu_main())
        await cb.answer()
        return
    flow_set(int(message.chat.id), FLOOD_FLOW)
    await message.edit_text(FLOOD_HINT, reply_markup=_kb([[_btn("✖ отмена", "fl:no")]]))
    await cb.answer()


async def finish_flood(message: Message, bot: Bot, text: str) -> None:
    """Второе переспрашивание: сошёл пароль — улетает всё."""
    if text.strip().lower() != FLOOD_PASSWORD:
        await message.answer("пароль не тот; ничего не удалено", reply_markup=menu_main())
        return
    manifest = backup.dump(st().conn, backup.BACKUP_DIR, tz=st().tz, why="потоп")
    gone = backup.wipe(st().conn)
    await message.answer(
        f"⛈ потоп: удалено {gone['tasks']} задач, {gone['boards']} досок, {gone['areas']} областей\n"
        f"копия: {manifest['path']}\nдальше — /start, и бот заведёт новую область",
        reply_markup=menu_main(),
    )


# --- подтверждение hard-удаления: область, доска, команда ---------------

CONFIRM_FLOW = "confirm"
CONFIRM_WORDS = ("удали", "удалить", "да", "yes")
KIND_WORDS = {"area": "область", "board": "доску", "team": "команду"}
COUNT_WORDS = {
    "tasks": "задач",
    "boards": "досок",
    "columns": "колонок",
    "feeds": "лент",
    "teams": "команд",
    "themes": "тем",
    "labels": "ярлыков",
}


async def ask_confirm(message: Message, kind: str, obj_id: int, text: str) -> None:
    """Первое переспрашивание перед удалением: ждём из чата слово «удали»."""
    st().conn.execute(
        "INSERT OR REPLACE INTO flows (chat_id, action, arg, updated_at) VALUES (?, ?, ?, ?)",
        (int(message.chat.id), CONFIRM_FLOW, json.dumps({"kind": kind, "id": int(obj_id)}), now()),
    )
    await message.answer(
        text + "\nнапиши «удали» — или «отмена»",
        reply_markup=_kb([[_btn("✖ отмена", "do:menu")]]),
    )


async def finish_confirm(message: Message, row: sqlite3.Row, text: str) -> None:
    """Сошло слово — удаляем hard; копия всей базы пишется заранее."""
    try:
        data = json.loads(str(row["arg"] or "{}"))
    except json.JSONDecodeError:
        data = {}
    kind, obj_id = str(data.get("kind", "")), int(data.get("id") or 0)
    if kind not in KIND_WORDS or text.strip().lower() not in CONFIRM_WORDS:
        await message.answer("отменил: ничего не удалено", reply_markup=menu_main())
        return
    if message.from_user is None:
        return
    who = int(message.from_user.id)
    conn = st().conn
    try:
        # копия пишется до транзакции: conn.backup() не терпит открытой tx
        manifest = backup.dump(conn, backup.BACKUP_DIR, tz=st().tz, why=f"удаление: {kind}")
        with tx(conn):
            if kind == "area":
                gone = board.delete_area(conn, obj_id, who)
            elif kind == "board":
                gone = board.delete_board(conn, obj_id, who)
            else:
                gone = {"name": board.delete_team(conn, obj_id, who), "counts": {}}
    except board.BoardError as exc:
        await message.answer(str(exc), reply_markup=menu_main())
        return
    counts = ", ".join(
        f"{v} {COUNT_WORDS.get(k, k)}" for k, v in (gone.get("counts") or {}).items()
    )
    tail = f"\nвместе с нею: {counts}" if counts else ""
    after = "\nдальше этот чат начнёт с новой области" if kind == "area" else ""
    await message.answer(
        f"🗑 удалил {KIND_WORDS[kind]} «{render.esc(str(gone['name']))}»{tail}\n"
        f"копия: {manifest['path']}{after}",
        reply_markup=menu_main(),
    )


@router.message(Command("backup"))
async def cmd_backup(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    try:
        board.require(st().conn, int(ctx.who.id), ctx.area_id, "wip.set")
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    why = (command.args or "").strip() or "из чата"
    manifest = backup.dump(st().conn, backup.BACKUP_DIR, tz=st().tz, why=why)
    stats = manifest["counts"]
    await message.answer(
        f"копия в файлах: {manifest['path']}\n"
        f"{stats['tasks']} задач, {stats['comments']} комментариев, {stats['areas']} областей"
    )


async def auto_backup(bot: Bot, state: State, ts: int) -> None:
    """Раз в сутки в своё время: копия досок в файлы; время — настройка backup_at."""
    local = datetime.fromtimestamp(ts, state.tz)
    at = backup.get_setting(state.conn, backup.BACKUP_AT, "03:30")
    today = local.strftime("%Y-%m-%d")
    if local.strftime("%H:%M") != at or backup.get_setting(state.conn, backup.BACKUP_LAST) == today:
        return
    manifest = backup.dump(state.conn, backup.BACKUP_DIR, tz=state.tz, why="по расписанию")
    backup.set_setting(state.conn, backup.BACKUP_LAST, today)
    chat = state.conn.execute("SELECT chat_id FROM chat_board LIMIT 1").fetchone()
    if chat is None or lifecycle.quiet(ts, state.tz, state.conn):
        return  # сама копия полезна и ночью, а трезвонить в чат — нечего
    try:
        await bot.send_message(int(chat["chat_id"]), f"💾 копия досок: {manifest['path']}")
    except (TelegramForbiddenError, TelegramBadRequest) as exc:
        log.info("про копию не сообщил: %s", exc)


async def send_board_pic(bot: Bot, chat_id: int, board_id: int) -> None:
    """Картинка борда в чат: колонки, плитки задач, просрочки и блокировки."""
    PIC_DIR.mkdir(parents=True, exist_ok=True)
    path = boardpic.draw_board(st().conn, board_id, PIC_DIR / f"board-{board_id}.png", st().tz, now())
    info = board.board_info(st().conn, board_id)
    caption = f"{info['area_name']} / {info['name']} — {info['open_tasks']} открытых задач"
    await bot.send_photo(chat_id, photo=FSInputFile(path), caption=caption)


@router.message(Command("pic"))
async def cmd_pic(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    ref = (command.args or "").strip()
    heat = ref.lower().startswith("heat")
    if heat:
        ref = ref[4:].strip()
    try:
        board_id = ctx.board_id if not ref else int(board.pick_board(st().conn, ctx.area_id, ref)["id"])
    except (board.BoardError, ValueError) as exc:
        await message.answer(str(exc))
        return
    if heat:
        await send_heat_pic(bot, int(message.chat.id), board_id)
        return
    await send_board_pic(bot, int(message.chat.id), board_id)


async def send_heat_pic(bot: Bot, chat_id: int, board_id: int) -> None:
    """Тепловая карта закрытых задач: 12 недель, клетка — день."""
    PIC_DIR.mkdir(parents=True, exist_ok=True)
    path = boardpic.draw_heatmap(st().conn, board_id, PIC_DIR / f"heat-{board_id}.png", st().tz, now())
    info = board.board_info(st().conn, board_id)
    await bot.send_photo(
        chat_id, photo=FSInputFile(path), caption=f"{info['name']} — heatmap за 12 недель"
    )


# --- темы и шаблон задачи ------------------------------------------


def _draft(chat_id: int) -> dict[str, Any]:
    """Черновик шаблона лежит в arg шага меню: переживает перезапуск бота."""
    row = flow_get(chat_id)
    if not row or not row["arg"]:
        return {}
    try:
        data = json.loads(str(row["arg"]))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


async def tpl_ask(message: Message, ctx: Ctx, step: str, draft: dict[str, Any]) -> None:
    """Следующий шаг шаблона: вопрос текстом или кнопки выбора."""
    chat_id = int(message.chat.id)
    st().conn.execute(
        "INSERT OR REPLACE INTO flows (chat_id, action, arg, updated_at) VALUES (?, ?, ?, ?)",
        (chat_id, "tpl:" + step, json.dumps(draft, ensure_ascii=False), now()),
    )
    if step == "title":
        await message.answer("🧩 шаблон задачи: как её назвать?")
        return
    if step == "desc":
        await message.answer(
            "опиши задачу: что сделать и как понять, что готово",
            reply_markup=_kb([[_btn("пропустить", "tpl:desc:"), _btn("✖ отмена", "tpl:no")]]),
        )
        return
    if step in ("as", "hp"):
        people = board.members(st().conn, ctx.area_id)
        chosen = {int(u) for u in draft.get("helpers", ())}
        rows = []
        for person in people[:16]:
            user_id = int(person["user_id"])
            name = render.plain(board.display_name(st().conn, user_id))
            mark = "✅ " if user_id in chosen else ""
            rows.append([_btn(f"{mark}{name}", f"tpl:{step}:{user_id}")])
        tail = [_btn("не назначать", "tpl:as:0")] if step == "as" else [_btn("✅ готово", "tpl:hp:done")]
        ask = "кто ответственный?" if step == "as" else "кто помогает? жми людей, потом «готово»"
        await message.answer(ask, reply_markup=_kb([*rows, tail]))
        return
    if step == "due":
        await message.answer(
            "срок? «15.12», «завтра 18:00», «через 3 дня»",
            reply_markup=_kb([[_btn("без срока", "tpl:due:"), _btn("✖ отмена", "tpl:no")]]),
        )
        return
    if step == "ch":
        rows = [_btn(one, f"tpl:ch:{i}") for i, one in enumerate(board.CHANNELS)]
        await message.answer(
            "куда сдавать результат?",
            reply_markup=_kb(
                [rows[i : i + 2] for i in range(0, len(rows), 2)] + [[_btn("не важно", "tpl:ch:")]]
            ),
        )
        return
    if step == "th":
        themes = board.list_themes(st().conn, ctx.area_id)
        rows = [[_btn(f"🗂 {render.plain(str(t['title']))[:30]}", f"tpl:th:{t['id']}")] for t in themes[:8]]
        rows.append([_btn("без темы", "tpl:th:0"), _btn("➕ новая тема", "tpl:thn")])
        await message.answer("в какую тему задача?", reply_markup=_kb(rows))
        return
    if step == "theme":
        await message.answer("как назвать тему?")
        return
    if step == "link":
        tasks = board.board_tasks(st().conn, ctx.board_id)
        rows = [
            [_btn(f"#{t['id']} {render.plain(str(t['title']))[:30]}", f"tpl:lk:{t['id']}")]
            for t in tasks[:14]
        ]
        rows.append([_btn("без связи", "tpl:lk:0")])
        await message.answer("связать с другой задачей этой доски?", reply_markup=_kb(rows))
        return
    if step == "ld":
        await message.answer(
            f"эта задача блокирует #{draft['link']} или ждёт её?",
            reply_markup=_kb([[_btn("блокирует её", "tpl:ld:blocks"), _btn("ждёт её", "tpl:ld:blocked_by")]]),
        )
        return
    await message.answer(
        tpl_summary(draft), reply_markup=_kb([[_btn("✅ создать", "tpl:go"), _btn("✖ отмена", "tpl:no")]])
    )


def tpl_summary(draft: dict[str, Any]) -> str:
    def show(value: Any) -> str:
        return render.esc(str(value)) if value not in (None, "") else "<i>не указан</i>"

    return "\n".join(
        [
            "<b>🧩 шаблон задачи</b>",
            f"название: {show(draft.get('title'))}",
            f"описание: {show(draft.get('desc'))}",
            f"ответственный: {show(draft.get('assignee'))}",
            f"срок: {show(draft.get('due'))}",
            f"куда сдавать: {show(draft.get('channel'))}",
            f"тема: {show(draft.get('theme'))}",
            f"помогают: {show(', '.join(draft.get('helper_names', [])) or None)}",
            f"связь: {show(draft.get('link_note'))}",
        ]
    )


async def _tpl_button(cb: CallbackQuery, bot: Bot, rest: str) -> None:
    message = cb.message
    if not isinstance(message, Message):
        await cb.answer("сообщение недоступно")
        return
    ctx = await scope(message)
    if ctx is None:
        await cb.answer("этот шаг больше не актуален")
        return
    chat_id = int(message.chat.id)
    step, _, arg = rest.partition(":")
    draft = _draft(chat_id)
    if step == "start":
        await tpl_ask(message, ctx, "title", {})
        await cb.answer()
        return
    if step == "no":
        flow_clear(chat_id)
        await message.edit_text("отменил шаблон", reply_markup=menu_main())
        await cb.answer()
        return
    if step == "desc":
        await tpl_ask(message, ctx, "as", draft)
        await cb.answer()
        return
    if step in ("as", "hp"):
        if step == "as":
            if arg and int(arg) > 0:
                draft["assignee_id"] = int(arg)
                draft["assignee"] = board.display_name(st().conn, int(arg))
            await tpl_ask(message, ctx, "due", draft)
        else:
            if arg == "done":
                await tpl_ask(message, ctx, "link", draft)
            else:
                helpers = [int(u) for u in draft.get("helpers", ())]
                if int(arg) in helpers:
                    helpers.remove(int(arg))
                else:
                    helpers.append(int(arg))
                draft["helpers"] = helpers
                draft["helper_names"] = [board.display_name(st().conn, u) for u in helpers]
                await tpl_ask(message, ctx, "hp", draft)
        await cb.answer()
        return
    if step == "due":
        await tpl_ask(message, ctx, "ch", draft)
        await cb.answer()
        return
    if step == "ch":
        draft["channel"] = (
            board.CHANNELS[int(arg)] if arg.isdigit() and int(arg) < len(board.CHANNELS) else None
        )
        await tpl_ask(message, ctx, "th", draft)
        await cb.answer()
        return
    if step in ("th", "thn"):
        if step == "thn":
            await tpl_ask(message, ctx, "theme", draft)
            await cb.answer()
            return
        if arg and int(arg) > 0:
            draft["theme_id"] = int(arg)
            draft["theme"] = str(board.theme(st().conn, int(arg))["title"])
        await tpl_ask(message, ctx, "hp", draft)
        await cb.answer()
        return
    if step == "lk":
        if arg and int(arg) > 0:
            draft["link"] = int(arg)
            await tpl_ask(message, ctx, "ld", draft)
        else:
            await tpl_ask(message, ctx, "preview", draft)
        await cb.answer()
        return
    if step == "ld":
        other = int(draft["link"])
        title = render.plain(str(board.get_task(st().conn, other)["title"]))[:40]
        draft["dir"] = arg
        draft["link_note"] = f"#{other} {title} — {'блокирует' if arg == 'blocks' else 'ждёт'}"
        await tpl_ask(message, ctx, "preview", draft)
        await cb.answer()
        return
    if step == "go":
        flow_clear(chat_id)
        try:
            with tx(st().conn):
                task = board.create_from_template(
                    st().conn,
                    board_id=ctx.board_id,
                    actor_id=int(ctx.who.id),
                    title=str(draft.get("title") or ""),
                    description=draft.get("desc"),
                    assignee_id=draft.get("assignee_id"),
                    due_at=draft.get("due_at"),
                    result_channel=draft.get("channel"),
                    theme_id=draft.get("theme_id"),
                    helpers=tuple(int(u) for u in draft.get("helpers", ())),
                    blocks=(int(draft["link"]),) if draft.get("dir") == "blocks" else (),
                    blocked_by=(int(draft["link"]),) if draft.get("dir") == "blocked_by" else (),
                )
        except (board.BoardError, ValueError) as exc:
            await message.answer(str(exc), reply_markup=menu_main())
            await cb.answer()
            return
        await message.edit_text(tpl_summary(draft))
        await send_card(bot, int(message.chat.id), int(task["id"]))
        await message.answer("готово", reply_markup=menu_main())
        await cb.answer("задача создана")
        return
    await cb.answer("не знаю такой шаг")


async def _tpl_text_step(message: Message, chat_id: int, action: str, text: str) -> None:
    """Шаг шаблона, на который человек ответил текстом."""
    if text.lower() in ("отмена", "cancel", "/cancel"):
        flow_clear(chat_id)
        await message.answer("шаблон отменён", reply_markup=menu_main())
        return
    ctx = await scope(message)
    if ctx is None:
        return
    await _tpl_text(message, ctx, action.split(":", 1)[1], text)


async def _tpl_text(message: Message, ctx: Ctx, step: str, text: str) -> None:
    """Ответ текстом на шаг шаблона."""
    chat_id = int(message.chat.id)
    draft = _draft(chat_id)
    if step == "title":
        draft["title"] = text
        await tpl_ask(message, ctx, "desc", draft)
        return
    if step == "desc":
        if text.lower() not in ("пропустить", "нет"):
            draft["desc"] = text
        await tpl_ask(message, ctx, "as", draft)
        return
    if step == "due":
        try:
            draft["due_at"] = parse_due(text, st().tz)
            draft["due"] = render.stamp(int(draft["due_at"]), st().tz) if draft["due_at"] else None
        except ValueError as exc:
            flow_set(chat_id, "")
            st().conn.execute(
                "INSERT OR REPLACE INTO flows (chat_id, action, arg, updated_at) VALUES (?, 'tpl:due', ?, ?)",
                (chat_id, json.dumps(draft, ensure_ascii=False), now()),
            )
            await message.answer(f"{exc}\nнапиши срок ещё раз или нажми «без срока»")
            return
        await tpl_ask(message, ctx, "ch", draft)
        return
    if step == "theme":
        made = board.create_theme(st().conn, area_id=ctx.area_id, actor_id=int(ctx.who.id), title=text)
        draft["theme_id"] = int(made["id"])
        draft["theme"] = str(made["title"])
        await tpl_ask(message, ctx, "hp", draft)
        return
    flow_clear(chat_id)
    await message.answer("шаблон сброшен", reply_markup=menu_main())


@router.message(Command("themes"))
async def cmd_themes(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    include_all = (command.args or "").strip().lower() in ("all", "все")
    items = board.list_themes(st().conn, ctx.area_id, None if include_all else "open")
    if not items:
        hint = "их создаёт шаблон задачи или /theme название"
        closed = "" if include_all else " · /themes all покажет и закрытые"
        await message.answer(f"тем пока нет: {hint}{closed}", reply_markup=menu_main())
        return
    lines, rows = [], []
    for item in items:
        closed = item["status"] == "closed"
        line = (
            f"{'🔒' if closed else '🗂'} <b>{render.esc(str(item['title']))}</b> #{item['id']}: "
            f"{item['open']} в работе, {item['closed']} готово"
        )
        if item.get("due_at") is not None:
            mark = "🔴" if int(item["due_at"]) < now() else "📅"
            line += f" · {mark} до {render.stamp(int(item['due_at']), st().tz, '%d.%m')}"
        lines.append(line)
        row = [
            _btn(
                "🔓 открыть" if closed else "🔒 закрыть",
                f"th:{'open' if closed else 'close'}:{item['id']}",
            )
        ]
        if int(item["open"]) + int(item["closed"]) == 0:
            row.append(_btn("🗑 удалить", f"th:del:{item['id']}"))
        rows.append(row)
    tail = [_btn("➕ новая тема", "ask:theme")]
    if not include_all:
        tail.append(_btn("🔒 и закрытые", "do:themes:all"))
    rows.append(tail)
    await message.answer("\n".join(lines), reply_markup=_kb(rows))


def _pick_theme(conn: sqlite3.Connection, area_id: int, ref: str) -> dict[str, Any]:
    """Тема области по названию или номеру — для /theme delete."""
    ref = (ref or "").strip()
    if ref.isdigit():
        row = conn.execute(
            "SELECT * FROM themes WHERE id = ? AND area_id = ?", (int(ref), area_id)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM themes WHERE area_id = ? AND lower(title) = lower(?)", (area_id, ref)
        ).fetchone()
    if row is None:
        raise board.NotFound(f"в области нет такой темы: {ref}")
    return dict(row)


@router.message(Command("theme"))
async def cmd_theme(message: Message, bot: Bot, command: CommandObject) -> None:
    """/theme название — создать тему; /theme 12 название — создать и привязать;
    /theme 12 - — снять тему с задачи; /theme 12 — список тем кнопками;
    /theme delete Название — удалить тему без задач."""
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split(None, 1)
    head = parts[0] if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    who = int(ctx.who.id)
    if head.lower() == "delete":
        try:
            found = _pick_theme(st().conn, ctx.area_id, rest)
            with tx(st().conn):
                board.delete_theme(st().conn, int(found["id"]), who)
        except board.BoardError as exc:
            await message.answer(str(exc))
            return
        await message.answer(f"тема «{render.esc(str(found['title']))}» удалена", reply_markup=menu_main())
        return
    if head.lower() == "due":
        bits = rest.split(None, 1)
        try:
            found = _pick_theme(st().conn, ctx.area_id, bits[0] if bits else "")
            when = None
            if len(bits) > 1 and bits[1].strip().lower() not in ("нет", "-"):
                when = parse_due(bits[1].strip(), st().tz)
            with tx(st().conn):
                board.set_theme_due(st().conn, int(found["id"]), who, when)
        except (board.BoardError, ValueError) as exc:
            await message.answer(str(exc))
            return
        mark = f"срок {render.stamp(when, st().tz, '%d.%m.%Y')}" if when is not None else "срок снят"
        await message.answer(f"тема «{render.esc(str(found['title']))}»: {mark}", reply_markup=menu_main())
        return
    if head.isdigit():
        task_id = int(head)
        try:
            if not rest:
                board.get_task(st().conn, task_id)
                await message.answer(
                    f"#{task_id}: в какую тему?", reply_markup=_theme_rows(ctx.area_id, task_id)
                )
                return
            with tx(st().conn):
                if rest == "-":
                    board.set_task_theme(st().conn, task_id, who, None)
                    made = None
                else:
                    made = board.create_theme(
                        st().conn, area_id=ctx.area_id, actor_id=who, title=rest
                    )
                    board.set_task_theme(st().conn, task_id, who, int(made["id"]))
        except board.BoardError as exc:
            await message.answer(str(exc))
            return
        await after_change(bot, task_id)
        if made is None:
            await message.answer(f"#{task_id}: тему снял")
        else:
            await message.answer(
                f"тема «{render.esc(str(made['title']))}» заведена и повешена на #{task_id}",
                reply_markup=menu_main(),
            )
        return
    try:
        with tx(st().conn):
            made = board.create_theme(
                st().conn, area_id=ctx.area_id, actor_id=who, title=(command.args or "").strip()
            )
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await message.answer(f"тема «{render.esc(str(made['title']))}» заведена", reply_markup=menu_main())


def _theme_rows(area_id: int, task_id: int) -> InlineKeyboardMarkup:
    """Список тем области кнопками для привязки к задаче."""
    themes = board.list_themes(st().conn, area_id)
    rows = [
        [_btn(f"🗂 {render.plain(str(t['title']))[:30]}", f"ths:{task_id}:{t['id']}")] for t in themes[:8]
    ]
    rows.append([_btn("➕ новая тема", f"thn:{task_id}"), _btn("✖ снять тему", f"thx:{task_id}")])
    return _kb(rows)


async def _theme_task_button(
    cb: CallbackQuery, bot: Bot, head: str, rest: str, ctx: Ctx, chat_id: int
) -> None:
    """Кнопка темы на карточке задачи: выбрать тему, завести новую или снять."""
    task_id, _, tail = rest.partition(":")
    task_id = int(task_id or "0")
    who = int(ctx.who.id)
    if head == "thb":
        await bot.send_message(
            chat_id, f"#{task_id}: в какую тему?", reply_markup=_theme_rows(ctx.area_id, task_id)
        )
        await cb.answer()
        return
    if head == "thn":
        flow_set(chat_id, f"thnew:{task_id}")
        await bot.send_message(chat_id, f"как назвать тему для #{task_id}? или «отмена»")
        await cb.answer("ждём название темы")
        return
    if head == "thx":
        if board.get_task(st().conn, task_id)["theme_id"] is None:
            await cb.answer(f"у задачи #{task_id} темы нет", show_alert=True)
            return
        try:
            with tx(st().conn):
                board.set_task_theme(st().conn, task_id, who, None)
        except board.BoardError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        await after_change(bot, task_id)
        await cb.answer(f"#{task_id}: тему снял")
        return
    theme_id = int(tail or "0")
    try:
        with tx(st().conn):
            board.set_task_theme(st().conn, task_id, who, theme_id)
    except board.BoardError as exc:
        await cb.answer(str(exc), show_alert=True)
        return
    await after_change(bot, task_id)
    name = str(board.theme(st().conn, theme_id)["title"])
    await cb.answer(f"#{task_id} → тема «{name[:30]}»")


async def _theme_new_text(message: Message, bot: Bot, chat_id: int, action: str, text: str) -> None:
    """Ответ на вопрос «как назвать тему» для задачи: создать тему и привязать."""
    task_id = int(action.split(":", 1)[1])
    if text.lower() in ("отмена", "cancel", "/cancel"):
        flow_clear(chat_id)
        await message.answer("отменил", reply_markup=menu_main())
        return
    ctx = await scope(message)
    if ctx is None:
        flow_clear(chat_id)
        return
    try:
        with tx(st().conn):
            made = board.create_theme(st().conn, area_id=ctx.area_id, actor_id=int(ctx.who.id), title=text)
            board.set_task_theme(st().conn, task_id, int(ctx.who.id), int(made["id"]))
    except board.BoardError as exc:
        await message.answer(f"{exc}\nнапиши название ещё раз или «отмена»")
        return
    flow_clear(chat_id)
    await after_change(bot, task_id)
    await message.answer(f"тема «{render.esc(str(made['title']))}» создана, задача #{task_id} теперь в теме")


async def _theme_button(cb: CallbackQuery, bot: Bot, head: str, rest: str, ctx: Ctx) -> None:
    """Кнопки тем: закрыть/открыть из списка и ответы на вопрос о закрытой теме."""
    action, _, raw = rest.partition(":")
    theme_id = int(raw or "0")
    who = int(ctx.who.id)
    message = cb.message
    if theme_id <= 0:
        await cb.answer("нет такой темы")
        return
    if head == "th":
        if action == "del":
            try:
                with tx(st().conn):
                    item = board.delete_theme(st().conn, theme_id, who)
            except board.BoardError as exc:
                await cb.answer(str(exc), show_alert=True)
                return
            await cb.answer(f"тема «{str(item['title'])[:30]}» удалена")
            return
        try:
            with tx(st().conn):
                item = (
                    board.close_theme(st().conn, theme_id, who)
                    if action == "close"
                    else board.reopen_theme(st().conn, theme_id, who)
                )
        except board.BoardError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        mark = "🔒" if item["status"] == "closed" else "🗂"
        await cb.answer(f"{mark} тема «{str(item['title'])[:30]}» — {item['status']}")
        return
    if action == "close":
        try:
            with tx(st().conn):
                item = board.close_theme(st().conn, theme_id, who)
        except board.BoardError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        if isinstance(message, Message):
            await message.edit_text(f"🔒 тема «{render.esc(str(item['title']))}» закрыта")
        await cb.answer("тему закрыл")
        return
    if action == "new":
        item = board.theme(st().conn, theme_id)
        if isinstance(message, Message):
            await message.edit_text(f"🗂 тема «{render.esc(str(item['title']))}» — новая задача")
            await tpl_ask(message, ctx, "title", {"theme_id": theme_id, "theme": str(item["title"])})
        await cb.answer()
        return
    await cb.answer("ок, спрошу позже")


async def ask_finished_themes(bot: Bot, area_id: int | None = None) -> None:
    """Все задачи темы закрыты: бот спрашивает, закрыть тему или завести новую задачу."""
    for item in board.themes_finished(st().conn):
        if area_id is not None and int(item["area_id"]) != int(area_id):
            continue
        row = (
            st()
            .conn.execute(
                "SELECT cb.chat_id FROM chat_board cb JOIN boards b ON b.id = cb.board_id "
                "WHERE b.area_id = ? LIMIT 1",
                (int(item["area_id"]),),
            )
            .fetchone()
        )
        if row is None:
            continue
        chat_id = int(row["chat_id"])
        text = (
            f"🗂 тема <b>{render.esc(str(item['title']))}</b>: все {item['closed']} задач закрыты.\n"
            "закрыть её или добавить новую?"
        )
        keys = _kb(
            [
                [
                    _btn("🔒 закрыть тему", f"thq:close:{item['id']}"),
                    _btn("✏️ новую задачу в тему", f"thq:new:{item['id']}"),
                ],
                [_btn("⏰ спросить позже", f"thq:later:{item['id']}")],
            ]
        )
        try:
            await bot.send_message(int(chat_id), text, reply_markup=keys)
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            log.info("вопрос про тему %s не дошёл: %s", item["id"], exc)
        board.mark_theme_asked(st().conn, int(item["id"]))


HANDLERS: dict[str, Callable[..., Any]] = {
    "add": cmd_add,
    "backup": cmd_backup,
    "theme": cmd_theme,
    "themes": cmd_themes,
    "pic": cmd_pic,
    "show": cmd_show,
    "pin": cmd_pin,
    "next": cmd_next,
    "mine": cmd_mine,
    "find": cmd_find,
    "stale": cmd_stale,
    "move": cmd_move,
    "prio": cmd_prio,
    "due": cmd_due,
    "assign": cmd_assign,
    "helper": cmd_helper,
    "sub": cmd_sub,
    "back": cmd_back,
    "ask": cmd_ask,
    "block": cmd_block,
    "unblock": cmd_unblock,
    "depends": cmd_depends,
    "note": cmd_note,
    "edit": cmd_edit,
    "desc": cmd_desc,
    "watch": cmd_watch,
    "check": cmd_check,
    "label": cmd_label,
    "labels": cmd_labels,
    "limit": cmd_limit,
    "undo": cmd_undo,
    "archive": cmd_archive,
    "repeat": cmd_repeat,
    "review": cmd_review,
    "est": cmd_est,
    "spent": cmd_spent,
    "away": cmd_away,
    "give": cmd_give,
    "bulk": cmd_bulk,
    "type": cmd_type,
    "tpl": cmd_tpl,
    "flow": cmd_flow,
    "hook": cmd_hook,
    "apikey": cmd_apikey,
    "view": cmd_view,
    "views": cmd_views,
    "export": cmd_export,
    "del": cmd_del,
    "web": cmd_web,
    "import": cmd_import,
    "digest": cmd_digest,
    "quiet": cmd_quiet,
    "focus": cmd_focus,
    "plan": cmd_plan,
    "baseline": cmd_baseline,
    "load": cmd_load,
    "calendar": cmd_calendar,
    "notify": cmd_notify,
    "usage": cmd_usage,
    "area": cmd_area,
    "team": cmd_team,
    "board": cmd_board,
    "people": cmd_people,
    "role": cmd_role,
    "invite": cmd_invite,
    "history": cmd_history,
    "ocr": cmd_ocr,
    "ocr_apply": cmd_ocr_apply,
    "id": cmd_id,
    "link": cmd_link,
    "share": cmd_share,
    "menu": cmd_menu,
    "help": cmd_help,
}
