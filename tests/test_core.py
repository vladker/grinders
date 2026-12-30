from __future__ import annotations

import io
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook
from PIL import Image

from tgkanban import board as board_mod
from tgkanban import lifecycle
from tgkanban.board import (
    Archived,
    BadInput,
    Forbidden,
    NotFound,
    WipLimit,
    accept_invite,
    active_count,
    add_area_member,
    add_check,
    add_default_columns,
    add_helper,
    add_label,
    add_note,
    add_participant,
    add_spent,
    add_transition,
    archive_area,
    archive_board,
    archive_task,
    archived_tasks,
    area_counts,
    area_digest,
    assign,
    block_task,
    blockers_of,
    board_counts,
    board_tasks,
    bosses_of,
    check_api_key,
    checks_of,
    children_of,
    close_task,
    close_theme,
    column,
    column_tasks,
    create_api_key,
    create_area,
    create_board,
    create_from_template,
    create_label,
    create_subtask,
    create_task,
    create_team,
    create_theme,
    create_type,
    create_view,
    delete_area,
    delete_board,
    delete_check,
    delete_label,
    delete_note,
    delete_task,
    delete_team,
    delete_theme,
    delete_transition,
    delete_type,
    delete_view,
    depend,
    dependents_of,
    digest,
    due_reminders,
    duplicate_task,
    ensure_personal_board,
    ensure_user,
    export_xlsx,
    get_task,
    helpers_of,
    ics_export,
    import_tasks,
    invite,
    join_by_token,
    join_team,
    kick,
    labels_of,
    leave_area,
    leave_team,
    link_tasks,
    list_areas,
    list_boards,
    list_labels,
    list_templates,
    list_themes,
    list_transitions,
    list_types,
    list_views,
    long_blocked,
    mark_reminder,
    mark_theme_asked,
    members,
    mine,
    move_task,
    next_task,
    notes_of,
    on_vacation,
    open_tasks_by,
    parse_import,
    participants_of,
    personal_board_id,
    pick_column,
    rebind_chat,
    recurrence_catchup,
    remove_helper,
    remove_label,
    remove_participant,
    rename_area,
    rename_board,
    rename_label,
    rename_team,
    return_task,
    revoke_api_key,
    role_of,
    run_view,
    save_template,
    search,
    set_acceptance,
    set_description,
    set_due,
    set_estimate,
    set_guest_link,
    set_label_color,
    set_link_lag,
    set_priority,
    set_recurrence,
    set_role,
    set_schedule,
    set_setting,
    set_task_theme,
    set_task_type,
    set_theme_due,
    set_title,
    set_vacation,
    set_watch,
    set_wip,
    share_view,
    stale_alerts,
    stale_tasks,
    subtask_rollup,
    tasks_done_on,
    tasks_in_progress,
    team_role,
    themes_finished,
    toggle_check,
    transfer_owner,
    transfer_tasks,
    type_of,
    unarchive_area,
    unarchive_board,
    unarchive_task,
    undo_entry,
    undo_history,
    undo_last,
    unlink,
    use_template,
    watchers_of,
    weekly_stats,
)
from tgkanban.db import connect, migrate, now, schema_version, tx
from tgkanban.times import next_occurrence, parse_recurrence
from tgkanban.xlsxio import form_xlsx, rows_from_xlsx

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
    assert schema_version(conn) == 15
    assert "mode" in [r[1] for r in conn.execute("PRAGMA table_info(feeds)")]
    assert "theme_id" in [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]
    assert "recurrence" in [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]
    assert "planned_min" in [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]
    assert "parent_id" in [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]
    assert "start_at" in [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]
    assert "duration_days" in [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]
    assert "lag_days" in [r[1] for r in conn.execute("PRAGMA table_info(links)")]
    assert "accept_by_id" in [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]
    assert "guest_token" in [r[1] for r in conn.execute("PRAGMA table_info(boards)")]
    assert "due_at" in [r[1] for r in conn.execute("PRAGMA table_info(themes)")]
    assert "vacation" in [r[1] for r in conn.execute("PRAGMA table_info(area_members)")]
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"themes", "task_helpers"} <= tables
    assert conn.execute("SELECT COUNT(*) FROM flows").fetchone()[0] == 0
    assert "invitee_username" in [r[1] for r in conn.execute("PRAGMA table_info(invites)")]
    assert conn.execute("SELECT COUNT(*) FROM columns WHERE board_id = 1").fetchone()[0] == 6
    cols = {r[1] for r in conn.execute("PRAGMA table_info(attachments)")}
    assert {"local_path", "ocr_text"} <= cols
    plan_cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    assert {"calc_start", "calc_finish"} <= plan_cols
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'idx_tasks_calc'"
    ).fetchone() is not None


def test_personal_area_and_board_are_created_once(conn):
    """Личная доска — априори: человек в своей области владелец, повтор не создаёт копию."""
    with tx(conn):
        area_id, board_id, created = ensure_personal_board(conn, ANNA, ANNA)
    assert created
    assert conn.execute("SELECT name FROM areas WHERE id = ?", (area_id,)).fetchone()["name"] == "Личная"
    assert role_of(conn, ANNA, area_id) == "owner"
    assert personal_board_id(conn, ANNA) == board_id
    with tx(conn):
        again = ensure_personal_board(conn, ANNA, ANNA)
    assert (again[0], again[1]) == (area_id, board_id)
    assert again[2] is False
    assert conn.execute("SELECT COUNT(*) FROM boards WHERE name = 'Личная'").fetchone()[0] == 1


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


def test_heatmap_picture(conn, tmp_path):
    from tgkanban import boardpic

    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="сделано")["id"]
        close_task(conn, int(t), ROOT)
    with tx(conn):
        conn.execute("UPDATE tasks SET closed_at = ? WHERE id = ?", (NOW - 3600, int(t)))

    picture = boardpic.draw_heatmap(conn, BOARD, tmp_path / "heat.png", UTC, NOW)
    image = Image.open(picture).convert("RGB")
    assert image.width == boardpic.PAD * 2 + boardpic.HEAT_WEEKS * (boardpic.HEAT_CELL + boardpic.HEAT_GAP)
    today = datetime.fromtimestamp(NOW, UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    monday = today - timedelta(days=today.weekday() + 7 * (boardpic.HEAT_WEEKS - 1))
    week = (today - monday).days // 7
    x = boardpic.PAD + week * (boardpic.HEAT_CELL + boardpic.HEAT_GAP)
    y = boardpic.PAD + 44 + today.weekday() * (boardpic.HEAT_CELL + boardpic.HEAT_GAP)
    assert image.getpixel((x + 4, y + boardpic.HEAT_CELL - 4)) == boardpic.heat_color(1.0)


# --- v5: жизненный цикл задачи и её спутников --------------------------


def test_wip_checked_on_create_without_assignee(conn):
    with tx(conn):
        set_wip(conn, BOARD, "queue", 2, ROOT)
        create_task(conn, board_id=BOARD, actor_id=ROOT, title="раз")
        create_task(conn, board_id=BOARD, actor_id=ROOT, title="два")
        with pytest.raises(WipLimit):
            create_task(conn, board_id=BOARD, actor_id=ROOT, title="три")


def test_depend_cycle_guard_and_unlink(conn):
    with tx(conn):
        first = create_task(conn, board_id=BOARD, actor_id=ROOT, title="первая")["id"]
        second = create_task(conn, board_id=BOARD, actor_id=ROOT, title="вторая")["id"]
        depend(conn, first, second, ROOT)
        with pytest.raises(BadInput):
            depend(conn, second, first, ROOT)
        _, left = unlink(conn, first, second, ROOT)
    assert left is True
    assert blockers_of(conn, first) == []
    assert dependents_of(conn, second) == []


def test_due_change_resets_reminders(conn):
    from tgkanban.board import mark_reminder

    ts = 1_000_000
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="срок")["id"]
        set_due(conn, t, ROOT, ts + 3600)
    mark_reminder(conn, t, "due24", ts)
    with tx(conn):
        set_due(conn, t, ROOT, None)
    assert conn.execute("SELECT COUNT(*) FROM reminders WHERE task_id = ?", (t,)).fetchone()[0] == 0


def test_undo_restores_task_with_children(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="ценная", labels=("важное",))["id"]
        add_note(conn, t, ROOT, "детали")
        add_check(conn, t, "пункт", actor_id=ROOT)
        delete_task(conn, t, ROOT)
    with pytest.raises(NotFound):
        get_task(conn, t)
    note = undo_last(conn, ROOT)
    assert note.startswith("задача")
    restored = int(note.split()[-1])
    assert get_task(conn, restored)["title"] == "ценная"
    assert labels_of(conn, restored) == ["важное"]
    assert [c["text"] for c in checks_of(conn, restored)] == ["пункт"]
    assert [n["body"] for n in notes_of(conn, restored)] == ["детали"]


def test_note_and_check_delete_rights(conn):
    with tx(conn):
        conn.execute(
            "INSERT INTO area_members (area_id, user_id, role, joined_at) VALUES (1, ?, 'member', 0)",
            (ANNA,),
        )
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="задача")["id"]
        rec = add_note(conn, t, ROOT, "запись корня")
        add_check(conn, t, "снятый пункт", actor_id=ROOT)
        with pytest.raises(Forbidden):
            delete_note(conn, int(rec["id"]), ANNA)  # чужая заметка — не для участника
        with pytest.raises(Forbidden):
            delete_check(conn, t, 1, ANNA)
    with tx(conn):
        delete_note(conn, int(rec["id"]), ROOT)
        delete_check(conn, t, 1, ROOT)
    assert notes_of(conn, t) == []
    assert checks_of(conn, t) == []


# --- v5: словарь ярлыков -------------------------------------------------


def test_label_dictionary_colors_and_prune(conn):
    area = area_id_of(conn)
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="раз", labels=("самородок",))["id"]
        made = create_label(conn, area, "Срочное", ROOT)
    assert [x["name"] for x in list_labels(conn, area)] == ["самородок", "срочное"]
    with tx(conn):
        rename_label(conn, int(made["id"]), "Критичное", ROOT)
        set_label_color(conn, int(made["id"]), "🔴", ROOT)
        with pytest.raises(BadInput):
            set_label_color(conn, int(made["id"]), "розовый", ROOT)
        remove_label(conn, t, "самородок", ROOT)
    assert [x["name"] for x in list_labels(conn, area)] == ["критичное"]  # пустой неявный ушёл
    with pytest.raises(Forbidden), tx(conn):
        create_label(conn, area, "не для гостя", BOB)
    with tx(conn):
        gone = delete_label(conn, int(made["id"]), ROOT)
    assert gone["name"] == "критичное"
    assert list_labels(conn, area) == []


def test_remove_label_needs_task_rights(conn):
    with tx(conn):
        conn.execute(
            "INSERT INTO area_members (area_id, user_id, role, joined_at) VALUES (1, ?, 'member', 0)",
            (ANNA,),
        )
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="корневая", assignee_id=ROOT)["id"]
        add_label(conn, t, "метка", ROOT)
        with pytest.raises(Forbidden):
            remove_label(conn, t, "метка", ANNA)
    assert labels_of(conn, t) == ["метка"]


# --- v5: люди и команды ---------------------------------------------------


def test_people_leave_kick_and_transfer(conn):
    with tx(conn):
        inv = invite(conn, 1, BOB, "member", ROOT)
        accept_invite(conn, inv["id"], BOB)
        inv = invite(conn, 1, VERA, "viewer", ROOT)
        accept_invite(conn, inv["id"], VERA)
        set_role(conn, 1, BOB, "manager", ROOT)
        with pytest.raises(Forbidden):
            kick(conn, 1, BOB, ROOT)  # владельца не выселяют
        kick(conn, 1, BOB, VERA)
        leave_area(conn, 1, BOB, BOB)
    assert role_of(conn, VERA, 1) is None
    assert role_of(conn, BOB, 1) is None
    with tx(conn):
        add_area_member(conn, 1, BOB, "member", ROOT)
        transfer_owner(conn, 1, BOB, ROOT)
    assert role_of(conn, BOB, 1) == "owner"
    assert role_of(conn, ROOT, 1) == "admin"


def test_team_role_cap_and_lifecycle(conn):
    with tx(conn):
        inv = invite(conn, 1, BOB, "manager", ROOT)
        accept_invite(conn, inv["id"], BOB)
        team = create_team(conn, 1, "Бэкенд", ROOT)
        join_team(conn, int(team["id"]), ROOT, BOB, "manager")
    assert team_role(conn, int(team["id"]), BOB) == "manager"
    with pytest.raises(Forbidden), tx(conn):
        join_team(conn, int(team["id"]), ROOT, BOB, "admin")  # выше роли в области нельзя
    with tx(conn):
        made = rename_team(conn, int(team["id"]), "Фронт", ROOT)
        leave_team(conn, int(team["id"]), BOB, BOB)
    assert made["name"] == "Фронт"
    assert team_role(conn, int(team["id"]), BOB) is None
    assert role_of(conn, BOB, 1) == "manager"  # роль в области выход из команды не трогает
    with tx(conn):
        assert delete_team(conn, int(team["id"]), ROOT) == "Фронт"
    assert conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0] == 0


# --- v5: области и доски ---------------------------------------------------


def test_area_rename_archive_delete(conn):
    area = area_id_of(conn)
    with tx(conn):
        rename_area(conn, area, "Новая команда", ROOT)
        archive_area(conn, area, ROOT)
    assert [a["name"] for a in list_areas(conn, ROOT)] == []
    assert [a["name"] for a in list_areas(conn, ROOT, include_archived=True)] == ["Новая команда"]
    with pytest.raises(Archived), tx(conn):
        create_task(conn, board_id=BOARD, actor_id=ROOT, title="в архиве нельзя")
    assert board_tasks(conn, BOARD) == []  # читать архив можно
    with tx(conn):
        unarchive_area(conn, area, ROOT)
        create_task(conn, board_id=BOARD, actor_id=ROOT, title="одна")
        assert area_counts(conn, area)["tasks"] == 1
        gone = delete_area(conn, area, ROOT)
    assert gone["counts"]["tasks"] == 1
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM boards").fetchone()[0] == 0


def test_board_archive_rename_delete(conn):
    area = area_id_of(conn)
    with tx(conn):
        second = create_board(conn, area, "Вторая", ROOT)
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="на переезде")["id"]
        archive_board(conn, int(second["id"]), ROOT)
        with pytest.raises(Archived):
            create_task(conn, board_id=int(second["id"]), actor_id=ROOT, title="нельзя")
        unarchive_board(conn, int(second["id"]), ROOT)
        create_task(conn, board_id=int(second["id"]), actor_id=ROOT, title="можно")
        with pytest.raises(BadInput):
            delete_board(conn, BOARD, ROOT)  # чат ведёт эту доску
        rename_board(conn, int(second["id"]), "Запас", ROOT)
        rebind_chat(conn, -100123, int(second["id"]), ROOT)
        assert board_counts(conn, BOARD)["tasks"] == 1
        gone = delete_board(conn, BOARD, ROOT)
    assert gone["counts"]["tasks"] == 1
    assert [b["name"] for b in list_boards(conn, area)] == ["Запас"]
    with pytest.raises(NotFound):
        get_task(conn, t)


def test_theme_delete_only_empty(conn):
    area = area_id_of(conn)
    with tx(conn):
        empty = create_theme(conn, area_id=area, actor_id=ROOT, title="Пустая")
        other = create_theme(conn, area_id=area, actor_id=ROOT, title="Ещё пустая")
        full = create_theme(conn, area_id=area, actor_id=ROOT, title="Занятая")
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="в теме")["id"]
        set_task_theme(conn, t, ROOT, int(full["id"]))
        with pytest.raises(BadInput):
            delete_theme(conn, int(full["id"]), ROOT)
        with pytest.raises(Forbidden):
            delete_theme(conn, int(other["id"]), BOB)  # не создатель и не админ
    with tx(conn):
        gone = delete_theme(conn, int(empty["id"]), ROOT)
    assert gone["title"] == "Пустая"


def test_participants_on_task(conn):
    with tx(conn):
        conn.execute(
            "INSERT INTO area_members (area_id, user_id, role, joined_at) VALUES (1, ?, 'member', 0)",
            (ANNA,),
        )
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="общая")["id"]
        add_participant(conn, t, ROOT, ANNA, "watcher")
        with pytest.raises(BadInput):
            add_participant(conn, t, ROOT, VERA, "watcher")  # человека нет в области
    assert {(p["user_id"], p["role"]) for p in participants_of(conn, t)} == {(ANNA, "watcher")}
    with tx(conn):
        remove_participant(conn, t, ANNA, ANNA)  # уходит сам
    assert participants_of(conn, t) == []
    assert len(participants_of(conn, t, include_removed=True)) == 1
    with tx(conn):
        add_participant(conn, t, ROOT, ANNA, "requester")  # строка оживает
    assert participants_of(conn, t)[0]["role"] == "requester"


def test_saved_view_share_and_run(conn):
    area = area_id_of(conn)
    with tx(conn):
        conn.execute(
            "INSERT INTO area_members (area_id, user_id, role, joined_at) VALUES (1, ?, 'member', 0)",
            (ANNA,),
        )
        mine_task = create_task(conn, board_id=BOARD, actor_id=ROOT, title="моя", assignee_id=ROOT)["id"]
        create_task(conn, board_id=BOARD, actor_id=ROOT, title="чужая", assignee_id=ANNA)
        made = create_view(conn, area, ROOT, "мои открытые", {"assignee_id": ROOT})
        share_view(conn, int(made["id"]), ROOT, ANNA)
    assert [t["id"] for t in run_view(conn, int(made["id"]), ROOT)] == [mine_task]
    assert any(int(x["id"]) == int(made["id"]) for x in list_views(conn, area, ANNA))
    with pytest.raises(Forbidden), tx(conn):
        create_view(conn, area, VERA, "гостевой", {})  # гость фильтры не создаёт
    with pytest.raises(BadInput), tx(conn):
        create_view(conn, area, ROOT, "кривой", {"цвет": "красный"})
    with tx(conn):
        delete_view(conn, int(made["id"]), ROOT)
    assert list_views(conn, area, ROOT) == []


# --- фаза 1: архив задач и выбор отмены ---------------------------------


def test_task_archive_hides_it_everywhere(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="утомила", assignee_id=ROOT)["id"]
        queue_col = int(get_task(conn, t)["column_id"])
        archive_task(conn, t, ROOT)
    assert get_task(conn, t)["archived_at"] is not None
    assert column_tasks(conn, queue_col) == []
    assert board_tasks(conn, BOARD) == []
    assert mine(conn, ROOT) == []
    assert search(conn, BOARD, "утомила") == []
    assert next_task(conn, BOARD, ANNA) is None
    assert due_reminders(conn, NOW) == []
    assert [int(x["id"]) for x in archived_tasks(conn, BOARD)] == [t]
    with pytest.raises(BadInput), tx(conn):
        archive_task(conn, t, ROOT)
    with tx(conn):
        unarchive_task(conn, t, ROOT)
    assert [int(x["id"]) for x in board_tasks(conn, BOARD)] == [t]


def test_undo_history_and_specific_entry(conn):
    with tx(conn):
        first = create_task(conn, board_id=BOARD, actor_id=ROOT, title="раз")["id"]
        second = create_task(conn, board_id=BOARD, actor_id=ROOT, title="два")["id"]
    steps = undo_history(conn, ROOT)
    assert [s["task_id"] for s in steps] == [second, first]
    assert {s["title"] for s in steps} == {"раз", "два"}
    with tx(conn):
        note = undo_entry(conn, ROOT, steps[1]["id"])  # откат самого старого create
    assert "удалена" in note
    with pytest.raises(NotFound):
        get_task(conn, first)
    assert get_task(conn, second)["title"] == "два"
    with pytest.raises(BadInput):
        undo_entry(conn, ROOT, steps[1]["id"])  # шаг уже отменён
    with pytest.raises(NotFound):
        undo_entry(conn, ANNA, steps[0]["id"])  # чужой шаг не отменяют


def test_view_archived_filter(conn):
    area = area_id_of(conn)
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="архивная", assignee_id=ROOT)["id"]
        plain = create_view(conn, area, ROOT, "мои", {"assignee_id": ROOT})
        archive_task(conn, t, ROOT)
    assert run_view(conn, int(plain["id"]), ROOT) == []
    with tx(conn):
        deep = create_view(conn, area, ROOT, "глубокий", {"assignee_id": ROOT, "archived": True})
    assert [int(x["id"]) for x in run_view(conn, int(deep["id"]), ROOT)] == [t]


# --- фаза 2: повторы задач и вехи тем -----------------------------------


def test_recurrence_rules():
    assert parse_recurrence("каждый пн") == "неделя:1"
    assert parse_recurrence("каждые 3 дня") == "дни:3"
    assert parse_recurrence("по будням") == "будни"
    assert parse_recurrence("каждый месяц") == "месяц"
    assert parse_recurrence("нет") is None
    with pytest.raises(ValueError):
        parse_recurrence("как-то так")
    friday = int(datetime(2026, 12, 25, 10, 0, tzinfo=UTC).timestamp())
    after = next_occurrence("будни", friday, UTC)
    assert datetime.fromtimestamp(after, UTC).date() == date(2026, 12, 28)  # понедельник
    after = next_occurrence("неделя:3", friday, UTC)
    assert datetime.fromtimestamp(after, UTC).date() == date(2026, 12, 30)  # среда
    jan31 = int(datetime(2026, 1, 31, 9, 30, tzinfo=UTC).timestamp())
    after = next_occurrence("месяц", jan31, UTC)
    assert datetime.fromtimestamp(after, UTC).date() == date(2026, 2, 28)  # 31 февраля не бывает


def test_recurring_task_respawns_on_close(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="статистика", labels=("ежевка",))["id"]
        set_recurrence(conn, t, ROOT, "каждый день")
        close_task(conn, t, ROOT)
    assert get_task(conn, t)["closed_at"] is not None
    alive = [x for x in board_tasks(conn, BOARD) if x["title"] == "статистика"]
    assert len(alive) == 1
    born = alive[0]
    assert int(born["id"]) != int(t)
    assert born["due_at"] is not None
    assert born["recurrence"] == "день"
    assert born["assignee_id"] is None
    assert labels_of(conn, int(born["id"])) == ["ежевка"]
    with tx(conn):  # второе закрытие не множит серию
        close_task(conn, int(born["id"]), ROOT)
        assert len([x for x in board_tasks(conn, BOARD) if x["title"] == "статистика"]) == 1


def test_recurrence_catchup_after_lost_instance(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="протокол")["id"]
        set_recurrence(conn, t, ROOT, "каждый день")
        close_task(conn, t, ROOT)
    assert recurrence_catchup(conn, now() + 10 * 86400) == 0  # живой экземпляр есть
    with tx(conn):
        born = next(x for x in board_tasks(conn, BOARD) if x["title"] == "протокол")
        delete_task(conn, int(born["id"]), ROOT)
    assert recurrence_catchup(conn, now() + 10 * 86400) == 1
    assert len([x for x in board_tasks(conn, BOARD) if x["title"] == "протокол"]) == 1


def test_theme_due_milestone(conn):
    area = area_id_of(conn)
    with tx(conn):
        made = create_theme(conn, area_id=area, actor_id=ROOT, title="Релиз 2.0")
        set_theme_due(conn, int(made["id"]), ROOT, 1_800_000_000)
    assert theme_row_due(conn, int(made["id"])) == 1_800_000_000
    with pytest.raises(Forbidden), tx(conn):
        set_theme_due(conn, int(made["id"]), BOB, 1_900_000_000)
    with tx(conn):
        set_theme_due(conn, int(made["id"]), ROOT, None)
    assert theme_row_due(conn, int(made["id"])) is None


def theme_row_due(conn, theme_id: int):
    return conn.execute("SELECT due_at FROM themes WHERE id = ?", (theme_id,)).fetchone()[0]


# --- фаза 6: вебхуки и ключи API -----------------------------------------


def test_webhook_queue_and_backoff(conn):
    prev = board_mod.EVENT_HOOK
    board_mod.EVENT_HOOK = None  # очереди без авто-хука: событие ставим руками
    try:
        with tx(conn):
            hook = lifecycle.create_webhook(conn, 1, ROOT, "https://example.com/x", "create,close")
            t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="дело")["id"]
            lifecycle.queue_webhooks(conn, int(t), "create")
            lifecycle.queue_webhooks(conn, int(t), "move")  # не подписан
    finally:
        board_mod.EVENT_HOOK = prev
    assert len(lifecycle.pending_deliveries(conn, 10)) == 1
    row = lifecycle.pending_deliveries(conn, 10)[0]
    assert row["payload"]["task"]["title"] == "дело"
    for _ in range(4):
        lifecycle.mark_delivery(conn, int(row["id"]), ok=False, error="таймаут")
    conn.execute("UPDATE webhook_deliveries SET next_attempt_at = 0")
    assert lifecycle.pending_deliveries(conn, 10)  # отладка: следующий заход наступил
    lifecycle.mark_delivery(conn, int(row["id"]), ok=False, error="таймаут")
    dead = conn.execute("SELECT status FROM webhook_deliveries WHERE id = ?", (int(row["id"]),)).fetchone()
    assert dead["status"] == "dead_letter"
    with tx(conn):
        lifecycle.delete_webhook(conn, int(hook["id"]), ROOT)
    with tx(conn):
        lifecycle.queue_webhooks(conn, int(t), "close")
    assert lifecycle.pending_deliveries(conn, 10) == []


def test_api_keys_roundtrip(conn):
    with tx(conn):
        made, plain = create_api_key(conn, 1, ROOT, "Superset")
    assert plain.startswith("tgk_")
    key = check_api_key(conn, plain)
    assert key is not None
    assert key["scopes"] == "read"
    assert check_api_key(conn, plain + "?") is None
    with tx(conn):
        assert revoke_api_key(conn, int(made["id"]), ROOT) == "Superset"
    assert check_api_key(conn, plain) is None


# --- возврат задачи выдавшему -------------------------------------------


def test_return_task_executor_to_creator(conn):
    with tx(conn):
        inv = invite(conn, 1, ANNA, "member", ROOT)
        accept_invite(conn, int(inv["id"]), ANNA)
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="не твоё")["id"]
        assign(conn, int(t), ROOT, ANNA)
        move_task(conn, int(t), ANNA, to="doing")
    with tx(conn):
        made, moved = return_task(conn, int(t), ANNA, "нужен доступ к стенду")
    assert int(made["assignee_id"]) == ROOT
    assert moved is True
    assert column(conn, int(made["column_id"]))["slug"] == "queue"
    notes = notes_of(conn, int(t))
    assert notes
    assert "стенду" in str(notes[-1]["body"])


def test_return_task_third_party_needs_power(conn):
    with tx(conn):
        inv = invite(conn, 1, ANNA, "member", ROOT)
        accept_invite(conn, int(inv["id"]), ANNA)
        inv = invite(conn, 1, BOB, "member", ROOT)
        accept_invite(conn, int(inv["id"]), BOB)
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="чужое")["id"]
        assign(conn, int(t), ROOT, ANNA)
    with pytest.raises(Forbidden), tx(conn):
        return_task(conn, int(t), BOB)


def test_open_tasks_by_member(conn):
    with tx(conn):
        inv = invite(conn, 1, ANNA, "member", ROOT)
        accept_invite(conn, int(inv["id"]), ANNA)
        hers = create_task(conn, board_id=BOARD, actor_id=ROOT, title="её")["id"]
        also = create_task(conn, board_id=BOARD, actor_id=ROOT, title="тоже её")["id"]
        his = create_task(conn, board_id=BOARD, actor_id=ROOT, title="моё")["id"]
        assign(conn, int(hers), ROOT, ANNA)
        assign(conn, int(also), ROOT, ANNA)
        assign(conn, int(his), ROOT, ROOT)
        close_task(conn, int(also), ROOT)
    ids = [int(t["id"]) for t in open_tasks_by(conn, 1, ANNA)]
    assert ids == [int(hers)]


def test_quiet_windows():
    def ts(day: int, hour: int) -> int:
        return int(datetime(2026, 12, day, hour, 0, tzinfo=UTC).timestamp())

    assert lifecycle.quiet(ts(26, 12), UTC)  # суббота днём
    assert lifecycle.quiet(ts(27, 23), UTC)  # воскресенье
    assert lifecycle.quiet(ts(23, 23), UTC)  # ночь среды
    assert lifecycle.quiet(ts(24, 3), UTC)  # предутренний час
    assert not lifecycle.quiet(ts(23, 12), UTC)  # рабочий день
    assert not lifecycle.quiet(ts(28, 9), UTC)  # утро понедельника — уже рабочее


def test_quiet_hours_are_configurable(conn):
    def ts(day: int, hour: int) -> int:
        return int(datetime(2026, 12, day, hour, 0, tzinfo=UTC).timestamp())

    with tx(conn):
        set_setting(conn, "quiet_hours", "20-08")
    assert lifecycle.quiet(ts(23, 21), UTC, conn)
    assert not lifecycle.quiet(ts(23, 19), UTC, conn)  # окно сдвинулось на 20:00
    with tx(conn):
        set_setting(conn, "quiet_hours", "off")
    assert not lifecycle.quiet(ts(23, 23), UTC, conn)  # ночной тишины нет
    assert lifecycle.quiet(ts(26, 12), UTC, conn)  # выходные тихие всегда
    with tx(conn):
        set_setting(conn, "quiet_hours", "12-14")
    assert lifecycle.quiet(ts(23, 13), UTC, conn)  # дневное окно тоже умеет
    assert not lifecycle.quiet(ts(23, 23), UTC, conn)


def test_boss_report_queries(conn):
    with tx(conn):
        inv = invite(conn, 1, ANNA, "member", ROOT)
        accept_invite(conn, int(inv["id"]), ANNA)
        mgr = invite(conn, 1, BOB, "manager", ROOT)
        accept_invite(conn, int(mgr["id"]), BOB)
        q = create_task(conn, board_id=BOARD, actor_id=ROOT, title="в очереди")["id"]
        w = create_task(conn, board_id=BOARD, actor_id=ROOT, title="в работе")["id"]
        d = create_task(conn, board_id=BOARD, actor_id=ROOT, title="сделана")["id"]
        assign(conn, int(w), ROOT, ANNA)
        move_task(conn, int(w), ROOT, to="doing")
        close_task(conn, int(d), ROOT)
    assert sorted(bosses_of(conn, 1)) == sorted([ROOT, BOB])
    in_work = [t["title"] for t in tasks_in_progress(conn, BOARD)]
    assert in_work == ["в работе"]
    ts_now = now()
    today = tasks_done_on(conn, BOARD, ts_now - 3600, ts_now + 3600)
    assert [t["title"] for t in today] == ["сделана"]
    assert tasks_done_on(conn, BOARD, ts_now + 10, ts_now + 3600) == []
    assert q  # очередь в отчётах не светится


# --- правки задачи и подписка ------------------------------------------


def test_rename_and_description_undo(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="старое имя")["id"]
        set_title(conn, int(t), ROOT, "новое имя")
        set_description(conn, int(t), ROOT, "что сделать")
    assert get_task(conn, int(t))["title"] == "новое имя"
    undo_last(conn, ROOT)  # снимает описание
    assert get_task(conn, int(t))["description"] is None
    undo_last(conn, ROOT)  # снимает переименование
    assert get_task(conn, int(t))["title"] == "старое имя"
    with tx(conn):
        try:
            set_title(conn, int(t), ROOT, "   ")
            raise AssertionError("пустой заголовок обязан отклоняться")
        except BadInput:
            pass


def test_watchers_auto_and_notices(conn):
    prev = board_mod.EVENT_HOOK
    board_mod.EVENT_HOOK = lambda c, tid, action: lifecycle.queue_watch_notices(c, tid, action)
    try:
        with tx(conn):
            inv = invite(conn, 1, ANNA, "member", ROOT)
            accept_invite(conn, int(inv["id"]), ANNA)
            mgr = invite(conn, 1, BOB, "manager", ROOT)
            accept_invite(conn, int(mgr["id"]), BOB)
            t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="слежу")["id"]
            set_acceptance(conn, int(t), ROOT, ANNA)  # приёмщик подписывается сам
            set_watch(conn, int(t), BOB, True)  # остальные — кнопкой «🔔 следить» или /watch
        assert sorted(watchers_of(conn, int(t))) == sorted([ROOT, ANNA, BOB])
        with tx(conn):
            add_note(conn, int(t), BOB, "появился доступ")
            move_task(conn, int(t), ANNA, to="done")  # закрытие проходит через приёмку ANNA
        notes = [
            dict(r)
            for r in conn.execute("SELECT user_id, kind, payload FROM notifications WHERE kind = 'watch'")
        ]
        closed = [n for n in notes if '"what": "closed"' in n["payload"]]
        assert {n["user_id"] for n in notes} == {ROOT, ANNA, BOB}
        assert {n["user_id"] for n in closed} == {ROOT, BOB}  # автор и подписант; приёмщик — не сам себе
        assert any('"what": "closed"' in n["payload"] for n in notes)
        with tx(conn):
            set_watch(conn, int(t), ROOT, False)
        assert ROOT not in watchers_of(conn, int(t))
    finally:
        board_mod.EVENT_HOOK = prev


# --- обзоры: область целиком и неделя цифрами ---------------------------


def test_area_digest_and_weekly(conn):
    with tx(conn):
        conn.execute("INSERT INTO boards (area_id, name) VALUES (1, 'Вторая')")
        b2 = int(conn.execute("SELECT id FROM boards WHERE name = 'Вторая'").fetchone()["id"])
        add_default_columns(conn, b2)
        a = create_task(conn, board_id=BOARD, actor_id=ROOT, title="просрочено")["id"]
        set_due(conn, int(a), ROOT, now() - 3600)
        b = create_task(conn, board_id=BOARD, actor_id=ROOT, title="в блоке")["id"]
        block_task(conn, int(b), ROOT, "ждём сервер")
        c = create_task(conn, board_id=b2, actor_id=ROOT, title="закрыта")["id"]
        tp = create_type(conn, 1, ROOT, "Отчёт")
        set_task_type(conn, int(c), ROOT, int(tp["id"]))
        set_estimate(conn, int(c), ROOT, 60)
        add_spent(conn, int(c), ROOT, 90)
        close_task(conn, int(c), ROOT)
    data = area_digest(conn, 1)
    assert data["total"] == {"open": 2, "late": 1, "blocked": 1, "closed24": 1}
    assert {b["name"] for b in data["boards"]} == {"Основной", "Вторая"}
    w = weekly_stats(conn, 1, now() - 7 * 86400, now() + 60)
    assert w["closed"] == 1
    assert w["late"] == 1
    assert w["by_type"][0]["name"] == "Отчёт"
    assert w["by_type"][0]["est"] == 60
    assert w["by_type"][0]["sp"] == 90
    assert w["median_span"] is not None


# --- импорт CSV ----------------------------------------------------------


def test_parse_import_and_skips(conn):
    with tx(conn):
        inv = invite(conn, 1, ANNA, "member", ROOT)
        accept_invite(conn, int(inv["id"]), ANNA)
    csv_text = (
        "задача;исполнитель;ярлыки;приоритет;срок;колонка\n"
        "покрасить;@anna;#dom,красота;высокий;12.12;Очередь\n"
        "починить;нет-кого;;;завтра;\n"
        ";;;\n"
        "без колонки;@anna;;обычный;;кукуруза\n"
    )
    rows = parse_import(csv_text)
    assert len(rows) == 3
    created, updated, skipped = import_tasks(conn, BOARD, ROOT, rows, UTC)
    assert created == 1
    assert updated == 0
    assert [t["title"] for t in board_tasks(conn, BOARD)] == ["покрасить"]
    assert len(skipped) == 2  # нет такого человека + нет такой колонки
    # круг через /export csv: английская шапка, epoch-срок, исполнитель по username.
    # id в шапке — это update-by-ID: строка обновляет задачу 1, а не создаёт новую
    eng = (
        "id;title;column;priority;assignee;labels;due_at;created_at;closed_at\n"
        "1;экспорт;Очередь;обычный;anna;hotfix;1766000000;1765000000;\n"
    )
    created2, updated2, skipped2 = import_tasks(conn, BOARD, ROOT, parse_import(eng), UTC)
    assert created2 == 0
    assert updated2 == 1
    assert skipped2 == []
    rows_now = board_tasks(conn, BOARD)
    assert [x["title"] for x in rows_now] == ["экспорт"]  # ту же задачу переименовало
    t = rows_now[0]
    assert int(t["assignee_id"]) == ANNA
    assert int(t["due_at"]) == 1766000000


def test_import_plan_fields_checklist_and_links(conn):
    """Импорт новой формы: график, оценка, чек-лист, подзадачи, связи номерами строк с лагом."""
    with tx(conn):
        inv = invite(conn, 1, ANNA, "member", ROOT)
        accept_invite(conn, int(inv["id"]), ANNA)
    text = (
        "№;задача;исполнитель;старт;длительность, раб.дн;оценка, ч;чек-лист;подзадачи;"
        "предшественники;лаг;веха\n"
        "1;собрать;@anna;05.01.2026;3;2;сводка;выгрузка;;;\n"
        "2;сшить;;;;;;;1;2;\n"
        "3;голова;@anna;06.01.2026;;;;;1;;да\n"
    )
    created, updated, skipped = import_tasks(conn, BOARD, ROOT, parse_import(text), UTC)
    assert (created, updated, skipped) == (3, 0, [])
    tasks = {t["title"]: t for t in board_tasks(conn, BOARD)}
    a, b, m = tasks["собрать"], tasks["сшить"], tasks["голова"]
    assert datetime.fromtimestamp(int(a["start_at"]), UTC).date() == date(2026, 1, 5)
    assert int(a["duration_days"]) == 3
    assert int(a["planned_min"]) == 120
    assert [c["text"] for c in checks_of(conn, int(a["id"]))] == ["сводка"]
    assert [s["title"] for s in children_of(conn, int(a["id"]))] == ["выгрузка"]
    assert int(m["duration_days"]) == 0  # веха
    bl = blockers_of(conn, int(b["id"]))
    assert [int(x["id"]) for x in bl] == [int(a["id"])]
    assert int(bl[0]["lag_days"]) == 2


def test_import_update_by_id_replaces_checklist(conn):
    """ID заполнен — та же задача обновляется; чек-лист заменяется, подзадачи не дублируются."""
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="посчитать")["id"]
        add_check(conn, int(t), "старый пункт")
        create_subtask(conn, int(t), ROOT, "мерить")
    rows = parse_import(
        "id;задача;чек-лист;подзадачи;длительность, раб.дн\n"
        f"{int(t)};посчитать заново;новый пункт;мерить;5\n"
    )
    created, updated, skipped = import_tasks(conn, BOARD, ROOT, rows, UTC)
    assert (created, updated, skipped) == (0, 1, [])
    assert get_task(conn, int(t))["title"] == "посчитать заново"
    assert [c["text"] for c in checks_of(conn, int(t))] == ["новый пункт"]
    assert [s["title"] for s in children_of(conn, int(t))] == ["мерить"]
    assert int(get_task(conn, int(t))["duration_days"]) == 5


def test_set_schedule_and_link_lag_domain(conn):
    """Доменные функции плана: старт/длительность, лаг связи, снятие значений."""
    with tx(conn):
        a = create_task(conn, board_id=BOARD, actor_id=ROOT, title="а")["id"]
        b = create_task(conn, board_id=BOARD, actor_id=ROOT, title="б")["id"]
        depend(conn, int(b), int(a), ROOT)
        t = set_schedule(conn, int(a), ROOT, start_at=1767571200, duration_days=3)
        assert t["start_at"] == 1767571200
        assert t["duration_days"] == 3
        t = set_schedule(conn, int(a), ROOT, duration_days=0)  # веха
        assert t["duration_days"] == 0
        t = set_link_lag(conn, int(b), int(a), ROOT, 2)
        assert [x["lag_days"] for x in blockers_of(conn, int(b))] == [2]
        with pytest.raises(BadInput):
            set_link_lag(conn, int(b), int(a), ROOT, -1)
        with pytest.raises(NotFound):
            set_link_lag(conn, int(b), 999, ROOT, 1)


def test_form_xlsx_blank_reference_and_roundtrip(conn):
    """Генератор формы: листы, справочник скрыт, пример не импортируется; правка по ID возвращается."""
    data = form_xlsx(conn, BOARD, UTC)
    wb = load_workbook(io.BytesIO(data))
    assert wb.sheetnames == ["Задачи", "Справочник", "Инструкция"]
    assert wb["Справочник"].sheet_state == "hidden"
    header = [c.value for c in wb["Задачи"][1]]
    assert header[:3] == ["ID", "№", "Задача"]
    assert "Предшественники" in header
    assert str(wb["Задачи"].cell(row=2, column=3).value).startswith("пример")
    assert len(wb["Задачи"].data_validations.dataValidation) >= 3  # колонки/люди/приоритеты
    assert rows_from_xlsx(data) == []  # пустой бланк не создаёт задач

    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="посчитать")["id"]
        add_check(conn, int(t), "пункт")
    wb2 = load_workbook(io.BytesIO(form_xlsx(conn, BOARD, UTC, with_tasks=True)))
    assert wb2["Задачи"].cell(row=2, column=1).value == int(t)
    wb2["Задачи"].cell(row=2, column=3, value="посчитать заново")
    buf = io.BytesIO()
    wb2.save(buf)
    rows = rows_from_xlsx(buf.getvalue())
    assert len(rows) == 1
    assert rows[0]["id"] == str(int(t))
    assert rows[0]["checklist"] == "пункт"
    created, updated, skipped = import_tasks(conn, BOARD, ROOT, rows, UTC)
    assert (created, updated, skipped) == (0, 1, [])
    assert get_task(conn, int(t))["title"] == "посчитать заново"


# --- фаза 4: приёмка, время, отпуск, передача ----------------------------


def test_acceptance_gate_on_close(conn):
    with tx(conn):
        inv = invite(conn, 1, ANNA, "member", ROOT)
        accept_invite(conn, int(inv["id"]), ANNA)
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="релиз")["id"]
        assign(conn, t, ROOT, ANNA)
        set_acceptance(conn, t, ROOT, ANNA)
    with pytest.raises(Forbidden), tx(conn):
        move_task(conn, t, ANNA, to="doing")  # не закрытие — можно
        close_task(conn, t, ROOT)  # закрывать должен ANNA
    with tx(conn):
        close_task(conn, t, ANNA)
    assert get_task(conn, t)["closed_at"] is not None
    with tx(conn):  # возвращаем в работу и снимаем приёмку — закрывает любой
        move_task(conn, t, ROOT, to="queue")
        reopen = get_task(conn, t)
        assert reopen["closed_at"] is None
        set_acceptance(conn, t, ROOT, None)
        close_task(conn, t, ROOT)
    assert get_task(conn, t)["closed_at"] is not None


def test_vacation_and_transfer(conn):
    with tx(conn):
        inv = invite(conn, 1, BOB, "manager", ROOT)
        accept_invite(conn, int(inv["id"]), BOB)
        inv = invite(conn, 1, ANNA, "member", ROOT)
        accept_invite(conn, int(inv["id"]), ANNA)
        t1 = create_task(conn, board_id=BOARD, actor_id=ROOT, title="дело1")["id"]
        t2 = create_task(conn, board_id=BOARD, actor_id=ROOT, title="дело2")["id"]
        assign(conn, t1, ROOT, BOB)
        assign(conn, t2, ROOT, BOB)
        set_vacation(conn, 1, BOB, BOB, now() + 5 * 86400)
    assert on_vacation(conn, BOB, now())
    assert not on_vacation(conn, ANNA, now())
    with pytest.raises(BadInput), tx(conn):
        set_vacation(conn, 1, BOB, VERA, now() + 86400)  # vera не состоит — некому вешать отпуск
    with tx(conn):
        moved = transfer_tasks(conn, 1, ROOT, BOB, ANNA)
    assert moved == 2
    assert get_task(conn, t1)["assignee_id"] == ANNA
    with tx(conn):
        set_vacation(conn, 1, ROOT, BOB, None)
    assert not on_vacation(conn, BOB, now())


# --- фаза 5: типы, шаблоны, правила переходов, гостевая ссылка -----------


def test_task_types_crud(conn):
    with tx(conn):
        made = create_type(conn, 1, ROOT, "Отчёт")
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="сводка")["id"]
        set_task_type(conn, t, ROOT, int(made["id"]))
    assert type_of(conn, t) == "Отчёт"
    assert [i["name"] for i in list_types(conn, 1)] == ["Отчёт"]
    with pytest.raises(BadInput), tx(conn):
        delete_type(conn, int(made["id"]), ROOT)  # на типе открытая задача
    with tx(conn):
        set_task_type(conn, t, ROOT, None)
        assert delete_type(conn, int(made["id"]), ROOT) == "Отчёт"
    assert type_of(conn, t) is None
    with pytest.raises(Forbidden), tx(conn):
        create_type(conn, 1, BOB, "Штатное")  # bob не руководитель


def test_templates_save_and_use(conn):
    with tx(conn):
        inv = invite(conn, 1, ANNA, "member", ROOT)
        accept_invite(conn, int(inv["id"]), ANNA)
        t = create_task(
            conn, board_id=BOARD, actor_id=ROOT, title="командировка в москву",
            notes="согласовать бюджет", labels=("финансы",),
        )["id"]
        add_check(conn, t, "билеты", ROOT)
        save_template(conn, t, ROOT, "Командировка")
    tpls = list_templates(conn, 1)
    assert len(tpls) == 1
    assert tpls[0]["fields"]["labels"] == ["финансы"]
    with tx(conn):
        born = use_template(conn, int(tpls[0]["id"]), ANNA, BOARD)
    assert born["title"] == "командировка в москву"
    assert born["notes"] == "согласовать бюджет"
    assert [c["text"] for c in checks_of(conn, int(born["id"]))] == ["билеты"]
    assert labels_of(conn, int(born["id"])) == ["финансы"]
    with tx(conn):
        other = use_template(conn, int(tpls[0]["id"]), ANNA, BOARD, "в питер")
    assert other["title"] == "в питер"


def test_flow_rules_gate_moves(conn):
    with tx(conn):
        inv = invite(conn, 1, ANNA, "member", ROOT)
        accept_invite(conn, int(inv["id"]), ANNA)
        inv = invite(conn, 1, BOB, "member", ROOT)
        accept_invite(conn, int(inv["id"]), BOB)
        add_transition(conn, BOARD, ROOT, "queue", "doing", "исполнитель")
    rules = list_transitions(conn, BOARD)
    assert rules
    assert rules[0]["role"] == "executor"
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="нельзя мне")["id"]
    with pytest.raises(Forbidden), tx(conn):
        move_task(conn, t, ANNA, to="doing")  # не исполнитель
    with tx(conn):
        assign(conn, t, ROOT, ANNA)
        move_task(conn, t, ANNA, to="doing")
    assert column(conn, int(get_task(conn, t)["column_id"]))["slug"] == "doing"
    with tx(conn):  # автор правила может двигать всегда, менеджер — тоже
        t2 = create_task(conn, board_id=BOARD, actor_id=ROOT, title="автор может")["id"]
        move_task(conn, t2, ROOT, to="doing")
    with tx(conn):
        for item in list_transitions(conn, BOARD):
            delete_transition(conn, int(item["id"]), ROOT)
    assert list_transitions(conn, BOARD) == []
    with tx(conn):
        t3 = create_task(conn, board_id=BOARD, actor_id=ROOT, title="свободно")["id"]
        move_task(conn, t3, BOB, to="doing")


def test_guest_link_join(conn):
    with tx(conn):
        token = set_guest_link(conn, BOARD, ROOT, True)
    assert token
    assert join_by_token(conn, VERA, token) is not None
    assert role_of(conn, VERA, 1) == "viewer"
    assert join_by_token(conn, VERA, "не-токен") is None
    with tx(conn):
        assert set_guest_link(conn, BOARD, ROOT, False) is None
    assert join_by_token(conn, BOB, token) is None


def test_cross_board_dependency(conn):
    with tx(conn):
        inv = invite(conn, 1, ANNA, "member", ROOT)
        accept_invite(conn, int(inv["id"]), ANNA)
        second = create_board(conn, 1, "Вторая", ROOT)
        add_default_columns(conn, int(second["id"]))
        t1 = create_task(conn, board_id=BOARD, actor_id=ROOT, title="ждущая")["id"]
        rows = conn.execute(
            "SELECT id FROM columns WHERE board_id = ? AND slug = 'queue'", (int(second["id"]),)
        ).fetchall()
        t2 = conn.execute(
            "INSERT INTO tasks (board_id, column_id, title, priority, created_by, position, "
            "created_at, updated_at) VALUES (?, ?, 'блокер', 1, ?, 1, ?, ?) RETURNING id",
            (int(second["id"]), int(rows[0]["id"]), ROOT, now(), now()),
        ).fetchone()[0]
        depend(conn, t1, int(t2), ROOT)
    assert [int(b["id"]) for b in blockers_of(conn, t1)] == [int(t2)]
    with tx(conn):
        close_task(conn, int(t2), ROOT)
    assert [b for b in blockers_of(conn, t1) if b["closed_at"] is None] == []
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="работа")["id"]
        set_estimate(conn, t, ROOT, 120)
        add_spent(conn, t, ROOT, 45)
        add_spent(conn, t, ROOT, 30)
    task = get_task(conn, t)
    assert task["planned_min"] == 120
    assert task["spent_min"] == 75
    with tx(conn):
        add_spent(conn, t, ROOT, None)
    assert get_task(conn, t)["spent_min"] == 0


def test_duplicate_task_copies_content_not_life(conn):
    with tx(conn):
        src = create_task(conn, board_id=BOARD, actor_id=ROOT, title="собрать отчёт", priority=2)
        assign(conn, int(src["id"]), ROOT, ANNA)
        set_due(conn, int(src["id"]), ROOT, NOW + 3600)
        add_check(conn, int(src["id"]), "свесть данные", ROOT)
        add_check(conn, int(src["id"]), "проверить цифры", ROOT)
        add_label(conn, int(src["id"]), "отчёты", ROOT)
        toggle_check(conn, int(src["id"]), 1, ROOT)
    with tx(conn):
        copy = duplicate_task(conn, int(src["id"]), ROOT)
    assert int(copy["id"]) != int(src["id"])
    assert copy["title"] == "собрать отчёт"
    assert int(copy["priority"]) == 2
    assert copy["assignee_id"] is None
    assert copy["due_at"] is None
    assert "отчёты" in labels_of(conn, int(copy["id"]))
    checks = checks_of(conn, int(copy["id"]))
    assert [c["text"] for c in checks] == ["свесть данные", "проверить цифры"]
    assert all(int(c["done"]) == 0 for c in checks)


def test_duplicate_task_keeps_theme_and_type(conn):
    with tx(conn):
        theme = create_theme(conn, area_id=1, actor_id=ROOT, title="Релиз 2.0")
        typ = create_type(conn, area_id=1, actor_id=ROOT, name="баг")
        src = create_task(conn, board_id=BOARD, actor_id=ROOT, title="правка")
        set_task_theme(conn, int(src["id"]), ROOT, int(theme["id"]))
        set_task_type(conn, int(src["id"]), ROOT, int(typ["id"]))
    with tx(conn):
        copy = duplicate_task(conn, int(src["id"]), ROOT)
    assert int(copy["theme_id"]) == int(theme["id"])
    assert type_of(conn, int(copy["id"])) == "баг"


def test_export_xlsx_has_tasks_and_summary(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="горящая", priority=3, assignee_id=ANNA)
        set_due(conn, int(t["id"]), ROOT, NOW - 3600)
        set_estimate(conn, int(t["id"]), ROOT, 120)
        add_spent(conn, int(t["id"]), ROOT, 45)
    data = export_xlsx(conn, BOARD, "Europe/Moscow")
    wb = load_workbook(io.BytesIO(data))
    assert wb.sheetnames == ["Задачи", "Сводка"]
    header = [cell.value for cell in wb["Задачи"][1]]
    assert {"№", "Задача", "Колонка", "Исполнитель", "Срок", "Потрачено, мин"} <= set(header)
    rows = list(wb["Задачи"].iter_rows(min_row=2, values_only=True))
    task_row = next(r for r in rows if r[1] == "горящая")
    assert task_row[header.index("Исполнитель")] == "@anna"
    assert task_row[header.index("Потрачено, мин")] == 45
    summary_text = " ".join(
        str(cell.value) for row in wb["Сводка"].iter_rows() for cell in row if cell.value is not None
    )
    assert "Сводка борда" in summary_text
    assert "просроченных" in summary_text


def test_ics_export_covers_due_dates_and_milestones(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="задача со сроком")
        set_due(conn, int(t["id"]), ROOT, NOW + 86400)
        closed = create_task(conn, board_id=BOARD, actor_id=ROOT, title="без срока")
        theme = create_theme(conn, area_id=1, actor_id=ROOT, title="Релиз")
        set_theme_due(conn, int(theme["id"]), ROOT, NOW + 7 * 86400)
        set_due(conn, int(closed["id"]), ROOT, NOW - 5)  # закрытая? нет: открытая без срока
    close_task(conn, int(closed["id"]), ROOT)
    data = ics_export(conn, BOARD, "Europe/Moscow").decode("utf-8")
    assert "BEGIN:VCALENDAR" in data
    assert data.endswith("END:VCALENDAR\r\n")
    assert f"UID:tgkanban-task-{int(t['id'])}@tgkanban" in data
    assert f"UID:tgkanban-theme-{int(theme['id'])}@tgkanban" in data
    assert "задача со сроком" in data
    assert "веха: Релиз" in data
    assert f"UID:tgkanban-task-{int(closed['id'])}" not in data  # закрытые не едут
    for line in data.splitlines():
        assert len(line.encode("utf-8")) <= 75


def test_ics_export_folds_long_lines(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="д" * 120)
        set_due(conn, int(t["id"]), ROOT, NOW + 3600)
    data = ics_export(conn, BOARD, "Europe/Moscow").decode("utf-8")
    for line in data.splitlines():
        assert len(line.encode("utf-8")) <= 75
    assert "UID:tgkanban-task-" in data


def test_stale_alerts_fires_once_and_rearms_on_move(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="висит", assignee_id=ANNA)
        move_task(conn, int(t["id"]), ROOT, to="doing")
    conn.execute("UPDATE tasks SET updated_at = ?", (NOW - 10 * 86400,))
    alerts = stale_alerts(conn, 5.0, NOW)
    assert [int(a["id"]) for a in alerts] == [int(t["id"])]
    assert alerts[0]["age_days"] >= 10
    mark_reminder(conn, int(t["id"]), "stale", NOW)
    assert stale_alerts(conn, 5.0, NOW) == []
    with tx(conn):
        move_task(conn, int(t["id"]), ROOT, to="review")
    conn.execute("UPDATE tasks SET updated_at = ?", (NOW - 10 * 86400,))
    assert int(stale_alerts(conn, 5.0, NOW)[0]["id"]) == int(t["id"])


def test_long_blocked_question_once(conn):
    with tx(conn):
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="заблокирована")
        block_task(conn, int(t["id"]), ROOT, "ждём доступ")
    conn.execute("UPDATE tasks SET updated_at = ?", (NOW - 6 * 86400,))
    rows = long_blocked(conn, 5.0, NOW)
    assert rows
    assert rows[0]["blocked_reason"] == "ждём доступ"
    mark_reminder(conn, int(t["id"]), "blockedask", NOW)
    assert long_blocked(conn, 5.0, NOW) == []
    with tx(conn):
        move_task(conn, int(t["id"]), ROOT, step=-1)
        move_task(conn, int(t["id"]), ROOT, to="blocked")
    conn.execute("UPDATE tasks SET updated_at = ?", (NOW - 6 * 86400,))
    assert [int(r["id"]) for r in long_blocked(conn, 5.0, NOW)] == [int(t["id"])]


def test_helper_can_edit_and_counts_in_workload(conn):
    with tx(conn):
        add_area_member(conn, 1, BOB, "member", ROOT)
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="пилим вместе", assignee_id=ANNA)
        add_helper(conn, int(t["id"]), ROOT, BOB)
    assert [int(h["tg_user_id"]) for h in helpers_of(conn, int(t["id"]))] == [BOB]
    with tx(conn):  # помощник правит задачу наравне с исполнителем
        set_due(conn, int(t["id"]), BOB, NOW + 3600)
    assert get_task(conn, int(t["id"]))["due_at"] == NOW + 3600
    load = lifecycle.workload(conn, BOB, 5, NOW)
    assert load["open"] == 1
    assert load["helping"] == 1
    with tx(conn):
        remove_helper(conn, int(t["id"]), ROOT, BOB)
    assert helpers_of(conn, int(t["id"])) == []
    assert lifecycle.workload(conn, BOB, 5, NOW)["open"] == 0
    with tx(conn), pytest.raises(Forbidden):  # после снятия помощник задачу не тронет
        set_due(conn, int(t["id"]), BOB, NOW + 7200)


def test_helper_not_assignee_and_area_member(conn):
    with tx(conn):
        add_area_member(conn, 1, ANNA, "member", ROOT)
        t = create_task(conn, board_id=BOARD, actor_id=ROOT, title="роль", assignee_id=ANNA)
        with pytest.raises(BadInput):
            add_helper(conn, int(t["id"]), ROOT, ANNA)  # это и так ответственный
        with pytest.raises(BadInput):
            add_helper(conn, int(t["id"]), ROOT, 999)  # нет такого в области


def test_subtasks_rollup_into_parent(conn):
    with tx(conn):
        parent = create_task(conn, board_id=BOARD, actor_id=ROOT, title="релиз", assignee_id=ANNA)
        pid = int(parent["id"])
        s1 = create_subtask(conn, pid, ROOT, "собрать логи")
        s2 = create_subtask(conn, pid, ROOT, "прогнать тесты")
    assert [int(t["id"]) for t in board_tasks(conn, BOARD)] == [pid]  # на доске — только родитель
    assert [int(s["id"]) for s in children_of(conn, pid)] == [int(s1["id"]), int(s2["id"])]
    assert int(get_task(conn, int(s1["id"]))["assignee_id"]) == ANNA  # исполнителя наследует
    roll = subtask_rollup(conn, pid)
    assert roll == {"total": 2, "done": 0, "planned_min": 0, "spent_min": 0}
    with tx(conn):
        close_task(conn, int(s1["id"]), ROOT)
        add_spent(conn, int(s2["id"]), ROOT, 30)
    roll = subtask_rollup(conn, pid)
    assert roll["done"] == 1
    assert roll["spent_min"] == 30
    assert lifecycle.workload(conn, ANNA, 5, NOW)["open"] == 1  # дети не удваивают загрузку
    with tx(conn):
        close_task(conn, pid, ROOT)  # закрыли родителя — дети закрылись вместе с ним
    assert get_task(conn, int(s2["id"]))["closed_at"] is not None


def test_subtask_single_level_and_duplicate_keeps_kids(conn):
    with tx(conn):
        p = create_task(conn, board_id=BOARD, actor_id=ROOT, title="родитель")
        c = create_subtask(conn, int(p["id"]), ROOT, "ребёнок")
        with pytest.raises(BadInput):
            create_subtask(conn, int(c["id"]), ROOT, "внук")  # вложенность только в один уровень
    with tx(conn):
        copy = duplicate_task(conn, int(p["id"]), ROOT)
    kids = children_of(conn, int(copy["id"]))
    assert [str(k["title"]) for k in kids] == ["ребёнок"]


def test_requester_orders_but_does_not_work(conn):
    with tx(conn):
        add_area_member(conn, 1, VERA, "requester", ROOT)
        t = create_task(conn, board_id=BOARD, actor_id=VERA, title="сделай-ка")
        assign(conn, int(t["id"]), VERA, ANNA)  # свой заказ проситель может назначить
        set_due(conn, int(t["id"]), VERA, NOW + 3600)  # и править свой заказ
    with tx(conn):
        t2 = create_task(conn, board_id=BOARD, actor_id=ROOT, title="чужое дело", assignee_id=BOB)
        with pytest.raises(Forbidden):
            move_task(conn, int(t2["id"]), VERA, to="doing")  # чужое не трогает
        with pytest.raises(Forbidden):
            assign(conn, int(t2["id"]), VERA, BOB)
    assert int(get_task(conn, int(t["id"]))["assignee_id"]) == ANNA
    assert get_task(conn, int(t["id"]))["due_at"] == NOW + 3600
    with pytest.raises(sqlite3.IntegrityError), tx(conn):
        conn.execute(
            "INSERT INTO area_members (area_id, user_id, role, joined_at) VALUES (1, ?, 'boss', ?)",
            (BOB, now()),
        )  # CHECK принимает только известные роли


def test_subtasks_ignore_wip_limits(conn):
    with tx(conn):
        doing = pick_column(conn, BOARD, "doing")
        set_wip(conn, BOARD, "doing", 1, ROOT)
        first = create_task(conn, board_id=BOARD, actor_id=ROOT, title="первая", column_ref="doing")
        with pytest.raises(WipLimit):
            create_task(conn, board_id=BOARD, actor_id=ROOT, title="вторая", column_ref="doing")
        create_subtask(conn, int(first["id"]), ROOT, "подзадача в забитой колонке")
    assert active_count(conn, int(doing["id"])) == 1
