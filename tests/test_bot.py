# Тесты гоняют слой мессенджера без сети: бот настоящий, сессия записывает вызовы.
# pyright: reportOptionalSubscript=false
from __future__ import annotations

import sqlite3
from collections.abc import AsyncGenerator
from typing import Any

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.filters import CommandObject
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, User

from tgkanban import board
from tgkanban import bot as layer
from tgkanban.db import connect, migrate, now

CHAT = Chat.model_construct(id=-100042, type="supergroup", title="Отдел разработки")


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
    board.ensure_user(conn, 1, "ann", "Анна Петрова")
    board.ensure_user(conn, 2, "ivan", "Иван Сидоров")
    layer.configure(conn, "Europe/Moscow")
    session = SpySession()
    return conn, Bot("123456:TEST", session=session), session


def msg(bot: Bot, text: str, user_id: int = 1, reply_to: int | None = None) -> Message:
    reply = None
    if reply_to is not None:
        reply = Message.model_construct(message_id=reply_to, date=None, chat=CHAT, from_user=None, text=None)
    return Message.model_construct(
        message_id=7,
        date=None,
        chat=CHAT,
        from_user=User.model_construct(id=user_id, username="ann", full_name="Анна Петрова"),
        text=text,
        reply_to_message=reply,
    ).as_(bot)


def callback(bot: Bot, data: str, user_id: int = 1) -> CallbackQuery:
    return CallbackQuery.model_construct(
        id="q1",
        data=data,
        from_user=User.model_construct(id=user_id, username="ann", full_name="Анна"),
        message=msg(bot, "карточка", user_id),
    ).as_(bot)


def args(text: str) -> CommandObject:
    return CommandObject(command="x", args=text)


def sent_texts(session: SpySession) -> list[str]:
    return [str(m.text) for m in session.calls if isinstance(m, SendMessage)]


def edited_texts(session: SpySession) -> list[str]:
    return [str(m.text) for m in session.calls if isinstance(m, EditMessageText)]


def slug_of(conn: sqlite3.Connection, task_id: int) -> str:
    column = board.column(conn, int(board.get_task(conn, task_id)["column_id"]))
    return str(column["slug"])


async def test_add_parses_everything():
    conn, bot, session = fresh()
    await layer.cmd_add(
        msg(bot, "/add"), bot, args("починить экспорт @ivan #отчётность приоритет высокий срок завтра")
    )
    task = board.get_task(conn, 1)
    assert task["title"] == "починить экспорт"
    assert task["assignee_id"] == 2
    assert task["priority"] == 2
    assert task["due_at"] is not None
    assert board.labels_of(conn, 1) == ["отчётность"]
    assert slug_of(conn, 1) == "queue"
    assert any("починить экспорт" in t for t in sent_texts(session))


async def test_add_creates_area_for_a_new_chat():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("первая"))
    areas = board.list_areas(conn, 1)
    assert len(areas) == 1
    assert areas[0]["name"] == "Отдел разработки"
    assert any("область" in t for t in sent_texts(session))


async def test_move_by_command_and_by_button():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.cmd_move(msg(bot, "/move"), bot, args("1 в работе"))
    assert slug_of(conn, 1) == "doing"
    await layer.on_callback(callback(bot, "mv:1:-1"), bot)
    assert slug_of(conn, 1) == "queue"


async def test_take_on_self_and_prioritize():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.on_callback(callback(bot, "me:1"), bot)
    assert board.get_task(conn, 1)["assignee_id"] == 1
    await layer.on_callback(callback(bot, "pr:1"), bot)
    assert board.get_task(conn, 1)["priority"] == 2


async def test_reply_to_card_becomes_note():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    card_id = int(conn.execute("SELECT message_id FROM cards WHERE task_id = 1").fetchone()["message_id"])
    await layer.on_reply(msg(bot, "проверил на трёх машинах", reply_to=card_id), bot)
    notes = board.notes_of(conn, 1)
    assert len(notes) == 1
    assert notes[0]["body"] == "проверил на трёх машинах"


async def test_next_grabs_the_top_of_the_queue():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("обычная"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("срочная приоритет критичный"))
    await layer.cmd_next(msg(bot, "/next"), bot)
    taken = board.mine(conn, 1)
    assert [t["title"] for t in taken] == ["срочная"]
    assert slug_of(conn, taken[0]["id"]) == "doing"


async def test_due_reminder_fires_once():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("обычная без срока"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("просроченная срок сегодня"))
    conn.execute("UPDATE tasks SET due_at = ? WHERE id = 1", (now() - 3600,))
    state = layer.st()
    await layer.tick(bot, state)
    first = len(session.calls)
    await layer.tick(bot, state)
    assert first >= 1
    assert len(session.calls) == first


async def test_invite_accept_grants_role():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.cmd_invite(msg(bot, "/invite"), bot, args("@ivan руководитель"))
    invite_id = int(conn.execute("SELECT id FROM invites WHERE invitee_id = 2").fetchone()["id"])
    await layer._resolve_invite(callback(bot, f"ok:{invite_id}", 2), bot, invite_id, True)
    area_id = int(board.board_for_chat(conn, -100042)["area_id"])
    assert board.role_of(conn, 2, area_id) == "manager"


async def test_area_team_invite_chain():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.cmd_area(msg(bot, "/area"), args("create Платформа"))
    assert len(board.list_areas(conn, 1)) == 2
    await layer.cmd_team(msg(bot, "/team"), args("create бэкенд"))
    await layer.cmd_invite(msg(bot, "/invite"), bot, args("@ivan участник бэкенд"))
    area_id = int(board.board_for_chat(conn, -100042)["area_id"])
    assert board.role_of(conn, 2, area_id) == "member"


async def test_wip_limit_is_explained_to_person():
    conn, bot, session = fresh()
    await layer.cmd_limit(msg(bot, "/limit"), args("doing 0"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.cmd_move(msg(bot, "/move"), bot, args("1 в работе"))
    assert slug_of(conn, 1) == "queue"
    assert any("лимит" in t for t in sent_texts(session))


async def test_card_gets_redrawn_after_a_button():
    _, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.on_callback(callback(bot, "me:1"), bot)
    assert any("Иван" not in t and "дело" in t for t in edited_texts(session))


async def test_template_wizard_builds_a_full_task():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("выдать доступ"))
    area_id = int(board.board_for_chat(conn, -100042)["area_id"])
    board.set_role(conn, area_id, 2, "member", 1)
    await layer.on_callback(callback(bot, "tpl:start"), bot)
    await layer.on_text(msg(bot, "собрать сборку"), bot)
    await layer.on_text(msg(bot, "нужен установщик"), bot)
    await layer.on_callback(callback(bot, "tpl:as:2"), bot)
    await layer.on_text(msg(bot, "завтра"), bot)
    await layer.on_callback(callback(bot, "tpl:ch:0"), bot)
    await layer.on_callback(callback(bot, "tpl:th:0"), bot)
    await layer.on_callback(callback(bot, "tpl:hp:1"), bot)
    await layer.on_callback(callback(bot, "tpl:hp:done"), bot)
    await layer.on_callback(callback(bot, "tpl:lk:1"), bot)
    await layer.on_callback(callback(bot, "tpl:ld:blocked_by"), bot)
    await layer.on_callback(callback(bot, "tpl:go"), bot)
    task = board.get_task(conn, 2)
    assert task["title"] == "собрать сборку"
    assert task["assignee_id"] == 2
    assert task["description"] == "нужен установщик"
    assert task["result_channel"] == "почта"
    assert task["due_at"] is not None
    assert [h["tg_user_id"] for h in board.helpers_of(conn, 2)] == [1]
    assert [b["id"] for b in board.blockers_of(conn, 2)] == [1]


async def test_theme_question_after_closing_the_last_task():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("сдать отчёт"))
    area_id = int(board.board_for_chat(conn, -100042)["area_id"])
    topic = board.create_theme(conn, area_id=area_id, actor_id=1, title="Отчёт")
    board.set_task_theme(conn, 1, 1, int(topic["id"]))
    await layer.cmd_move(msg(bot, "/move"), bot, args("1 готово"))
    assert any("тема" in t and "Отчёт" in t for t in sent_texts(session))


async def test_theme_menu_lists_progress():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("сдать отчёт"))
    await layer.cmd_theme(msg(bot, "/theme"), bot, args("Отчёт за год"))
    topic = conn.execute("SELECT id FROM themes").fetchone()["id"]
    board.set_task_theme(conn, 1, 1, int(topic))
    await layer.run_command(msg(bot, "/themes"), bot, "themes", "")
    assert any("Отчёт за год" in t and "1 в работе" in t for t in sent_texts(session))


async def test_board_picture_is_sent(tmp_path, monkeypatch):
    _, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    monkeypatch.setattr(layer, "PIC_DIR", tmp_path)
    await layer.run_command(msg(bot, "/pic"), bot, "pic", "")
    assert any(type(m).__name__ == "SendPhoto" for m in session.calls)
    assert (tmp_path / "board-1.png").exists()


async def test_backup_command_writes_a_snapshot(tmp_path, monkeypatch):
    _, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    monkeypatch.setattr(layer.backup, "BACKUP_DIR", str(tmp_path))
    await layer.cmd_backup(msg(bot, "/backup"), args("проверка"))
    assert any("копия" in t for t in sent_texts(session))
    assert list(tmp_path.glob("*/manifest.json"))


async def test_export_sends_a_file():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    board_id = int(board.board_for_chat(conn, -100042)["id"])
    assert len(board.export_rows(conn, board_id)) == 1
    await layer.cmd_export(msg(bot, "/export"), args("csv"))
    captions = [str(m.caption) for m in session.calls if type(m).__name__ == "SendDocument"]
    assert captions == ["задач: 1"]
