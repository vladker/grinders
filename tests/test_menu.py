# Слой меню проверяется так же, как команды: кнопка -> текст -> борд.
# pyright: reportOptionalSubscript=false
from __future__ import annotations

from aiogram.methods import SendMessage
from test_bot import CHAT, args, callback, fresh, msg, sent_texts, slug_of

from tgkanban import board
from tgkanban import bot as layer
from tgkanban.db import connect, migrate, tx


async def test_menu_button_then_text_creates_task():
    conn, bot, _ = fresh()
    await layer.cmd_menu(msg(bot, "/menu"))
    await layer.on_callback(callback(bot, "ask:new"), bot)
    assert layer.flow_get(int(CHAT.id)) is not None
    await layer.on_text(msg(bot, "починить экспорт @ivan #отчётность"), bot)
    assert layer.flow_get(int(CHAT.id)) is None
    task = board.get_task(conn, 1)
    assert task["title"] == "починить экспорт"
    assert task["assignee_id"] == 2
    assert board.labels_of(conn, 1) == ["отчётность"]


async def test_menu_button_runs_command_without_text():
    _, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.on_callback(callback(bot, "do:show:queue"), bot)
    assert any("Очередь" in t for t in sent_texts(session))


async def test_menu_people_flow_grants_role():
    conn, bot, _ = fresh()
    await layer.cmd_menu(msg(bot, "/menu"))
    await layer.on_callback(callback(bot, "mn:people"), bot)
    await layer.on_callback(callback(bot, "ask:invite"), bot)
    assert layer.flow_get(int(CHAT.id))["action"] == "invite"
    await layer.on_text(msg(bot, "@ivan руководитель"), bot)
    area_id = int(board.board_for_chat(conn, -100042)["area_id"])
    invite_id = int(conn.execute("SELECT id FROM invites WHERE invitee_id = 2").fetchone()["id"])
    await layer._resolve_invite(callback(bot, f"ok:{invite_id}", 2), bot, invite_id, True)
    assert board.role_of(conn, 2, area_id) == "manager"


async def test_link_points_at_the_task():
    _, bot, session = fresh()
    layer.st().bot_username = "kanban_grinders_bot"
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.cmd_link(msg(bot, "/link"), bot, args("1"))
    links = [t for t in sent_texts(session) if "start=task-1" in t]
    assert links
    assert "https://t.me/kanban_grinders_bot?start=task-1" in links[0]


async def test_start_by_task_link_admits_a_stranger():
    _, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    conn = layer.st().conn
    area_id = int(board.board_for_chat(conn, -100042)["area_id"])
    assert board.role_of(conn, 777, area_id) is None
    await layer.cmd_start(msg(bot, "/start", user_id=777), bot, args("task-1"))
    assert board.role_of(conn, 777, area_id) == "member"
    assert any("дело" in t for t in sent_texts(session))


async def test_share_sends_the_card_into_personal_chat():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.cmd_share(msg(bot, "/share"), bot, args("1 @ivan"))
    chats = [call.chat_id for call in session.calls if isinstance(call, SendMessage)]
    assert 2 in chats
    area_id = int(board.board_for_chat(conn, -100042)["area_id"])
    assert board.role_of(conn, 2, area_id) == "member"


async def test_share_to_stranger_returns_a_link():
    _, bot, session = fresh()
    layer.st().bot_username = "kanban_bot"
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.cmd_share(msg(bot, "/share"), bot, args("1 @ghost"))
    assert any("start=task-1" in t for t in sent_texts(session))


async def test_group_member_becomes_area_member():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("дело"))
    await layer.cmd_mine(msg(bot, "/mine", user_id=2))
    area_id = int(board.board_for_chat(conn, -100042)["area_id"])
    assert board.role_of(conn, 2, area_id) == "member"


async def test_invite_person_the_bot_has_not_seen():
    conn = connect(":memory:")
    migrate(conn)
    board.ensure_user(conn, 1, "ann", "Анна")
    area = board.create_area(conn, "Проект", 1)
    inv = board.invite(conn, int(area["id"]), None, "member", 1, username="ghost")
    assert inv["invitee_username"] == "ghost"
    board.ensure_user(conn, 9, "ghost", "Призрак")
    found = board.invites_for(conn, 9)
    assert found
    assert found[0]["id"] == inv["id"]
    board.accept_invite(conn, int(inv["id"]), 9)
    assert board.role_of(conn, 9, int(area["id"])) == "member"


async def test_second_board_and_rebind():
    conn, bot, _ = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("первая"))
    await layer.cmd_board(msg(bot, "/board"), bot, args("create Общая"))
    await layer.cmd_board(msg(bot, "/board"), bot, args("use Общая"))
    await layer.cmd_add(msg(bot, "/add"), bot, args("вторая"))
    first = board.get_task(conn, 1)
    second = board.get_task(conn, 2)
    assert first["board_id"] != second["board_id"]
    assert slug_of(conn, 2) == "queue"
    bound = board.board_for_chat(conn, -100042)
    assert bound["name"] == "Общая"


async def test_plan_button_runs_the_same_handler_as_the_command():
    conn, bot, session = fresh()
    await layer.cmd_add(msg(bot, "/add"), bot, args("сделать"))
    with tx(conn):
        board.set_schedule(conn, 1, 1, duration_days=2)
    buttons = [b for row in layer.menu_tools().inline_keyboard for b in row]
    assert any((b.callback_data or "") == "do:plan" for b in buttons)
    await layer.on_callback(callback(bot, "do:plan"), bot)
    assert any("План ·" in t for t in sent_texts(session))
    assert board.get_task(conn, 1)["calc_start"] is not None
