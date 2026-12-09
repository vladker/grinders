from __future__ import annotations

import pytest

from tgkanban.board import (
    BadInput,
    Forbidden,
    NotFound,
    WipLimit,
    accept_invite,
    add_check,
    add_note,
    assign,
    block_task,
    checks_of,
    close_task,
    column_tasks,
    create_area,
    create_task,
    create_team,
    depend,
    digest,
    due_reminders,
    ensure_user,
    get_task,
    invite,
    members,
    mine,
    move_task,
    next_task,
    role_of,
    search,
    set_due,
    set_priority,
    set_role,
    set_wip,
    stale_tasks,
    toggle_check,
    undo_last,
)
from tgkanban.db import connect, migrate, schema_version, tx

ROOT, ANNA, BOB, VERA = 1, 2, 3, 4


@pytest.fixture
def conn():
    c = connect(":memory:")
    migrate(c)
    for uid, name in ((ROOT, "root"), (ANNA, "anna"), (BOB, "bob"), (VERA, "vera")):
        ensure_user(c, uid, name, name.title())
    with tx(c):
        area = create_area(c, "Разработка", ROOT)
        c.execute("INSERT INTO boards (area_id, name) VALUES (?, 'Основной')", (area["id"],))
        board_id = c.execute("SELECT id FROM boards WHERE area_id = ?", (area["id"],)).fetchone()["id"]
        from tgkanban.board import add_default_columns

        add_default_columns(c, board_id)
        c.execute("INSERT INTO chat_board (chat_id, board_id) VALUES (?, ?)", (-100123, board_id))
    return c


BOARD = 1


def test_migrations_are_versioned(conn):
    assert schema_version(conn) == 2
    assert conn.execute("SELECT COUNT(*) FROM flows").fetchone()[0] == 0
    assert "invitee_username" in [r[1] for r in conn.execute("PRAGMA table_info(invites)")]
    assert conn.execute("SELECT COUNT(*) FROM columns WHERE board_id = 1").fetchone()[0] == 6


def test_new_task_lands_in_queue_sorted_by_priority(conn):
    with tx(conn):
        low = create_task(conn, board_id=BOARD, actor_id=ROOT, title="мелочь", priority=0)
        hot = create_task(conn, board_id=BOARD, actor_id=ROOT, title="аврал", priority=3)
    order = [t["title"] for t in column_tasks(conn, hot["column_id"])]
    assert order == ["аврал", "мелочь"]
    top = next_task(conn, BOARD, ANNA)
    assert top is not None
    assert top["title"] == "аврал"
    assert low["column_id"] == hot["column_id"]


def test_wip_limit_blocks_fourth_task_in_doing(conn):
    ids = []
    for i in range(3):
        with tx(conn):
            t = create_task(conn, board_id=BOARD, actor_id=ROOT, title=f"задача {i}", assignee_id=ROOT)
            ids.append(t["id"])
    with tx(conn):
        for i in ids:
            move_task(conn, i, ROOT, to="doing")
    with tx(conn):
        extra = create_task(conn, board_id=BOARD, actor_id=ROOT, title="четвёртая")["id"]
    with tx(conn), pytest.raises(WipLimit):
        move_task(conn, extra, ROOT, to="doing")
    assert (
        len(column_tasks(conn, conn.execute("SELECT id FROM columns WHERE slug='doing'").fetchone()["id"]))
        == 3
    )


def test_wip_limit_can_be_raised_by_manager(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="много дела")["id"]
        set_wip(conn, BOARD, "doing", 5, ROOT)
        move_task(conn, t, ROOT, to="doing")
    assert (
        get_task(conn, t)["column_id"]
        == conn.execute("SELECT id FROM columns WHERE slug='doing'").fetchone()["id"]
    )


def test_blocked_column_requires_reason(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="ждем")["id"]
        with pytest.raises(BadInput):
            move_task(conn, t, ROOT, to="blocked")
        block_task(conn, t, ROOT, "ждём доступ к тестам")
    assert get_task(conn, t)["blocked_reason"] == "ждём доступ к тестам"


def test_closing_blocker_auto_unblocks_dependent(conn):
    with tx(conn):
        blocker = create_task(conn, board_id=BOARD, actor_id=ROOT, title="выдать доступ")["id"]
        waiting = create_task(conn, board_id=BOARD, actor_id=ROOT, title="тестировать")["id"]
        depend(conn, waiting, blocker, ROOT)
        block_task(conn, waiting, ROOT, "нет доступа")
        _, freed = close_task(conn, blocker, ROOT)
    assert [f["id"] for f in freed] == [waiting]
    q = conn.execute("SELECT id FROM columns WHERE slug='queue'").fetchone()["id"]
    assert get_task(conn, waiting)["column_id"] == q
    assert get_task(conn, waiting)["blocked_reason"] is None


def test_role_matrix_member_manager_viewer(conn):
    with tx(conn):
        for uid, role in ((ANNA, "member"), (BOB, "manager"), (VERA, "viewer")):
            conn.execute(
                "INSERT INTO area_members (area_id, user_id, role, joined_at) VALUES (1, ?, ?, 0)",
                (uid, role),
            )
        mine_task = create_task(conn, board_id=BOARD, actor_id=ANNA, title="своя")["id"]
        assign(conn, mine_task, ANNA, ANNA)
        # участник может двигать свою и чужую без исполнителя
        free = create_task(conn, board_id=BOARD, actor_id=ROOT, title="чужая без исполнителя")["id"]
        move_task(conn, free, ANNA, to="doing")
        move_task(conn, mine_task, ANNA, step=1)
        # участник не может двигать чужую занятую
        other = create_task(conn, board_id=BOARD, actor_id=BOB, title="занятая", assignee_id=BOB)["id"]
        with pytest.raises(Forbidden):
            move_task(conn, other, ANNA, to="review")
        # руководитель может
        move_task(conn, other, BOB, to="review")
        # наблюдатель не создаёт
        with pytest.raises(Forbidden):
            create_task(conn, board_id=BOARD, actor_id=VERA, title="нельзя")
    assert role_of(conn, ANNA, 1) == "member"


def test_invite_and_role_lifecycle(conn):
    with tx(conn):
        team = create_team(conn, 1, "Бэкенд", ROOT)
        inv = invite(conn, 1, VERA, "member", ROOT, team_id=team["id"])
    with tx(conn):
        accept_invite(conn, inv["id"], VERA)
    assert role_of(conn, VERA, 1) == "member"
    with tx(conn):
        set_role(conn, 1, VERA, "manager", ROOT)
    assert role_of(conn, VERA, 1) == "manager"
    with pytest.raises(Forbidden), tx(conn):
        set_role(conn, 1, BOB, "viewer", VERA)  # равный не понижает равного
    names = [(m["user_id"], m["role"]) for m in members(conn, 1)]
    assert (VERA, "manager") in names


def test_undo_reverts_move_priority_assignee(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="откати")["id"]
        start_col = get_task(conn, t)["column_id"]
        move_task(conn, t, ROOT, to="doing")
        set_priority(conn, t, ROOT, 3)
        assign(conn, t, ROOT, ANNA)
    assert undo_last(conn, ROOT).startswith(f"задача {t}")  # assign
    assert get_task(conn, t)["assignee_id"] is None
    assert undo_last(conn, ROOT).endswith("priority")
    assert get_task(conn, t)["priority"] == 1
    assert undo_last(conn, ROOT).endswith("move")
    assert get_task(conn, t)["column_id"] == start_col


def test_undo_of_create_deletes_task(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="лишняя")["id"]
    undo_last(conn, ROOT)
    with pytest.raises(NotFound):
        get_task(conn, t)


def test_due_reminders_not_duplicated(conn):
    ts = 1_000_000
    with tx(conn):
        soon = create_task(conn, board_id=BOARD, actor_id=ROOT, title="скоро")["id"]
        set_due(conn, soon, ROOT, ts + 3600)
        late = create_task(conn, board_id=BOARD, actor_id=ROOT, title="просрочено")["id"]
        set_due(conn, late, ROOT, ts - 3600)
    found = {k for _, k in due_reminders(conn, ts)}
    assert found == {"due24", "late"}
    from tgkanban.board import mark_reminder

    with tx(conn):
        for t, kind in due_reminders(conn, ts):
            mark_reminder(conn, int(t["id"]), kind, ts)
    assert due_reminders(conn, ts) == []
    assert {k for _, k in due_reminders(conn, ts + 2 * 86400)} == {"late"}


def test_search_mine_stale_digest(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="экспорт отчёта")["id"]
        assign(conn, t, ROOT, ANNA)
        add_note(conn, t, ROOT, "нужен csv")
        move_task(conn, t, ROOT, to="doing")
        add_check(conn, t, "проверить на трёх машинах")
        toggle_check(conn, t, 1)
    assert [x["id"] for x in search(conn, BOARD, "csv")] == [t]
    assert [x["id"] for x in mine(conn, ANNA)] == [t]
    assert stale_tasks(conn, BOARD, 5.0) == []
    assert stale_tasks(conn, BOARD, 0.0)[0]["column_name"] == "В работе"
    d = digest(conn, BOARD)
    assert d["counts"]["В работе"] == 1
    assert d["per_person"]["@anna"] == 1
    assert checks_of(conn, t)[0]["done"] == 1
