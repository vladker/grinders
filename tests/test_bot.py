# Тесты гоняют слой мессенджера без сети: бот настоящий, сессия записывает вызовы.
# pyright: reportOptionalSubscript=false
from __future__ import annotations

import sqlite3
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.filters import CommandObject
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    Document,
    InlineKeyboardMarkup,
    Message,
    PhotoSize,
    User,
)

from tgkanban import api, board, lifecycle, ocr
from tgkanban import bot as layer
from tgkanban.db import connect, migrate, now, tx

CHAT = Chat.model_construct(id=-100042, type="supergroup", title="Отдел разработки")
PRIVATE = Chat.model_construct(id=1, type="private")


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


def msg(
    bot: Bot,
    text: str,
    user_id: int = 1,
    reply_to: int | None = None,
    reply_text: str | None = None,
    reply_user: User | None = None,
    forward: bool = False,
    chat: Chat = CHAT,
) -> Message:
    reply = None
    if reply_to is not None:
        reply = Message.model_construct(
            message_id=reply_to, date=None, chat=chat, from_user=reply_user, text=reply_text
        )
    extra: dict[str, Any] = {"forward_date": 1700000000} if forward else {}
    return Message.model_construct(
        message_id=7,
        date=None,
        chat=chat,
        from_user=User.model_construct(id=user_id, username="ann", full_name="Анна Петрова"),
        text=text,
        reply_to_message=reply,
        **extra,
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


def proposal_token(session: SpySession) -> str:
    """Токен из кнопок предложения (callback_data вида tp:ok:<token>)."""
    for m in reversed(session.calls):
        if isinstance(m, SendMessage) and "создать задачу" in str(m.text):
            markup = m.reply_markup
            assert isinstance(markup, InlineKeyboardMarkup)
            return str(markup.inline_keyboard[0][0].callback_data).rsplit(":", 1)[-1]
    raise AssertionError("предложения не было")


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


async def test_due_reminder_fires_once(monkeypatch):
    monkeypatch.setattr(layer.lifecycle, "quiet", lambda *_a: False)  # рабочее окно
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


async def test_theme_button_binds_theme_to_task():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    area_id = int(board.board_for_chat(conn, -100042)["area_id"])
    topic = board.create_theme(conn, area_id=area_id, actor_id=1, title="Релиз")
    await layer.on_callback(callback(bot, "thb:1"), bot)
    assert any("в какую тему" in t for t in sent_texts(session))
    await layer.on_callback(callback(bot, f"ths:1:{topic['id']}"), bot)
    assert board.get_task(conn, 1)["theme_id"] == int(topic["id"])
    assert any("Релиз" in t for t in edited_texts(session))


async def test_theme_button_unbind_and_new_theme_flow():
    conn, bot, _session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    area_id = int(board.board_for_chat(conn, -100042)["area_id"])
    topic = board.create_theme(conn, area_id=area_id, actor_id=1, title="Релиз")
    board.set_task_theme(conn, 1, 1, int(topic["id"]))
    await layer.on_callback(callback(bot, "thx:1"), bot)
    assert board.get_task(conn, 1)["theme_id"] is None
    await layer.on_callback(callback(bot, "thn:1"), bot)
    await layer.on_text(msg(bot, "Новый релиз"), bot)
    made = conn.execute("SELECT id FROM themes WHERE title = 'Новый релиз'").fetchone()
    assert made is not None
    assert board.get_task(conn, 1)["theme_id"] == int(made["id"])
    await layer.on_callback(callback(bot, "thn:1"), bot)
    await layer.on_text(msg(bot, "отмена"), bot)
    assert int(conn.execute("SELECT COUNT(*) FROM themes").fetchone()[0]) == 2


async def test_theme_command_binds_and_unbinds():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.cmd_theme(msg(bot, "/theme"), bot, args("1 Релиз 2.0"))
    made = conn.execute("SELECT id FROM themes WHERE title = 'Релиз 2.0'").fetchone()
    assert made is not None
    assert board.get_task(conn, 1)["theme_id"] == int(made["id"])
    await layer.cmd_theme(msg(bot, "/theme"), bot, args("1"))
    assert any("в какую тему" in t for t in sent_texts(session))
    await layer.cmd_theme(msg(bot, "/theme"), bot, args("1 -"))
    assert board.get_task(conn, 1)["theme_id"] is None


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


# --- задачи из чата: /add из ответа, предложения кнопками, пересылки -----


async def test_add_reply_to_card_points_to_note():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    card_id = int(conn.execute("SELECT message_id FROM cards WHERE task_id = 1").fetchone()["message_id"])
    await layer.cmd_add(msg(bot, "/add", reply_to=card_id), bot, args(""))
    assert any("/note 1" in t for t in sent_texts(session))
    assert int(conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]) == 1


async def test_add_takes_text_from_quoted_message():
    conn, bot, _ = fresh()
    await layer.cmd_add(
        msg(bot, "/add", reply_to=100, reply_text="починить экспорт @ivan #отчётность"), bot, args("")
    )
    task = board.get_task(conn, 1)
    assert task["title"] == "починить экспорт"
    assert task["assignee_id"] == 2
    assert board.labels_of(conn, 1) == ["отчётность"]


async def test_clean_reply_offers_task_with_buttons():
    layer._PROPOSALS.clear()
    conn, bot, session = fresh()
    await layer.on_reply(msg(bot, "", reply_to=100, reply_text="настроить почтовый сервер"), bot)
    assert any("создать задачу" in t for t in sent_texts(session))
    token = proposal_token(session)
    assert layer._PROPOSALS[token] == ("настроить почтовый сервер", CHAT.id)
    assert int(conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]) == 0


async def test_proposal_ok_creates_task():
    layer._PROPOSALS.clear()
    conn, bot, session = fresh()
    await layer.on_reply(msg(bot, "", reply_to=100, reply_text="настроить сервер приоритет высокий"), bot)
    token = proposal_token(session)
    await layer.on_callback(callback(bot, f"tp:ok:{token}"), bot)
    task = board.get_task(conn, 1)
    assert task["title"] == "настроить сервер"
    assert task["priority"] == 2
    assert any("создано #1" in t for t in edited_texts(session))
    assert token not in layer._PROPOSALS


async def test_proposal_no_cancels():
    layer._PROPOSALS.clear()
    conn, bot, session = fresh()
    await layer.on_reply(msg(bot, "", reply_to=100, reply_text="настроить сервер"), bot)
    token = proposal_token(session)
    await layer.on_callback(callback(bot, f"tp:no:{token}"), bot)
    assert int(conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]) == 0
    assert any("не создавал" in t for t in edited_texts(session))
    assert token not in layer._PROPOSALS


async def test_stale_proposal_token():
    layer._PROPOSALS.clear()
    _, bot, session = fresh()
    await layer.on_callback(callback(bot, "tp:ok:deadbeef"), bot)
    assert any("устарело" in t for t in edited_texts(session))


async def test_forward_offers_task():
    layer._PROPOSALS.clear()
    _, bot, session = fresh()
    await layer.on_forward(msg(bot, "перенести релиз на пятницу", forward=True))
    assert any("создать задачу" in t for t in sent_texts(session))
    assert len(layer._PROPOSALS) == 1


def test_forward_detection_rules():
    plain = Message.model_construct(message_id=1, date=None, chat=CHAT, from_user=None, text="a")
    forwarded = Message.model_construct(
        message_id=2, date=None, chat=CHAT, from_user=None, text="a", forward_date=1700000000
    )
    attach = Message.model_construct(
        message_id=3,
        date=None,
        chat=CHAT,
        from_user=None,
        caption="/attach 1 фото",
        forward_date=1700000000,
    )
    assert layer._is_forward(plain) is False
    assert layer._is_forward(forwarded) is True
    assert layer._is_forward(attach) is False


async def test_media_reply_without_caption_offers_task():
    layer._PROPOSALS.clear()
    _, bot, session = fresh()
    quoted = Message.model_construct(
        message_id=100,
        date=None,
        chat=CHAT,
        from_user=User.model_construct(id=2, username="ivan", full_name="Иван Сидоров"),
        text="сними видео с упавшим сервером",
    )
    media = Message.model_construct(
        message_id=7,
        date=None,
        chat=CHAT,
        from_user=User.model_construct(id=1, username="ann", full_name="Анна Петрова"),
        caption=None,
        reply_to_message=quoted,
        photo=[PhotoSize.model_construct(file_id="f1", file_unique_id="u1", width=900, height=600)],
    ).as_(bot)
    await layer.on_media(media, bot)
    assert any("создать задачу" in t for t in sent_texts(session))


async def test_reply_with_text_follows_menu_flow():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    layer.flow_set(CHAT.id, "note")
    await layer.on_reply(msg(bot, "1 ждём доступ к тестам", reply_to=100, reply_text="как там сервер?"), bot)
    notes = board.notes_of(conn, 1)
    assert len(notes) == 1
    assert notes[0]["body"] == "ждём доступ к тестам"
    assert layer.flow_get(CHAT.id) is None


async def test_reply_with_text_without_flow_is_silent():
    _conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    before = len(session.calls)
    await layer.on_reply(msg(bot, "просто текст", reply_to=100, reply_text="цитата"), bot)
    assert len(session.calls) == before


async def test_reply_to_bot_message_is_skipped():
    layer._PROPOSALS.clear()
    _, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    bot_user = User.model_construct(id=bot.id, username="kanban_grinders_bot", full_name="Перемалыватель")
    await layer.on_reply(msg(bot, "", reply_to=100, reply_text="вот сводка", reply_user=bot_user), bot)
    assert not any("создать задачу" in t for t in sent_texts(session))
    assert not layer._PROPOSALS


async def test_on_text_runs_shadowed_command():
    _, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.on_text(msg(bot, "/board list"), bot)
    assert any("Основной" in t and "открытых" in t for t in sent_texts(session))


# --- v5: закрепление, подтверждение удаления и TTL шагов меню -----------


async def test_pin_off_drops_feeds():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.cmd_pin(msg(bot, "/pin"), bot, args("очередь"))
    assert int(conn.execute("SELECT COUNT(*) FROM feeds").fetchone()[0]) == 1
    await layer.cmd_pin(msg(bot, "/pin"), bot, args("off"))
    assert int(conn.execute("SELECT COUNT(*) FROM feeds").fetchone()[0]) == 0
    assert any("снял закрепление" in t for t in sent_texts(session))


async def test_board_rebind_unpins_feeds():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.cmd_pin(msg(bot, "/pin"), bot, args("очередь"))
    area_id = int(conn.execute("SELECT area_id FROM boards WHERE id = 1").fetchone()[0])
    second = board.create_board(conn, area_id, "Вторая", 1)
    await layer.cmd_board(msg(bot, "/board"), bot, args(f"use {int(second['id'])}"))
    assert int(conn.execute("SELECT COUNT(*) FROM feeds").fetchone()[0]) == 0
    assert [m for m in session.calls if type(m).__name__ == "UnpinChatMessage"]


async def test_confirm_words_guard_area_delete(tmp_path, monkeypatch):
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    monkeypatch.setattr(layer.backup, "BACKUP_DIR", str(tmp_path))
    await layer.cmd_area(msg(bot, "/area"), args("delete"))
    assert any("удалю область" in t for t in sent_texts(session))
    await layer.on_text(msg(bot, "подожди"), bot)
    assert int(conn.execute("SELECT COUNT(*) FROM areas").fetchone()[0]) == 1
    await layer.cmd_area(msg(bot, "/area"), args("delete"))
    await layer.on_text(msg(bot, "удали"), bot)
    assert int(conn.execute("SELECT COUNT(*) FROM areas").fetchone()[0]) == 0
    assert list(tmp_path.glob("*/manifest.json"))


def test_flow_ttl_expires_stale_steps():
    conn, _, _ = fresh()
    layer.flow_set(CHAT.id, "new")
    assert layer.flow_get(CHAT.id) is not None
    conn.execute("UPDATE flows SET updated_at = ?", (now() - layer.FLOW_TTL - 60,))
    assert layer.flow_get(CHAT.id) is None
    assert int(conn.execute("SELECT COUNT(*) FROM flows").fetchone()[0]) == 0


async def test_depend_unlink_via_command():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("ждущая"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("блокирующая"))
    await layer.cmd_depends(msg(bot, "/depends"), bot, args("1 2"))
    assert int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0]) == 1
    await layer.cmd_depends(msg(bot, "/depends"), bot, args("1 -2"))
    assert int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0]) == 0


async def test_note_and_check_delete_via_command():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    rec = board.add_note(conn, 1, 1, "запись")
    board.add_check(conn, 1, "пункт", actor_id=1)
    await layer.cmd_note(msg(bot, "/note"), bot, args(f"del {int(rec['id'])}"))
    assert board.notes_of(conn, 1) == []
    await layer.cmd_check(msg(bot, "/check"), bot, args("1 del 1"))
    assert board.checks_of(conn, 1) == []


async def test_labels_dictionary_via_commands():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело #самородок"))
    await layer.cmd_label(msg(bot, "/label"), bot, args("create Срочное"))
    await layer.cmd_labels(msg(bot, "/labels"))
    shown = sent_texts(session)[-1]
    assert "срочное" in shown
    assert "самородок" in shown
    await layer.cmd_label(msg(bot, "/label"), bot, args("rename срочное критичное"))
    await layer.cmd_label(msg(bot, "/label"), bot, args("color критичное 🔴"))
    names = [r["name"] for r in conn.execute("SELECT name FROM labels ORDER BY name").fetchall()]
    assert names == ["критичное", "самородок"]
    await layer.cmd_label(msg(bot, "/label"), bot, args("delete самородок"))
    assert "критичное" in [
        r["name"] for r in conn.execute("SELECT name FROM labels").fetchall()
    ]


# --- фаза 1: архив задач, сохранённые фильтры, выбор отмены ------------


async def test_archive_command_hides_and_returns():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("спрятать"))
    await layer.cmd_archive(msg(bot, "/archive"), bot, args("1"))
    assert board.get_task(conn, 1)["archived_at"] is not None
    assert any("в архиве" in t for t in sent_texts(session))
    assert any("🗄" in t for t in edited_texts(session))
    await layer.cmd_show(msg(bot, "/show"), args(""))
    assert "спрятать" not in sent_texts(session)[-1]
    await layer.cmd_archive(msg(bot, "/archive"), bot, args(""))
    assert "спрятать" in sent_texts(session)[-1]
    await layer.cmd_archive(msg(bot, "/archive"), bot, args("off 1"))
    assert board.get_task(conn, 1)["archived_at"] is None


async def test_archive_buttons_on_card():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("кнопочная"))
    await layer.on_callback(callback(bot, "ar:1"), bot)
    assert board.get_task(conn, 1)["archived_at"] is not None
    await layer.on_callback(callback(bot, "au:1"), bot)
    assert board.get_task(conn, 1)["archived_at"] is None


async def test_view_create_run_share_delete():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("иванова задача @ivan"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("моя задача"))
    await layer.cmd_view(msg(bot, "/view"), args("create ивановские для @ivan"))
    made = conn.execute("SELECT id FROM task_views").fetchone()
    assert made is not None
    view_id = int(made[0])
    await layer.cmd_view(msg(bot, "/view"), args(f"run {view_id}"))
    shown = sent_texts(session)[-1]
    assert "#1" in shown
    assert "#2" not in shown
    await layer.cmd_views(msg(bot, "/views"))
    assert "ивановские" in sent_texts(session)[-1]
    conn.execute("INSERT INTO area_members (area_id, user_id, role, joined_at) VALUES (1, 2, 'member', 0)")
    await layer.cmd_view(msg(bot, "/view"), args(f"share {view_id} @ivan"))
    assert conn.execute("SELECT COUNT(*) FROM view_shares").fetchone()[0] == 1
    await layer.cmd_view(msg(bot, "/view"), args(f"del {view_id}"))
    assert int(conn.execute("SELECT COUNT(*) FROM task_views").fetchone()[0]) == 0


async def test_undo_list_button_chooses_step():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("первая"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("вторая"))
    await layer.cmd_undo(msg(bot, "/undo"), bot, args("list"))
    shown = sent_texts(session)[-1]
    assert "#2" in shown
    assert "#1" in shown
    step = conn.execute("SELECT id FROM undo ORDER BY id DESC LIMIT 1").fetchone()[0]
    await layer.on_callback(callback(bot, f"ud:{int(step)}"), bot)
    with pytest.raises(board.NotFound):
        board.get_task(conn, 2)
    assert board.get_task(conn, 1)["title"] == "первая"


# --- фаза 2: повторы и вехи тем ----------------------------------------


async def test_repeat_command_respawns_series():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("сводка"))
    await layer.cmd_repeat(msg(bot, "/repeat"), bot, args("1 каждый день"))
    task = board.get_task(conn, 1)
    assert task["recurrence"] == "день"
    assert task["recurrence_next"] is not None
    with tx(conn):
        board.close_task(conn, 1, 1)
    alive = conn.execute(
        "SELECT id FROM tasks WHERE title = 'сводка' AND closed_at IS NULL"
    ).fetchall()
    assert len(alive) == 1


async def test_repeat_button_asks_rule():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("ритуал"))
    await layer.on_callback(callback(bot, "rp:1"), bot)
    await layer.on_text(msg(bot, "по будням"), bot)
    assert board.get_task(conn, 1)["recurrence"] == "будни"


async def test_theme_due_command():
    conn, bot, session = fresh()
    await layer.cmd_theme(msg(bot, "/theme"), bot, args("Релиз"))
    await layer.cmd_theme(msg(bot, "/theme"), bot, args("due Релиз 15.03"))
    assert conn.execute("SELECT due_at FROM themes").fetchone()[0] is not None
    await layer.cmd_themes(msg(bot, "/themes"), args(""))
    assert "📅" in sent_texts(session)[-1]


# --- фаза 3: наблюдаемость и личные уведомления --------------------------


async def test_focus_load_calendar_answer():
    _, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("сделать"))
    await layer.cmd_due(msg(bot, "/due"), bot, args("1 завтра"))
    await layer.cmd_focus(msg(bot, "/focus"))
    assert "Где борд сейчас" in sent_texts(session)[-1]
    await layer.cmd_assign(msg(bot, "/assign"), bot, args("1 @ivan"))
    await layer.cmd_load(msg(bot, "/load"))
    assert "Загрузка" in sent_texts(session)[-1]
    await layer.cmd_calendar(msg(bot, "/calendar"), args(""))
    assert "Сроки" in sent_texts(session)[-1]


async def test_assign_and_mention_queue_notices():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("отчёт"))
    await layer.cmd_assign(msg(bot, "/assign"), bot, args("1 @ivan"))
    await layer.cmd_note(msg(bot, "/note"), bot, args("1 глянь @ivan"))
    kinds = sorted(r["kind"] for r in conn.execute("SELECT kind FROM notifications").fetchall())
    assert kinds == ["assign", "mention"]
    assert all(int(r["user_id"]) == 2 for r in conn.execute("SELECT user_id FROM notifications"))


async def test_back_returns_task_to_creator():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("сделать"))
    await layer.cmd_assign(msg(bot, "/assign"), bot, args("1 @ivan"))
    await layer.cmd_back(msg(bot, "/back", user_id=2), bot, args("1 не моё, нужен доступ"))
    assert int(board.get_task(conn, 1)["assignee_id"]) == 1
    assert any("нужен доступ" in str(n["body"]) for n in board.notes_of(conn, 1))
    rows = conn.execute("SELECT kind, user_id FROM notifications").fetchall()
    assert ("back", 1) in [(r["kind"], int(r["user_id"])) for r in rows]


async def test_back_button_flow_asks_reason():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("сделать"))
    await layer.cmd_assign(msg(bot, "/assign"), bot, args("1 @ivan"))
    await layer.on_callback(callback(bot, "bk:1", user_id=2), bot)
    await layer.on_text(msg(bot, "нужен доступ", user_id=2), bot)
    assert int(board.get_task(conn, 1)["assignee_id"]) == 1
    assert any("нужен доступ" in str(n["body"]) for n in board.notes_of(conn, 1))


async def test_notify_command_switches_pref():
    conn, bot, session = fresh()
    await layer.cmd_notify(msg(bot, "/notify"), args("standup 09:30"))
    assert "09:30" in sent_texts(session)[-1]
    await layer.cmd_notify(msg(bot, "/notify"), args("off"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    assert lifecycle.enqueue(conn, 1, "assign", {"task": 1, "title": "дело"}, 1) is None


# --- фаза 4: приёмка, время, отпуск, передача, масса ----------------------


async def test_ask_status_flow_by_pm():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("починить экспорт"))
    await layer.cmd_invite(msg(bot, "/invite"), bot, args("@ivan"))
    with tx(conn):
        inv = conn.execute("SELECT id FROM invites ORDER BY id DESC LIMIT 1").fetchone()
        board.accept_invite(conn, int(inv["id"]), 2)
    await layer.cmd_assign(msg(bot, "/assign"), bot, args("1 @ivan"))
    await layer.cmd_ask(msg(bot, "/ask"), bot, args("@ivan как там?"))
    texts = sent_texts(session)
    assert any("❓" in t for t in texts)
    assert any("починить экспорт" in t for t in texts)
    await layer.on_callback(callback(bot, "aq:1:1", user_id=2), bot)
    await layer.on_text(msg(bot, "сделал половину", user_id=2), bot)
    assert any("половину" in str(n["body"]) for n in board.notes_of(conn, 1))
    rows = conn.execute("SELECT kind, user_id FROM notifications").fetchall()
    assert ("status", 1) in [(r["kind"], int(r["user_id"])) for r in rows]


async def test_ask_all_asks_every_assignee():
    _, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("экспорт"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("отчёт"))
    await layer.cmd_assign(msg(bot, "/assign"), bot, args("1 @ivan"))
    await layer.cmd_assign(msg(bot, "/assign"), bot, args("2 @ann"))
    await layer.cmd_ask(msg(bot, "/ask"), bot, args("all нужен статус"))
    asks = [t for t in sent_texts(session) if "❓" in t]
    assert len(asks) == 2
    assert any("экспорт" in t for t in asks)
    assert any("отчёт" in t for t in asks)
    assert any("спросил 2 чел." in t for t in sent_texts(session))


async def test_menu_buttons_time_and_overview():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.on_callback(callback(bot, "es:1"), bot)
    await layer.on_text(msg(bot, "2ч"), bot)
    assert int(board.get_task(conn, 1)["planned_min"]) == 120
    await layer.on_callback(callback(bot, "sp:1"), bot)
    await layer.on_text(msg(bot, "30м"), bot)
    assert int(board.get_task(conn, 1)["spent_min"]) == 30
    await layer.on_callback(callback(bot, "do:focus"), bot)
    assert any("Где борд сейчас" in t for t in sent_texts(session))
    await layer.on_callback(callback(bot, "ask:away"), bot)
    await layer.on_text(msg(bot, "09.02"), bot)
    assert board.on_vacation(conn, 1, now())


async def test_card_flows_note_block_depends():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("первая"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("вторая"))
    await layer.on_callback(callback(bot, "nt:1"), bot)
    await layer.on_text(msg(bot, "ждём доступ к тестам"), bot)
    assert any("ждём доступ" in str(n["body"]) for n in board.notes_of(conn, 1))
    await layer.on_callback(callback(bot, "bl:1"), bot)
    await layer.on_text(msg(bot, "нет сервера"), bot)
    assert board.get_task(conn, 1)["blocked_reason"]
    await layer.on_callback(callback(bot, "ub:1"), bot)
    assert board.get_task(conn, 1)["blocked_reason"] is None
    await layer.on_callback(callback(bot, "dp:1"), bot)
    await layer.on_text(msg(bot, "2"), bot)
    link = conn.execute(
        "SELECT 1 FROM task_links WHERE kind = 'blocks' "
        "AND ((from_task = 2 AND to_task = 1) OR (from_task = 1 AND to_task = 2))"
    ).fetchone()
    assert link is not None


async def test_tools_submenu_and_bulk_button():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("одноразовая"))
    await layer.on_callback(callback(bot, "mn:tools"), bot)
    await layer.on_callback(callback(bot, "ask:bulk"), bot)
    await layer.on_text(msg(bot, "close 1"), bot)
    assert board.get_task(conn, 1)["closed_at"] is not None
    await layer.on_callback(callback(bot, "ask:archive"), bot)
    await layer.on_text(msg(bot, "1"), bot)
    assert board.get_task(conn, 1)["archived_at"] is not None


async def test_boss_reports_evening_morning_toggle(monkeypatch):
    monkeypatch.setattr(layer.lifecycle, "quiet", lambda *_a: False)
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("сделанное"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("работается"))
    await layer.cmd_assign(msg(bot, "/assign"), bot, args("2 @ann"))
    await layer.cmd_move(msg(bot, "/move"), bot, args("2 в работе"))
    await layer.cmd_bulk(msg(bot, "/bulk"), bot, args("close 1"))
    local_now = datetime.now(layer.st().tz)
    evening = int(local_now.replace(hour=18, minute=0, second=0, microsecond=0).timestamp())
    morning = int(local_now.replace(hour=10, minute=0, second=0, microsecond=0).timestamp())
    # вечерний отчёт смотрит на закрытия до 18:00, а закрыли мы «сейчас»:
    # сдвинем метку закрытия в окно отчёта, иначе тест падает после 18:00
    conn.execute("UPDATE tasks SET closed_at = ? WHERE id = 1", (evening - 60,))
    await layer.send_boss_reports(bot, layer.st(), evening)
    assert any("Сделано сегодня" in t and "сделанное" in t for t in sent_texts(session))
    before = len(sent_texts(session))
    await layer.send_boss_reports(bot, layer.st(), evening + 45)  # та же минута — дедуп
    assert len(sent_texts(session)) == before
    await layer.send_boss_reports(bot, layer.st(), morning)
    assert any("В работе ·" in t and "работается" in t for t in sent_texts(session))
    await layer.on_callback(callback(bot, "brt:toggle"), bot)  # выкл
    before = len(sent_texts(session))
    await layer.send_boss_reports(bot, layer.st(), morning + 45)
    await layer.send_boss_reports(bot, layer.st(), evening - 86400 + 45)
    assert len(sent_texts(session)) == before


async def test_person_card_from_name_button():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("чужое дело"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("моё дело"))
    await layer.cmd_invite(msg(bot, "/invite"), bot, args("@ivan"))
    with tx(conn):
        inv = conn.execute("SELECT id FROM invites ORDER BY id DESC LIMIT 1").fetchone()
        board.accept_invite(conn, int(inv["id"]), 2)
    await layer.cmd_assign(msg(bot, "/assign"), bot, args("1 @ivan"))
    await layer.cmd_people(msg(bot, "/people"), args(""))
    datas = [
        str(b.callback_data)
        for m in session.calls
        if isinstance(m, SendMessage) and m.reply_markup is not None
        for r in m.reply_markup.inline_keyboard
        for b in r
    ]
    assert "pn:2" in datas
    await layer.on_callback(callback(bot, "pn:2"), bot)
    assert any("@ivan" in t and "#1 чужое дело" in t for t in sent_texts(session))
    await layer.on_callback(callback(bot, "gvn:2"), bot)
    await layer.on_text(msg(bot, "@ann"), bot)
    assert int(board.get_task(conn, 1)["assignee_id"]) == 1


async def test_edit_desc_watch_flows(monkeypatch):
    monkeypatch.setattr(layer.lifecycle, "quiet", lambda *_a: False)
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("старое имя"))
    await layer.cmd_invite(msg(bot, "/invite"), bot, args("@ivan"))
    with tx(conn):
        inv = conn.execute("SELECT id FROM invites ORDER BY id DESC LIMIT 1").fetchone()
        board.accept_invite(conn, int(inv["id"]), 2)
    # кнопка «✏️ название» → одна строка нового заголовка
    await layer.on_callback(callback(bot, "ed:1"), bot)
    await layer.on_text(msg(bot, "новое имя"), bot)
    assert board.get_task(conn, 1)["title"] == "новое имя"
    # кнопка «📄 описание»
    await layer.on_callback(callback(bot, "de:1"), bot)
    await layer.on_text(msg(bot, "сделать и проверить"), bot)
    assert board.get_task(conn, 1)["description"] == "сделать и проверить"
    # кнопка «🔔 следить» — ROOT уже подписан автором, повторный клик снимает
    await layer.on_callback(callback(bot, "wt:1"), bot)
    assert 1 not in board.watchers_of(conn, 1)
    await layer.on_callback(callback(bot, "wt:1"), bot)
    assert 1 in board.watchers_of(conn, 1)
    # ivan подписался /watch — закрыл ROOT, ivan получает уведомление в личку
    await layer.cmd_watch(msg(bot, "/watch", user_id=2), bot, CommandObject(args="1"))
    assert 2 in board.watchers_of(conn, 1)
    await layer.cmd_move(msg(bot, "/move"), bot, args("1 готово"))
    await layer.flush_notifications(bot, layer.st())
    assert any("закрыта задача" in t and "новое имя" in t for t in sent_texts(session))


async def test_area_digest_and_weekly_report():
    _, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.cmd_due(msg(bot, "/due"), bot, args("1 01.01.2025"))
    await layer.cmd_digest(msg(bot, "/digest"), CommandObject(args="area"))
    assert any("Область ·" in t and "просрочено 1" in t for t in sent_texts(session))
    monday = int(datetime(2026, 12, 28, 10, 0, tzinfo=layer.st().tz).timestamp())
    await layer.send_weekly_reports(bot, layer.st(), monday)
    assert any("Неделя ·" in t for t in sent_texts(session))
    before = len(sent_texts(session))
    await layer.send_weekly_reports(bot, layer.st(), monday + 60)  # эта же неделя — дедуп
    assert len(sent_texts(session)) == before
    await layer.on_callback(callback(bot, "wrt:toggle"), bot)  # выкл
    next_monday = int(datetime(2027, 1, 4, 10, 0, tzinfo=layer.st().tz).timestamp())
    await layer.send_weekly_reports(bot, layer.st(), next_monday)
    assert len(sent_texts(session)) == before


async def test_digest_time_and_off(monkeypatch):
    conn, bot, session = fresh()
    await layer.cmd_digest(msg(bot, "/digest"), CommandObject(args="10:30"))
    at = conn.execute("SELECT value FROM board_settings WHERE key = 'digest_time'").fetchone()["value"]
    assert at == "10:30"
    monday = int(datetime(2026, 12, 28, 10, 30, tzinfo=layer.st().tz).timestamp())
    await layer.send_digests(bot, layer.st(), monday)
    assert any("Сводка ·" in t for t in sent_texts(session))
    await layer.cmd_digest(msg(bot, "/digest"), CommandObject(args="off"))
    await layer.send_digests(bot, layer.st(), monday + 86400)
    assert "Сводка ·" not in sent_texts(session)[-1]


async def test_quiet_hours_command():
    conn, bot, session = fresh()
    await layer.cmd_quiet(msg(bot, "/quiet"), CommandObject(args="20-08"))
    assert layer.lifecycle.quiet_hours_of(conn) == "20-08"
    await layer.cmd_quiet(msg(bot, "/quiet"), CommandObject(args="25-99"))
    assert any("формат" in t for t in sent_texts(session))
    await layer.cmd_quiet(msg(bot, "/quiet"), CommandObject(args="off"))
    assert layer.lifecycle.quiet_hours_of(conn) == "off"


async def test_import_text_and_document(monkeypatch):
    conn, bot, session = fresh()
    await layer.cmd_import(
        msg(bot, "/import"), bot, CommandObject(args="починить кран;@ann;быт;высокий;завтра;")
    )
    assert any("импортировано: создано 1" in t for t in sent_texts(session))
    assert board.get_task(conn, 1)["title"] == "починить кран"
    # кнопка «📥 импорт CSV» → ждём файл; приходит документ — задачи создаются
    await layer.cmd_import(msg(bot, "/import"), bot, CommandObject(args=""))
    assert any("скинь CSV" in t for t in sent_texts(session))

    async def fake_dl(bot_obj: object, file_id: str) -> bytes:
        return "собрать отчёт;@ann;;;05.02;".encode()

    monkeypatch.setattr(layer, "_download_file", fake_dl)
    doc = msg(bot, "").model_copy(
        update={
            "document": Document.model_construct(
                file_id="f1", file_unique_id="u1", file_name="t.csv", file_size=10
            )
        }
    )
    await layer.on_media(doc, bot)
    assert any("импортировано: создано 1" in t for t in sent_texts(session)[-2:])
    assert board.get_task(conn, 2)["title"] == "собрать отчёт"


async def test_add_dedup_confirm():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("починить экспорт в суперсете"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("починить экспорт в супрете"))
    assert any("похожая задача уже есть" in t for t in sent_texts(session))
    assert len(board.board_tasks(conn, 1)) == 1
    await layer.on_callback(callback(bot, "dup:yes"), bot)
    assert len(board.board_tasks(conn, 1)) == 2
    await layer.cmd_add(msg(bot, "/add"), bot, args("починить экспорт в суперсете"))
    await layer.on_callback(callback(bot, "dup:no"), bot)
    assert len(board.board_tasks(conn, 1)) == 2


def utc_ts(day: int, hour: int) -> int:
    return int(datetime(2026, 12, day, hour, 0, tzinfo=UTC).timestamp())


async def test_quiet_holds_notices_until_working_hours():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("отчёт"))
    await layer.cmd_invite(msg(bot, "/invite"), bot, args("@ivan"))
    with tx(conn):
        inv = conn.execute("SELECT id FROM invites ORDER BY id DESC LIMIT 1").fetchone()
        board.accept_invite(conn, int(inv["id"]), 2)
    await layer.cmd_assign(msg(bot, "/assign"), bot, args("1 @ivan"))
    assert lifecycle.pending(conn)
    before = len(sent_texts(session))
    await layer.flush_notifications(bot, layer.st(), utc_ts(26, 15))  # суббота 18:00 МСК
    assert len(sent_texts(session)) == before
    assert lifecycle.pending(conn)
    await layer.flush_notifications(bot, layer.st(), utc_ts(28, 10))  # понедельник день
    assert len(sent_texts(session)) > before
    assert not lifecycle.pending(conn)


async def test_quiet_tick_stays_silent_on_weekend(monkeypatch):
    conn, bot, session = fresh()
    monkeypatch.setattr(api, "TUNNEL_METRICS_PORTS", (59999,))  # не ловить живой туннель
    await layer.cmd_add(msg(bot, "/add"), bot, args("просроченная"))
    conn.execute("UPDATE tasks SET due_at = ? WHERE id = 1", (now() - 3600,))
    sat = utc_ts(26, 15)  # суббота 18:00 МСК
    monkeypatch.setattr(layer, "now", lambda: sat)
    before = len(session.calls)
    await layer.tick(bot, layer.st())
    assert len(session.calls) == before  # ни напоминаний, ни уведомлений, ни сводок


async def test_digest_quiet_on_weekend():
    _, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    before = len(sent_texts(session))
    await layer.send_digests(bot, layer.st(), utc_ts(26, 6))  # суббота 09:00 МСК
    assert len(sent_texts(session)) == before
    await layer.send_digests(bot, layer.st(), utc_ts(28, 6))  # понедельник 09:00 МСК
    assert len(sent_texts(session)) > before


async def test_review_button_and_gate():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("релиз"))
    await layer.cmd_invite(msg(bot, "/invite"), bot, args("@ivan"))
    with tx(conn):
        inv = conn.execute("SELECT id FROM invites ORDER BY id DESC LIMIT 1").fetchone()
        board.accept_invite(conn, int(inv["id"]), 2)
    await layer.cmd_review(msg(bot, "/review"), bot, args("1 @ivan"))
    assert board.get_task(conn, 1)["accept_by_id"] == 2
    with pytest.raises(board.Forbidden), tx(conn):
        board.close_task(conn, 1, 1)  # не приёмщик
    with tx(conn):
        board.close_task(conn, 1, 2)
    assert board.get_task(conn, 1)["closed_at"] is not None
    await layer.cmd_review(msg(bot, "/review"), bot, args("1 -"))
    assert board.get_task(conn, 1)["accept_by_id"] is None


async def test_est_and_spent_commands():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("работа"))
    await layer.cmd_est(msg(bot, "/est"), bot, args("1 2ч"))
    await layer.cmd_spent(msg(bot, "/spent"), bot, args("1 45м"))
    await layer.cmd_spent(msg(bot, "/spent"), bot, args("1 30м"))
    task = board.get_task(conn, 1)
    assert task["planned_min"] == 120
    assert task["spent_min"] == 75
    assert "потрачено 1ч15м" in sent_texts(session)[-1]


async def test_away_and_give():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.cmd_assign(msg(bot, "/assign"), bot, args("1 @ivan"))
    await layer.cmd_invite(msg(bot, "/invite"), bot, args("@ivan"))
    with tx(conn):
        inv = conn.execute("SELECT id FROM invites ORDER BY id DESC LIMIT 1").fetchone()
        board.accept_invite(conn, int(inv["id"]), 2)
    await layer.cmd_away(msg(bot, "/away"), bot, args("@ivan 20.01"))
    assert board.on_vacation(conn, 2, layer.now())
    await layer.cmd_give(msg(bot, "/give"), bot, args("@ivan @ann"))
    assert board.get_task(conn, 1)["assignee_id"] == 1
    assert "передано 1" in sent_texts(session)[-1]
    await layer.cmd_away(msg(bot, "/away"), bot, args("@ivan нет"))
    assert not board.on_vacation(conn, 2, layer.now())


async def test_bulk_close_reports_each_task():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("одна"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("вторая"))
    await layer.cmd_bulk(msg(bot, "/bulk"), bot, args("close 1 2 99"))
    last = sent_texts(session)[-1]
    assert "#1 ок" in last
    assert "#2 ок" in last
    assert "#99" in last
    assert board.get_task(conn, 1)["closed_at"] is not None


# --- фаза 5: типы, шаблоны, переходы, гость --------------------------------


async def test_type_command_flow():
    conn, bot, session = fresh()
    await layer.cmd_type(msg(bot, "/type"), bot, args("create Отчёт"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("сводка"))
    await layer.cmd_type(msg(bot, "/type"), bot, args("1 отчёт"))
    assert board.type_of(conn, 1) == "Отчёт"
    await layer.cmd_type(msg(bot, "/type"), bot, args(""))
    assert "Отчёт" in sent_texts(session)[-1]


async def test_template_save_and_birth():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("командировка"))
    await layer.cmd_tpl(msg(bot, "/tpl"), bot, args("save 1 Командировка"))
    await layer.cmd_tpl(msg(bot, "/tpl"), bot, args("Командировка"))
    assert board.get_task(conn, 2)["title"] == "командировка"


async def test_flow_add_blocks_stranger():
    conn, bot, _ = fresh()
    await layer.cmd_invite(msg(bot, "/invite"), bot, args("@ivan"))
    with tx(conn):
        inv = conn.execute("SELECT id FROM invites ORDER BY id DESC LIMIT 1").fetchone()
        board.accept_invite(conn, int(inv["id"]), 2)
    await layer.cmd_flow(msg(bot, "/flow"), bot, args("add очередь в_работе исполнитель"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("чужая"))
    with tx(conn):
        board.assign(conn, 1, 1, 1)
    with pytest.raises(board.Forbidden), tx(conn):
        board.move_task(conn, 1, 2, to="doing")


async def test_board_guest_link_and_start():
    conn, bot, session = fresh()
    await layer.cmd_board(msg(bot, "/board"), bot, args("link основной"))
    link = sent_texts(session)[-1]
    assert "https://t.me/" in link
    assert "?start=g" in link
    token = link.split("start=g", 1)[1].split("\n", 1)[0].strip()
    await layer.cmd_start(msg(bot, "/start", user_id=77), bot, args(f"g{token}"))
    assert board.role_of(conn, 77, 1) == "viewer"


# --- фаза 6: вебхуки и api-ключи ------------------------------------------


def _task_event(conn, kind: str) -> None:
    with tx(conn):
        lifecycle.queue_webhooks(conn, 1, kind)


async def test_hook_command_and_queue():
    conn, bot, _ = fresh()
    await layer.cmd_hook(msg(bot, "/hook"), bot, args("add https://example.com/h create,close"))
    hooks = lifecycle.list_webhooks(conn, 1)
    assert hooks
    assert hooks[0]["events"] == "create,close"
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))  # хук бота сам поставил create в очередь
    _task_event(conn, "move")  # не подписан — в очереди не окажется
    assert len(lifecycle.pending_deliveries(conn, 10)) == 1
    await layer.cmd_hook(msg(bot, "/hook"), bot, args(f"del {int(hooks[0]['id'])}"))
    assert lifecycle.list_webhooks(conn, 1) == []


async def test_apikey_command_and_check():
    conn, bot, session = fresh()
    await layer.cmd_apikey(msg(bot, "/apikey"), bot, args("create Аналитика"))
    text = sent_texts(session)[-1]
    plain = text.split("<code>")[1].split("</code>")[0]
    assert plain.startswith("tgk_")
    key = board.check_api_key(conn, plain)
    assert key is not None
    assert key["scopes"] == "read"
    assert board.check_api_key(conn, plain + "х") is None
    await layer.cmd_apikey(msg(bot, "/apikey"), bot, args(f"del {int(key['id'])}"))
    assert board.check_api_key(conn, plain) is None


async def test_help_by_domain():
    _, bot, session = fresh()
    await layer.cmd_help(msg(bot, "/help"), args("сроки"))
    text = sent_texts(session)[-1]
    assert "/due 12" in text
    assert "/add @anna" not in text
    await layer.cmd_help(msg(bot, "/help"), args("чепуха"))
    assert "нет такой темы" in sent_texts(session)[-1]


# --- фаза: личная доска и распознавание скриншотов -----------------------


async def test_private_chat_gets_its_own_personal_board():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add", chat=PRIVATE), bot, args("личное"))
    areas = board.list_areas(conn, 1)
    assert len(areas) == 1
    assert areas[0]["name"] == "Личная"
    assert board.role_of(conn, 1, int(areas[0]["id"])) == "owner"
    boards = board.list_boards(conn, int(areas[0]["id"]))
    assert [b["name"] for b in boards] == ["Личная"]
    assert board.personal_board_id(conn, 1) == int(boards[0]["id"])


async def test_screenshot_is_saved_and_read_into_description(tmp_path, monkeypatch):
    conn, bot, session = fresh()
    monkeypatch.setenv("TGKANBAN_ATT_DIR", str(tmp_path))
    ocr.use_engine(lambda path: "текст с экрана")

    async def download(_bot: Bot, file_id: str) -> bytes:
        return b"png-bytes"

    monkeypatch.setattr(layer, "_download_file", download)
    try:
        await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
        photo = Message.model_construct(
            message_id=9,
            date=None,
            chat=CHAT,
            from_user=User.model_construct(id=1, username="ann", full_name="Анна Петрова"),
            caption="/attach 1",
            photo=[PhotoSize.model_construct(file_id="f1", file_unique_id="u1", width=900, height=600)],
        ).as_(bot)
        await layer.on_media(photo, bot)
        atts = board.attachments_of(conn, 1)
        assert atts
        assert atts[0]["local_path"]
        assert Path(atts[0]["local_path"]).read_bytes() == b"png-bytes"

        await layer.cmd_ocr(msg(bot, "/ocr 1"), bot, args("1"))
        assert "текст с экрана" in sent_texts(session)[-1]
        assert board.get_attachment(conn, int(atts[0]["id"]))["ocr_text"] == "текст с экрана"

        await layer.on_callback(callback(bot, f"do:ocr_apply:{int(atts[0]['id'])}:append"), bot)
        assert board.get_task(conn, 1)["description"] == "текст с экрана"
    finally:
        ocr.use_engine(None)


# --- фаза: планировщик -----------------------------------------------------


async def test_plan_command_sets_dates_by_links():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("сделать"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("вслед за"))
    with tx(conn):
        board.set_schedule(conn, 1, 1, duration_days=2)
        board.depend(conn, 2, 1, 1, lag_days=1)
    await layer.cmd_plan(msg(bot, "/plan"))
    text = sent_texts(session)[-1]
    assert "План ·" in text
    assert "<b>пересчитано:</b> 2 из 2" in text
    assert "#1" in text
    assert "#2" in text
    assert all(board.get_task(conn, i)["calc_start"] is not None for i in (1, 2))
    row = conn.execute("SELECT action FROM audit_log WHERE action = 'plan'").fetchone()
    assert row is not None
    assert row[0] == "plan"


async def test_baseline_command_snapshots_the_plan():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("сделать"))
    with tx(conn):
        board.set_schedule(conn, 1, 1, duration_days=2)
    await layer.cmd_baseline(msg(bot, "/baseline"))
    text = sent_texts(session)[-1]
    assert "Бейзлайн ·" in text
    assert "<b>зафиксировано:</b> 1 из 1" in text
    assert board.get_task(conn, 1)["baseline_start"] is not None
    row = conn.execute("SELECT action FROM audit_log WHERE action = 'baseline'").fetchone()
    assert row is not None
    assert row[0] == "baseline"


async def test_plan_command_needs_the_right_role():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("сделать"))
    await layer.cmd_plan(msg(bot, "/plan", user_id=2))
    assert "не позволяет" in sent_texts(session)[-1]
    assert board.get_task(conn, 1)["calc_start"] is None
    # без опоры расчёт не пишет: ни старта, ни длительности, ни предшественника
    await layer.cmd_plan(msg(bot, "/plan"))
    assert "<b>пересчитано:</b> 0 из 1" in sent_texts(session)[-1]

