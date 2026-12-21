from __future__ import annotations

from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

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
    blockers_of,
    board_tasks,
    checks_of,
    close_task,
    close_theme,
    column_tasks,
    create_area,
    create_from_template,
    create_task,
    create_team,
    create_theme,
    depend,
    dependents_of,
    digest,
    due_reminders,
    ensure_user,
    get_task,
    helpers_of,
    invite,
    link_tasks,
    list_themes,
    mark_theme_asked,
    members,
    mine,
    move_task,
    next_task,
    notes_of,
    role_of,
    search,
    set_due,
    set_priority,
    set_role,
    set_task_theme,
    set_wip,
    stale_tasks,
    themes_finished,
    toggle_check,
    undo_last,
)
from tgkanban.db import connect, migrate, schema_version, tx

ROOT, ANNA, BOB, VERA = 1, 2, 3, 4
BOARD = 1
UTC = ZoneInfo("UTC")
NOW = 1_700_000_000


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
    assert schema_version(conn) == 4
    assert "mode" in [r[1] for r in conn.execute("PRAGMA table_info(feeds)")]
    assert "theme_id" in [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"themes", "task_helpers"} <= tables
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


def area_id_of(conn) -> int:
    return int(conn.execute("SELECT id FROM areas LIMIT 1").fetchone()["id"])


def test_task_template_fills_every_field(conn):
    with tx(conn):
        blocker = create_task(conn, board_id=BOARD, actor_id=ROOT, title="выдать доступ")
        set_role(conn, area_id_of(conn), BOB, "member", ROOT)
        topic = create_theme(conn, area_id=area_id_of(conn), actor_id=ROOT, title="Релиз 2.0")
        task = create_from_template(
            conn,
            board_id=BOARD,
            actor_id=ROOT,
            title="собрать сборку",
            description="нужен установщик на windows 10",
            assignee_id=ANNA,
            result_channel="почта",
            theme_id=int(topic["id"]),
            helpers=(BOB,),
            blocked_by=(int(blocker["id"]),),
        )
    assert task["description"] == "нужен установщик на windows 10"
    assert task["result_channel"] == "почта"
    assert task["assignee_id"] == ANNA
    assert task["theme_id"] == int(topic["id"])
    assert [h["tg_user_id"] for h in helpers_of(conn, int(task["id"]))] == [BOB]
    assert [b["id"] for b in blockers_of(conn, int(task["id"]))] == [int(blocker["id"])]
    assert [d["id"] for d in dependents_of(conn, int(blocker["id"]))] == [int(task["id"])]


def test_template_helper_must_belong_to_the_area(conn):
    with tx(conn), pytest.raises(BadInput):
        create_from_template(conn, board_id=BOARD, actor_id=ROOT, title="чужой помощник", helpers=(VERA,))


def test_link_tasks_directions(conn):
    with tx(conn):
        left = create_task(conn, board_id=BOARD, actor_id=ROOT, title="пила")
        right = create_task(conn, board_id=BOARD, actor_id=ROOT, title="молоток")
        link_tasks(conn, int(left["id"]), int(right["id"]), ROOT, "blocks")
    assert [d["id"] for d in dependents_of(conn, int(left["id"]))] == [int(right["id"])]
    with tx(conn), pytest.raises(BadInput):
        link_tasks(conn, int(right["id"]), int(left["id"]), ROOT, "blocked_by")


def test_cli_backup_and_restore(tmp_path):
    from tgkanban import cli

    first = str(tmp_path / "cli.sqlite")
    assert cli.main(["--database", first, "init"]) == 0
    live = connect(first)
    with tx(live):
        ensure_user(live, ROOT, "root", "Root")
        area = create_area(live, "Перенос", ROOT)
        live.execute("INSERT INTO boards (area_id, name) VALUES (?, 'Основной')", (area["id"],))
        made = int(live.execute("SELECT id FROM boards WHERE area_id = ?", (area["id"],)).fetchone()["id"])
        from tgkanban.board import add_default_columns

        add_default_columns(live, made)
        create_task(live, board_id=made, actor_id=ROOT, title="должна переехать")
    live.close()

    assert cli.main(["--database", first, "backup", str(tmp_path / "bk")]) == 0
    snapshot = sorted((tmp_path / "bk").iterdir())[-1]

    fresh = str(tmp_path / "fresh.sqlite")
    assert cli.main(["--database", fresh, "init"]) == 0
    assert cli.main(["--database", fresh, "restore", str(snapshot)]) == 0
    conn = connect(fresh)
    assert [t["title"] for t in board_tasks(conn, 1)] == ["должна переехать"]
    conn.close()


def test_backup_snapshot_roundtrip_and_picture(conn, tmp_path):
    from tgkanban import backup, boardpic

    with tx(conn):
        first = create_task(conn, board_id=BOARD, actor_id=ROOT, title="раз")
        add_note(conn, int(first["id"]), ROOT, "коммент раз")
        second = create_task(conn, board_id=BOARD, actor_id=ROOT, title="два")
        add_note(conn, int(second["id"]), ROOT, "коммент два")

    manifest = backup.dump(conn, tmp_path / "backups", tz=UTC, why="тест")
    assert manifest["counts"]["tasks"] == 2
    snapshot = Path(manifest["path"])
    assert (snapshot / "dump.json").exists()
    assert (snapshot / "manifest.json").exists()
    assert any(p.name.startswith("board-1-") and p.suffix == ".csv" for p in snapshot.iterdir())

    gone = backup.wipe(conn)
    assert gone["tasks"] == 2
    assert board_tasks(conn, BOARD) == []

    restored = backup.restore(conn, manifest["path"])
    assert restored["tasks"] == 2
    assert sorted(t["title"] for t in board_tasks(conn, BOARD)) == ["два", "раз"]
    bodies = [n["body"] for t in board_tasks(conn, BOARD) for n in notes_of(conn, int(t["id"]))]
    assert "коммент раз" in bodies
    assert "коммент два" in bodies

    root = tmp_path / "kept"
    for name in ("2026-01-01-000000", "2026-01-02-000000", "2026-01-03-000000"):
        (root / name).mkdir(parents=True)
    assert backup.prune(root, 2) == ["2026-01-01-000000"]

    picture = boardpic.draw_board(conn, BOARD, tmp_path / "board.png", UTC, NOW)
    image = Image.open(picture)
    assert image.format == "PNG"
    assert image.width > 400
    assert image.height > 150


def test_theme_question_when_its_tasks_are_done(conn):
    with tx(conn):
        topic = create_theme(conn, area_id=area_id_of(conn), actor_id=ROOT, title="Отчёт за год")
        first = create_task(conn, board_id=BOARD, actor_id=ROOT, title="собрать цифры")
        second = create_task(conn, board_id=BOARD, actor_id=ROOT, title="сверить")
        set_task_theme(conn, int(first["id"]), ROOT, int(topic["id"]))
        set_task_theme(conn, int(second["id"]), ROOT, int(topic["id"]))
    assert themes_finished(conn) == []
    with tx(conn):
        close_task(conn, int(first["id"]), ROOT)
    assert themes_finished(conn) == []
    with tx(conn):
        close_task(conn, int(second["id"]), ROOT)
    done = themes_finished(conn)
    assert [x["title"] for x in done] == ["Отчёт за год"]
    mark_theme_asked(conn, int(done[0]["id"]))
    assert themes_finished(conn) == []
    with tx(conn):
        closed = close_theme(conn, int(done[0]["id"]), ROOT)
    assert closed["status"] == "closed"
    assert closed["closed"] == 2
    assert list_themes(conn, area_id_of(conn)) == []
    assert [x["title"] for x in list_themes(conn, area_id_of(conn), "closed")] == ["Отчёт за год"]


def test_theme_color_is_deterministic_and_from_palette():
    from tgkanban import boardpic

    assert boardpic.theme_color(0) == boardpic.THEME_PALETTE[0]
    assert boardpic.theme_color(len(boardpic.THEME_PALETTE)) == boardpic.THEME_PALETTE[0]
    for theme_id in range(50):
        color = boardpic.theme_color(theme_id)
        assert color in boardpic.THEME_PALETTE
        assert color == boardpic.theme_color(theme_id)


def test_board_picture_theme_outline(conn, tmp_path):
    from tgkanban import boardpic

    with tx(conn):
        topic = create_theme(conn, area_id=area_id_of(conn), actor_id=ROOT, title="Релиз 2.0")
        themed = create_task(conn, board_id=BOARD, actor_id=ROOT, title="в тему")
        set_task_theme(conn, int(themed["id"]), ROOT, int(topic["id"]))
        plain = create_task(conn, board_id=BOARD, actor_id=ROOT, title="без темы")
        move_task(conn, int(plain["id"]), ROOT, to="doing")

    picture = boardpic.draw_board(conn, BOARD, tmp_path / "board.png", UTC, NOW)
    image = Image.open(picture).convert("RGB")
    # верхняя кромка карточки строки 0: колонка queue — индекс 1, doing — индекс 2
    top = boardpic.PAD + boardpic.HEAD_H + 10 + 1
    queue_x = boardpic.PAD + 1 * (boardpic.COL_W + boardpic.GAP) + boardpic.COL_W // 2
    doing_x = boardpic.PAD + 2 * (boardpic.COL_W + boardpic.GAP) + boardpic.COL_W // 2
    assert image.getpixel((queue_x, top)) == boardpic.theme_color(int(topic["id"]))
    assert image.getpixel((doing_x, top)) == boardpic.INK
