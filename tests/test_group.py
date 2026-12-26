# Групповой сценарий целиком: бот в чате с несколькими людьми — область из чата,
# команда из всех участников, общая доска, задачи и статусы из чата, напоминания по срокам.
# Сеть не нужна: бот настоящий, сессия записывает вызовы API (как в test_bot.py).
# pyright: reportOptionalSubscript=false
from __future__ import annotations

import sqlite3
from collections.abc import AsyncGenerator
from typing import Any

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.filters import CommandObject
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, Message, User

from tgkanban import board
from tgkanban import bot as layer
from tgkanban.db import connect, migrate, now

CHAT_ID = -100044
CHAT = Chat.model_construct(id=CHAT_ID, type="supergroup", title="Проект Альфа")
PEOPLE = {1: ("ann", "Анна Петрова"), 2: ("ivan", "Иван Сидоров"), 3: ("petr", "Пётр Смирнов")}


class SpySession(BaseSession):
    """Сессия, которая ничего не отправляет, но запоминает методы API."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[Any] = []

    async def make_request(self, bot: Bot, method: Any, timeout: int | None = None) -> Any:
        self.calls.append(method)
        if isinstance(method, SendMessage):
            return Message.model_construct(
                message_id=len(self.calls), date=None, chat=CHAT, from_user=None, text=method.text
            )
        return True

    async def stream_content(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        yield b""

    async def close(self) -> None:
        return None


def fresh() -> tuple[sqlite3.Connection, Bot, SpySession]:
    conn = connect(":memory:")
    migrate(conn)
    layer.configure(conn, "Europe/Moscow")
    session = SpySession()
    return conn, Bot("123456:TEST", session=session), session


def msg(bot: Bot, text: str, user_id: int = 1) -> Message:
    username, full_name = PEOPLE[user_id]
    return Message.model_construct(
        message_id=7,
        date=None,
        chat=CHAT,
        from_user=User.model_construct(id=user_id, username=username, full_name=full_name),
        text=text,
    ).as_(bot)


def callback(bot: Bot, data: str, user_id: int = 1) -> CallbackQuery:
    username, full_name = PEOPLE[user_id]
    return CallbackQuery.model_construct(
        id="q1",
        data=data,
        from_user=User.model_construct(id=user_id, username=username, full_name=full_name),
        message=msg(bot, "карточка", user_id),
    ).as_(bot)


def args(text: str) -> CommandObject:
    return CommandObject(command="x", args=text)


def sent_messages(session: SpySession) -> list[SendMessage]:
    return [m for m in session.calls if isinstance(m, SendMessage)]


def sent_texts(session: SpySession) -> list[str]:
    return [str(m.text) for m in sent_messages(session)]


def area_id_of(conn: sqlite3.Connection) -> int:
    return int(board.board_for_chat(conn, CHAT_ID)["area_id"])


def task_id_by_title(conn: sqlite3.Connection, title: str) -> int:
    row = conn.execute("SELECT id FROM tasks WHERE title = ?", (title,)).fetchone()
    assert row is not None
    return int(row["id"])


async def three_people_posted(conn: sqlite3.Connection, bot: Bot) -> int:
    """Три человека пишут в группу: у кого-то область уже есть, остальные — участники."""
    await layer.cmd_add(msg(bot, "/add", 1), bot, args("первая задача"))
    await layer.cmd_add(msg(bot, "/add", 2), bot, args("вторая задача"))
    await layer.cmd_add(msg(bot, "/add", 3), bot, args("третья задача"))
    return area_id_of(conn)


async def test_group_area_created_and_members_autojoin():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add", 1), bot, args("первая задача"))
    areas = board.list_areas(conn, 1)
    assert len(areas) == 1
    assert areas[0]["name"] == "Проект Альфа"
    assert any("область" in t for t in sent_texts(session))
    await layer.cmd_add(msg(bot, "/add", 2), bot, args("вторая задача"))
    await layer.cmd_add(msg(bot, "/add", 3), bot, args("третья задача"))
    area_id = area_id_of(conn)
    assert board.role_of(conn, 1, area_id) == "owner"
    assert board.role_of(conn, 2, area_id) == "member"
    assert board.role_of(conn, 3, area_id) == "member"


async def test_team_create_all_adds_everyone_from_chat():
    conn, bot, session = fresh()
    area_id = await three_people_posted(conn, bot)
    # хвостовое слово «все» — ключ, в название не входит
    await layer.cmd_team(msg(bot, "/team", 1), args("create Команда всех"))
    teams = board.list_teams(conn, area_id)
    assert len(teams) == 1
    assert teams[0]["name"] == "Команда"
    assert {int(m["user_id"]) for m in teams[0]["members"]} == {1, 2, 3}
    assert any("Команда" in t and "3" in t for t in sent_texts(session))
    # состав виден в списке команд
    before = len(sent_texts(session))
    await layer.cmd_team(msg(bot, "/team", 2), args(""))
    listing = sent_texts(session)[before]
    assert "Команда" in listing
    assert "@ivan" in listing
    assert "@petr" in listing
    # у участника нет права создавать команды — но чужая команда не мешает
    before = len(sent_texts(session))
    await layer.cmd_team(msg(bot, "/team", 2), args("create нельзя"))
    assert len(board.list_teams(conn, area_id)) == 1
    assert any("не позволяет" in t for t in sent_texts(session)[before:])


async def test_team_all_flag_is_optional_and_name_kept():
    conn, bot, _ = fresh()
    area_id = await three_people_posted(conn, bot)
    await layer.cmd_team(msg(bot, "/team", 1), args("create Бэкенд"))
    teams = board.list_teams(conn, area_id)
    assert teams[0]["name"] == "Бэкенд"
    assert teams[0]["members"] == []


async def test_shared_board_switch_and_tasks_from_chat():
    conn, bot, _ = fresh()
    await three_people_posted(conn, bot)
    old_board = int(board.board_for_chat(conn, CHAT_ID)["id"])
    await layer.cmd_board(msg(bot, "/board", 1), bot, args("create Общая"))
    await layer.cmd_board(msg(bot, "/board", 1), bot, args("use Общая"))
    current = board.board_for_chat(conn, CHAT_ID)
    assert current["name"] == "Общая"
    assert int(current["id"]) != old_board
    await layer.cmd_add(msg(bot, "/add", 2), bot, args("задача в общей @petr срок завтра"))
    task = board.get_task(conn, task_id_by_title(conn, "задача в общей"))
    assert int(task["board_id"]) == int(current["id"])
    assert int(task["assignee_id"]) == 3
    assert task["due_at"] is not None
    # старая доска остаётся на месте со своими задачами
    old = board.get_task(conn, task_id_by_title(conn, "первая задача"))
    assert int(old["board_id"]) == old_board


async def test_kanban_and_task_state_from_chat():
    conn, bot, session = fresh()
    await three_people_posted(conn, bot)
    task_id = task_id_by_title(conn, "вторая задача")
    await layer.cmd_assign(msg(bot, "/assign", 1), bot, args(f"{task_id} @ivan"))
    assert int(board.get_task(conn, task_id)["assignee_id"]) == 2
    # лента колонки
    await layer.cmd_show(msg(bot, "/show", 2), args(""))
    assert any("вторая задача" in t for t in sent_texts(session))
    # закреплённая лента
    await layer.cmd_pin(msg(bot, "/pin", 2), bot, args("очередь"))
    feeds = conn.execute("SELECT * FROM feeds WHERE chat_id = ?", (CHAT_ID,)).fetchall()
    assert len(feeds) == 1
    assert any("закрепил" in t for t in sent_texts(session))
    # состояние конкретной задачи — карточка
    before = len(sent_texts(session))
    await layer.cmd_id(msg(bot, "/id", 2), bot, args(str(task_id)))
    assert any("вторая задача" in t for t in sent_texts(session)[before:])
    # свои задачи и поиск
    await layer.cmd_mine(msg(bot, "/mine", 2))
    assert any("на тебе" in t and "вторая задача" in t for t in sent_texts(session))
    await layer.cmd_find(msg(bot, "/find", 3), args("вторая"))
    assert any("#" in t and "вторая задача" in t for t in sent_texts(session))
    # сводка
    before = len(sent_texts(session))
    await layer.cmd_digest(msg(bot, "/digest", 1))
    assert len(sent_texts(session)) > before


async def test_due_reminder_reaches_assignee_once(monkeypatch):
    monkeypatch.setattr(layer.lifecycle, "quiet", lambda ts, tz: False)  # рабочее окно
    conn, bot, session = fresh()
    await three_people_posted(conn, bot)
    task_id = task_id_by_title(conn, "вторая задача")
    conn.execute(
        "UPDATE tasks SET assignee_id = 2, due_at = ? WHERE id = ?", (now() + 23 * 3600, task_id)
    )
    state = layer.st()

    def reminders_to(user_id: int) -> list[SendMessage]:
        return [
            m
            for m in sent_messages(session)
            if int(m.chat_id or 0) == user_id
            and str(m.text).startswith("⏰")
            and "вторая задача" in str(m.text)
        ]

    await layer.tick(bot, state)
    hits = reminders_to(2)
    assert len(hits) == 1
    assert "срок" in str(hits[0].text)
    # повторный проход — без дубля
    await layer.tick(bot, state)
    assert len(reminders_to(2)) == 1


async def test_late_reminder_goes_to_chat_at_most_once_a_day(monkeypatch):
    monkeypatch.setattr(layer.lifecycle, "quiet", lambda ts, tz: False)  # рабочее окно
    conn, bot, session = fresh()
    await three_people_posted(conn, bot)
    task_id = task_id_by_title(conn, "вторая задача")
    conn.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (now() - 3600, task_id))
    state = layer.st()

    def reminders_to_chat() -> list[SendMessage]:
        return [
            m
            for m in sent_messages(session)
            if int(m.chat_id or 0) == CHAT_ID
            and str(m.text).startswith("⏰")
            and "вторая задача" in str(m.text)
        ]

    await layer.tick(bot, state)
    # исполнителя нет — напоминание приходит в чат
    assert len(reminders_to_chat()) == 1
    # просроченную напоминают не чаще раза в сутки
    await layer.tick(bot, state)
    assert len(reminders_to_chat()) == 1


async def test_menu_team_for_everyone_button():
    conn, bot, session = fresh()
    area_id = await three_people_posted(conn, bot)
    await layer.on_callback(callback(bot, "ask:teamall", 1), bot)
    assert any("как назвать команду" in t for t in sent_texts(session))
    await layer.on_text(msg(bot, "Команда всех", 1), bot)
    teams = board.list_teams(conn, area_id)
    assert len(teams) == 1
    assert teams[0]["name"] == "Команда всех"
    assert {int(m["user_id"]) for m in teams[0]["members"]} == {1, 2, 3}