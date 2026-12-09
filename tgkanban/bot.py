# Тексты обращаются к человеку по-русски и попутно называют команды латиницей:
# для линтера такие строки «смешанные», но именно так они и звучат.
"""Слой мессенджера: команды, кнопки, карточки, закреплённые ленты, напоминания."""

from __future__ import annotations

import asyncio
import csv
import inspect
import io
import json
import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    User,
)

from . import board, render, tgnet
from .db import now, tx
from .times import get_tz, parse_due

log = logging.getLogger("tgkanban")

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
    BotCommand(command="people", description="кто в области и с какой ролью"),
    BotCommand(command="board", description="доски области: создать, перевести чат"),
    BotCommand(command="share", description="задача в личку: /share 12 @anna"),
    BotCommand(command="menu", description="меню со всеми действиями"),
    BotCommand(command="link", description="ссылка на задачу"),
    BotCommand(command="help", description="справка"),
]
ROLE_TO_KEY = {label: key for key, label in board.ROLE_LABEL.items() if key != "guest"}
DIGEST_AT = "digest_time"
DIGEST_LAST = "digest_last"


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
            InlineKeyboardButton(text="⏰ завтра", callback_data=f"du:{t['id']}:завтра"),
            InlineKeyboardButton(text="🔗 ссылка", callback_data=f"lk:{t['id']}"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="⬆", callback_data=f"ro:{t['id']}:-1"),
            InlineKeyboardButton(text="⬇", callback_data=f"ro:{t['id']}:1"),
            InlineKeyboardButton(text="🏷 ярлык", callback_data=f"lb:{t['id']}"),
            InlineKeyboardButton(text="🗑", callback_data=f"rm:{t['id']}"),
        ]
    )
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
    )


async def send_link(bot: Bot, chat_id: int, task_id: int) -> None:
    """Ссылка на задачу отдельным сообщением — её удобно переслать сотруднику."""
    t = board.get_task(st().conn, task_id)
    title = render.esc(str(t["title"]))
    link = task_link(task_id)
    text = f'<a href="{link}">#{task_id}</a> {title}'
    await bot.send_message(chat_id, text)


def feed_view(column: dict[str, Any]) -> str:
    conn = st().conn
    tasks = board.column_tasks(conn, int(column["id"]))
    names: dict[int, str] = {}
    for t in tasks:
        if t["assignee_id"] is not None:
            names[int(t["assignee_id"])] = board.display_name(conn, int(t["assignee_id"]))
    return render.feed_text(column, tasks, names, st().tz, now())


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
        column = board.column(st().conn, int(row["column_id"]))
        try:
            await bot.edit_message_text(
                text=feed_view(column), chat_id=int(row["chat_id"]), message_id=int(row["message_id"])
            )
        except TelegramBadRequest as exc:
            if "not modified" not in str(exc):
                dead.append(int(row["id"]))
    for feed_id in dead:
        st().conn.execute("DELETE FROM feeds WHERE id = ?", (feed_id,))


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


async def send_card(bot: Bot, chat_id: int, task_id: int) -> None:
    t = board.get_task(st().conn, task_id)
    try:
        sent = await bot.send_message(chat_id, text=card_view(t), reply_markup=keyboard(t))
    except TelegramBadRequest as exc:
        log.warning("карточка %s не отправлена: %s", task_id, exc)
        return
    st().conn.execute(
        "INSERT OR REPLACE INTO cards (task_id, chat_id, message_id) VALUES (?, ?, ?)",
        (task_id, chat_id, int(sent.message_id)),
    )


# --- общий вход в команду --------------------------------------------


async def _scope(chat: Chat, who: User) -> Ctx | None:
    """Кто пишет, куда его это приводит, и надо ли впускать его в область."""
    with tx(st().conn):
        board.ensure_user(st().conn, int(who.id), who.username, who.full_name)
        title = chat.title or f"личный чат {who.id}"
        area_id, board_id, created = board.ensure_board_for_chat(st().conn, int(chat.id), title, int(who.id))
        # В групповом чате участник = человек, который в нём пишет: роль поднимут отдельно.
        joined = False
        if not created and str(chat.type) != "private":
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
    ctx = await scope(message)
    if ctx is None:
        return
    payload = (command.args or "").strip()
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
async def cmd_help(message: Message) -> None:
    await message.answer(render.help_text(), reply_markup=menu_main())


@router.message(Command("menu"))
async def cmd_menu(message: Message) -> None:
    if await scope(message) is None:
        return
    await message.answer("что делаем?", reply_markup=menu_main())


@router.message(Command("add"))
async def cmd_add(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    if ctx.created:
        await message.answer("здесь появилась своя область и доска; пригласи людей через /invite")
    parsed = parse_add(command.args or "")
    if not parsed["title"]:
        await message.answer("нужен текст задачи: /add починить экспорт")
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
    try:
        column = board.pick_column(st().conn, ctx.board_id, (command.args or "").strip() or "queue")
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await message.answer(feed_view(column))


@router.message(Command("pin"))
async def cmd_pin(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    try:
        column = board.pick_column(st().conn, ctx.board_id, (command.args or "").strip() or "queue")
        sent = await bot.send_message(int(message.chat.id), text=feed_view(column))
        await bot.pin_chat_message(int(message.chat.id), int(sent.message_id), disable_notification=True)
    except (board.BoardError, TelegramBadRequest) as exc:
        await message.answer(str(exc))
        return
    st().conn.execute(
        "INSERT INTO feeds (board_id, chat_id, message_id, column_id) VALUES (?, ?, ?, ?)",
        (ctx.board_id, int(message.chat.id), int(sent.message_id), int(column["id"])),
    )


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
    await mutate(
        message, bot, lambda: board.assign(st().conn, task_id, who, int(person["tg_user_id"])), task_id
    )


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
        await message.answer("/depends 12 8 — задача 12 ждёт, пока закроется 8")
        return
    task_id, blocker, who = _id_of(parts[0]), int(parts[1]), int(ctx.who.id)
    try:
        with tx(st().conn):
            board.depend(st().conn, task_id, blocker, who)
    except (board.BoardError, ValueError) as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, task_id)
    await push_card(bot, blocker)


@router.message(Command("note"))
async def cmd_note(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    args = (command.args or "").split(None, 1)
    if len(args) < 2:
        await message.answer("/note 12 что выяснилось")
        return
    task_id, who = _id_of(args[0]), int(ctx.who.id)
    try:
        with tx(st().conn):
            board.add_note(st().conn, task_id, who, args[1])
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
        await message.answer("/check 12 add проверить на трёх машинах · /check 12 2")
        return
    task_id = _id_of(parts[0])
    try:
        with tx(st().conn):
            if parts[1].lower() == "add":
                board.add_check(st().conn, task_id, parts[2] if len(parts) > 2 else "?")
            else:
                board.toggle_check(st().conn, task_id, int(parts[1]))
    except (board.BoardError, ValueError) as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, task_id)


@router.message(Command("label"))
async def cmd_label(message: Message, bot: Bot, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split()
    if len(parts) < 2:
        await message.answer("/label 12 hotfix · /label 12 -hotfix")
        return
    task_id, name, who = _id_of(parts[0]), parts[1], int(ctx.who.id)
    try:
        with tx(st().conn):
            if name.startswith("-"):
                board.remove_label(st().conn, task_id, name[1:])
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
async def cmd_undo(message: Message, bot: Bot) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    try:
        with tx(st().conn):
            note = board.undo_last(st().conn, int(ctx.who.id))
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await message.answer(note)
    await push_feeds(bot, ctx.board_id)


@router.message(Command("export"))
async def cmd_export(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    rows = board.export_rows(st().conn, ctx.board_id)
    fields = ("id", "title", "column", "priority", "assignee", "labels", "due_at", "created_at", "closed_at")
    if (command.args or "").strip().lower() == "json":
        data = json.dumps(rows, ensure_ascii=False, indent=1, default=str).encode("utf-8")
        name = "tasks.json"
    else:
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(fields), delimiter=";", lineterminator="\r\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key) for key in fields})
        data, name = buf.getvalue().encode("utf-8-sig"), "tasks.csv"
    await message.answer_document(BufferedInputFile(data, filename=name), caption=f"задач: {len(rows)}")


@router.message(Command("digest"))
async def cmd_digest(message: Message) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    current = board.board_for_chat(st().conn, int(message.chat.id)) or {}
    summary = board.digest(st().conn, ctx.board_id, now())
    area = board.area(st().conn, ctx.area_id)
    text = render.digest_text(str(area["name"]), str(current.get("name", "")), summary, st().tz, now())
    await message.answer(text)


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
        elif action == "archive":
            with tx(st().conn):
                board.require(st().conn, who, ctx.area_id, "area.archive")
                st().conn.execute("UPDATE areas SET archived = 1 WHERE id = ?", (ctx.area_id,))
            await message.answer("область в архиве")
        else:
            rows = board.list_areas(st().conn, who)
            if not rows:
                await message.answer("ты пока ни в одной области")
                return
            lines = [f"#{a['id']} {render.esc(a['name'])} ({render.esc(a['slug'])})" for a in rows]
            await message.answer("\n".join(lines))
    except board.BoardError as exc:
        await message.answer(str(exc))


@router.message(Command("team"))
async def cmd_team(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split(None, 1)
    who = int(ctx.who.id)
    try:
        if parts and parts[0].lower() == "create" and len(parts) > 1:
            with tx(st().conn):
                team = board.create_team(st().conn, ctx.area_id, parts[1], who)
            hint = f"команда «{team['name']}» создана; зови: /invite @user участник {team['name']}"
            await message.answer(hint)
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
        await message.answer("\n".join(lines))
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
async def cmd_people(message: Message) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    rows = board.members(st().conn, ctx.area_id)
    if not rows:
        await message.answer("в области никого")
        return
    lines = []
    for person in rows:
        role = board.ROLE_LABEL.get(str(person["role"]), "гость")
        name = board.display_name(st().conn, int(person["user_id"]))
        teams = ", ".join(person["teams"]) if person["teams"] else ""
        lines.append(f"{render.esc(name)} — {role}" + (f" · {render.esc(teams)}" if teams else ""))
    await message.answer("<b>состав области</b>\n" + "\n".join(lines))


@router.message(Command("role"))
async def cmd_role(message: Message, command: CommandObject) -> None:
    ctx = await scope(message)
    if ctx is None:
        return
    parts = (command.args or "").split()
    if len(parts) < 3 or parts[0].lower() != "set":
        await message.answer("/role set @bob руководитель")
        return
    person = board.user_by_username(st().conn, parts[1].lstrip("@"))
    if person is None:
        await message.answer(f"не знаю {parts[1]}")
        return
    role = ROLE_TO_KEY.get(parts[2].lower())
    if role is None:
        await message.answer("роли: наблюдатель, участник, руководитель, админ")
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


@router.message(F.content_type.in_({"photo", "document", "video", "voice", "audio", "video_note"}))
async def on_media(message: Message, bot: Bot) -> None:
    caption = message.caption or ""
    if not caption.startswith("/attach"):
        return
    ctx = await scope(message)
    if ctx is None:
        return
    task_id = _id_of(caption.split(None, 1)[1] if " " in caption else "")
    file_id = ""
    if message.photo:
        file_id = message.photo[-1].file_id
    elif message.document:
        file_id = message.document.file_id
    parts = caption.split(None, 2)
    note = parts[2] if len(parts) > 2 else None
    try:
        with tx(st().conn):
            kind = str(message.content_type)
            board.add_attachment(st().conn, task_id, int(ctx.who.id), file_id, kind, note)
    except board.BoardError as exc:
        await message.answer(str(exc))
        return
    await after_change(bot, task_id)


@router.message(F.reply_to_message)
async def on_reply(message: Message, bot: Bot) -> None:
    """Ответ на карточку = комментарий к задаче, без всякой команды."""
    reply = message.reply_to_message
    if reply is None or not message.text:
        return
    row = (
        st()
        .conn.execute(
            "SELECT task_id FROM cards WHERE chat_id = ? AND message_id = ?",
            (int(message.chat.id), int(reply.message_id)),
        )
        .fetchone()
    )
    if row is None:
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
        if head == "lk":
            await send_link(bot, chat_id, int(rest))
            await cb.answer("ссылка в чате — перешли её коллеге")
            return
        if head in ("ok", "no"):
            await _resolve_invite(cb, bot, int(rest), head == "ok")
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
            title = board.delete_task(st().conn, task_id, who)
            await push_feeds(bot, ctx.board_id)
            await cb.answer(f"удалено: {title[:40]}")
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
    for task, kind in board.due_reminders(state.conn, ts):
        due_at = render.stamp(int(task["due_at"]), state.tz)
        text = f"⏰ #{task['id']} {render.esc(task['title'])} · срок {due_at}"
        target = int(task["assignee_id"] or 0) or chat_of_board(state.conn, int(task["board_id"]))
        try:
            if target:
                await bot.send_message(target, text)
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            log.info("напоминание %s не дошло: %s", task["id"], exc)
        board.mark_reminder(state.conn, int(task["id"]), kind, ts)
    await send_digests(bot, state, ts)


async def send_digests(bot: Bot, state: State, ts: int) -> None:
    """Сводка по расписанию каждого борда; отметка живёт в настройках борда."""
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
    worker: asyncio.Task[None] | None = None
    try:
        me = await bot.get_me()
        state.bot_username = str(me.username or "")
        log.info("вошёл как @%s", me.username)
        await bot.set_my_commands(MY_COMMANDS)
        if not ticker:
            await tick(bot, state)
            return 0
        worker = asyncio.create_task(_loop(bot, state))
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        if worker is not None:
            worker.cancel()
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
    "label": ("ярлык: номер и имя, например «12 hotfix»", "label", ""),
    "check": ("пункт чек-листа: номер и текст, например «12 проверить на трёх машинах»", "check", "add"),
    "limit": ("лимит колонки: колонка и число, например «doing 3»", "limit", ""),
    "pin": ("какую колонку закрепить: очередь, в работе, ревью", "pin", ""),
    "invite": ("кого зовём? напиши @username — роль выдам следующим шагом", "invite", ""),
    "role": ("кому и какую роль: например «set @anna руководитель»", "role", ""),
    "team": ("как назвать команду?", "team", "create"),
    "area": ("как назвать проектную область?", "area", "create"),
    "board": ("как назвать доску?", "board", "create"),
    "use": ("на какую доску перевести этот чат? список — кнопкой «доски области»", "board", "use"),
}


def flow_set(chat_id: int, action: str) -> None:
    """Меню задало вопрос — ждём ответ текстом от этого чата."""
    st().conn.execute(
        "INSERT OR REPLACE INTO flows (chat_id, action, arg, updated_at) VALUES (?, ?, '', ?)",
        (chat_id, action, now()),
    )


def flow_get(chat_id: int) -> sqlite3.Row | None:
    return st().conn.execute("SELECT * FROM flows WHERE chat_id = ?", (chat_id,)).fetchone()


def flow_clear(chat_id: int) -> None:
    st().conn.execute("DELETE FROM flows WHERE chat_id = ?", (chat_id,))


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def menu_main() -> InlineKeyboardMarkup:
    return _kb(
        [
            [_btn("✏️ новая задача", "ask:new"), _btn("🎯 взять из очереди", "do:next")],
            [_btn("📋 очередь", "do:show:queue"), _btn("👤 мои задачи", "do:mine")],
            [_btn("🔎 поиск", "ask:find"), _btn("⏰ застрявшие", "do:stale:5")],
            [_btn("👥 люди и роли", "mn:people"), _btn("🗂 доски и области", "mn:boards")],
            [_btn("📊 сводка", "do:digest"), _btn("📤 выгрузить", "do:export:csv")],
            [_btn("↩️ отменить шаг", "do:undo"), _btn("❓ справка", "mn:help")],
        ]
    )


def menu_people() -> InlineKeyboardMarkup:
    return _kb(
        [
            [_btn("➕ позвать человека", "ask:invite"), _btn("👥 состав области", "do:people")],
            [_btn("🎭 выдать роль", "ask:role"), _btn("🏷 создать команду", "ask:team")],
            [_btn("⬅ назад", "mn:root")],
        ]
    )


def menu_boards() -> InlineKeyboardMarkup:
    return _kb(
        [
            [_btn("🆕 доска в области", "ask:board"), _btn("🔗 перевести чат на доску", "ask:use")],
            [_btn("🗂 доски области", "do:board:list"), _btn("📌 закрепить колонку", "ask:pin")],
            [_btn("🏗 создать область", "ask:area"), _btn("📄 мои области", "do:area:list")],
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
        if rest == "people":
            await message.edit_text("люди и роли", reply_markup=menu_people())
        elif rest == "boards":
            await message.edit_text("доски и области", reply_markup=menu_boards())
        elif rest == "help":
            await message.edit_text(render.help_text(), reply_markup=menu_main())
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
    row = flow_get(chat_id)
    if row is None:
        await message.answer("меню: /menu", reply_markup=menu_main())
        return
    prompt = ASKS.get(str(row["action"]))
    flow_clear(chat_id)
    text = (message.text or "").strip()
    if prompt is None or text.lower() in ("отмена", "cancel", "/cancel"):
        await message.answer("отменил", reply_markup=menu_main())
        return
    _, name, prefix = prompt
    await run_command(message, bot, name, f"{prefix} {text}".strip())
    await message.answer("готово", reply_markup=menu_main())


@router.message(Command("board"))
async def cmd_board(message: Message, command: CommandObject) -> None:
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
            with tx(st().conn):
                picked = board.pick_board(st().conn, ctx.area_id, parts[1])
                board.rebind_chat(st().conn, int(message.chat.id), int(picked["id"]), who)
            await message.answer(
                f"этот чат ведёт доску «{render.esc(str(picked['name']))}»; закрепим заново: /pin очередь",
                reply_markup=menu_main(),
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
        lines.append(f"<b>{render.esc(str(item['name']))}</b>: {item['open_tasks']} открытых{bound}")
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


HANDLERS: dict[str, Callable[..., Any]] = {
    "add": cmd_add,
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
    "block": cmd_block,
    "unblock": cmd_unblock,
    "depends": cmd_depends,
    "note": cmd_note,
    "check": cmd_check,
    "label": cmd_label,
    "limit": cmd_limit,
    "undo": cmd_undo,
    "export": cmd_export,
    "digest": cmd_digest,
    "area": cmd_area,
    "team": cmd_team,
    "board": cmd_board,
    "people": cmd_people,
    "role": cmd_role,
    "invite": cmd_invite,
    "history": cmd_history,
    "id": cmd_id,
    "link": cmd_link,
    "share": cmd_share,
    "menu": cmd_menu,
    "help": cmd_help,
}
