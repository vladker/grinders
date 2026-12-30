# Планировщик: человек задаёт старт и длительность, расчёт строит даты только по связям.
from __future__ import annotations

import io
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook

from tgkanban import board, plan, xlsxio
from tgkanban.db import connect, migrate, tx

MSK = ZoneInfo("Europe/Moscow")
USER = 1
BOARD = 1
TODAY = int(datetime(2026, 12, 29, 10, 0, tzinfo=MSK).timestamp())  # вторник


def _ts(year: int, month: int, day: int, tz: ZoneInfo = MSK) -> int:
    return int(datetime(year, month, day, 10, 0, tzinfo=tz).timestamp())


@pytest.fixture
def conn():
    c = connect(":memory:")
    migrate(c)
    board.ensure_user(c, USER, "root", "Root")
    with tx(c):
        area = board.create_area(c, "Разработка", USER)
        c.execute("INSERT INTO boards (area_id, name) VALUES (?, 'Основной')", (area["id"],))
        board_id = c.execute("SELECT id FROM boards WHERE area_id = ?", (area["id"],)).fetchone()["id"]
        board.add_default_columns(c, board_id)
        c.execute("INSERT INTO chat_board (chat_id, board_id) VALUES (?, ?)", (-100123, board_id))
    return c


def _task(conn, title: str, *, start: int | None = None, duration: int | None = None) -> int:
    with tx(conn):
        task_id = int(board.create_task(conn, board_id=BOARD, actor_id=USER, title=title)["id"])
        if start is not None or duration is not None:
            board.set_schedule(conn, task_id, USER, start_at=start, duration_days=duration)
    return task_id


def _rows(conn) -> dict[str, dict]:
    return {r["title"]: r for r in plan.plan_rows(conn, BOARD, ts=TODAY)["rows"]}


def test_plan_walks_the_graph_in_work_days(conn):
    """Предшественник заканчивается в свой рабочий день, преемник — на следующем; лаг сверху."""
    board.set_setting(conn, "holidays", ["2027-01-01"], scope="area", scope_id=1)
    first = _task(conn, "основа", duration=3)
    second = _task(conn, "след", duration=2)
    with tx(conn):
        board.depend(conn, second, first, USER, lag_days=1)

    rows = _rows(conn)
    assert rows["основа"]["start"] == "2026-12-29"
    assert rows["основа"]["finish"] == "2026-12-31"  # четверг, три рабочих дня
    assert rows["основа"]["id"] == int(first)
    # следующий рабочий день после 31.12 — 04.01 (01.01 праздник, 02–03 выходные), лаг +1
    assert rows["след"]["start"] == "2027-01-05"
    assert rows["след"]["finish"] == "2027-01-06"
    assert rows["след"]["id"] == int(second)
    assert rows["основа"]["planned"]
    assert rows["след"]["planned"]
    assert not rows["основа"]["cycle"]


def test_manual_start_is_a_floor_not_a_move(conn):
    """Ручной старт не двигается назад, но предшественник может поставить задачу позже."""
    early = _task(conn, "раньше", start=_ts(2026, 12, 30), duration=1)
    later = _task(conn, "позже", start=_ts(2027, 1, 7), duration=1)
    blocker = _task(conn, "блокер", duration=2)
    with tx(conn):
        board.depend(conn, early, blocker, USER)

    rows = _rows(conn)
    assert rows["блокер"]["start"] == "2026-12-29"
    assert rows["блокер"]["finish"] == "2026-12-30"
    # «не ранее 30.12» не мешает предшественнику: тот заканчивается 30.12, значит старт 31.12
    assert rows["раньше"]["start"] == "2026-12-31"
    # ручной старт дальше расчёта остаётся как есть
    assert rows["позже"]["start"] == "2027-01-07"
    assert rows["раньше"]["manual"]
    assert rows["позже"]["manual"]
    assert rows["раньше"]["id"] == int(early)
    assert rows["позже"]["id"] == int(later)


def test_milestone_and_unsupported_task(conn):
    """Веха — старт равен финишу; задача без опоры остаётся без расчёта."""
    mark = _task(conn, "веха", start=_ts(2026, 12, 31), duration=0)
    loose = _task(conn, "пусто")
    rows = _rows(conn)
    assert rows["веха"]["id"] == int(mark)
    assert rows["веха"]["milestone"] is True
    assert rows["веха"]["start"] == "2026-12-31"
    assert rows["веха"]["finish"] == "2026-12-31"
    assert rows["пусто"]["id"] == int(loose)
    assert rows["пусто"]["start"] is None
    assert rows["пусто"]["finish"] is None
    assert rows["пусто"]["planned"] is False


def test_cycle_is_marked_not_unwound(conn):
    """Круг не раскручивается: его вершина считается от своего старта или от сегодня."""
    a = _task(conn, "круг а", start=_ts(2026, 12, 30), duration=2)
    b = _task(conn, "круг б", duration=1)
    with tx(conn):
        board.depend(conn, b, a, USER)
        # вторую сторону круга ставят прямо в базу: так круг и появляется
        conn.execute("INSERT INTO links (task_id, depends_on, lag_days) VALUES (?, ?, 0)", (a, b))

    rows = _rows(conn)
    assert rows["круг а"]["cycle"] is True
    assert rows["круг б"]["cycle"] is True
    assert rows["круг а"]["start"] == "2026-12-30"
    assert rows["круг б"]["start"] == "2026-12-29"
    assert rows["круг а"]["finish"] == "2026-12-31"
    assert rows["круг а"]["id"] == int(a)
    assert rows["круг б"]["id"] == int(b)


def test_grid_bounds_and_workday_count(conn):
    """Сетка: от начала недели самого раннего дня до конца недели самого позднего."""
    board.set_setting(conn, "holidays", ["2027-01-01"], scope="area", scope_id=1)
    long = _task(conn, "длинная", start=_ts(2026, 12, 30), duration=4)
    plan_rows = plan.plan_rows(conn, BOARD, ts=TODAY)
    grid = plan_rows["range"]
    assert grid["from"] == "2026-12-28"  # понедельник недели вторника
    assert grid["to"] == "2027-01-10"    # конец недели последнего дня
    assert grid["days"] == 14
    assert grid["workdays"] == 9          # 4 рабочих в декабре + 5 в январе, 01.01 праздник
    assert plan_rows["week_start"] == 1
    assert plan_rows["weekdays"] == [1, 2, 3, 4, 5]
    assert _rows(conn)["длинная"]["finish"] == "2027-01-05"
    assert _rows(conn)["длинная"]["id"] == int(long)


def test_week_start_shifts_the_grid(conn):
    """Неделя начинается с первого рабочего дня — сдвиг weekdays двигает границы сетки."""
    board.set_setting(conn, "weekdays", [2, 3, 4, 5, 6], scope="area", scope_id=1)
    _task(conn, "длинная", start=_ts(2026, 12, 30), duration=3)
    plan_rows = plan.plan_rows(conn, BOARD, ts=TODAY)
    assert plan_rows["week_start"] == 2
    # вторник сегодня, старт 30.12 + 3 рабочих дня = 01.01; неделя со вторника по понедельник
    assert plan_rows["range"]["from"] == "2026-12-29"
    assert plan_rows["range"]["to"] == "2027-01-04"
    assert plan_rows["range"]["days"] == 7
    assert plan_rows["range"]["workdays"] == 5


def test_links_are_returned_with_their_lag(conn):
    """Связи в payload — то, что читает гantt: предшественник, потомок, лаг."""
    first = _task(conn, "основа", duration=1)
    second = _task(conn, "след", duration=1)
    with tx(conn):
        board.depend(conn, second, first, USER, lag_days=2)
    links = plan.plan_rows(conn, BOARD, ts=TODAY)["links"]
    assert len(links) == 1
    assert links[0]["from"] == int(first)
    assert links[0]["to"] == int(second)
    assert links[0]["lag"] == 2


def test_drag_moves_the_whole_chain(conn):
    """Перетаскивание бара: сдвиг старта предшественника тянет преемников после пересчёта."""
    first = _task(conn, "основа", duration=2)
    second = _task(conn, "след", duration=2)
    with tx(conn):
        board.depend(conn, second, first, USER)

    rows = _rows(conn)
    assert rows["основа"]["start"] == "2026-12-29"
    assert rows["основа"]["finish"] == "2026-12-30"
    assert rows["след"]["start"] == "2026-12-31"

    # drag из веб-борда: set_start на предшественнике + reschedule
    with tx(conn):
        board.set_schedule(conn, first, USER, start_at=_ts(2027, 1, 4))
    result = plan.reschedule_board(conn, BOARD, USER, ts=TODAY)
    assert result["changed"] >= 2
    rows = {r["title"]: r for r in result["rows"]}
    assert rows["основа"]["start"] == "2027-01-04"
    assert rows["основа"]["finish"] == "2027-01-05"
    assert rows["след"]["start"] == "2027-01-06"
    assert rows["след"]["finish"] == "2027-01-07"


def test_critical_path_marks_the_longest_chain(conn):
    """Длинная цепь A→B→C критична, параллельная короткая D→E — с резервом."""
    a = _task(conn, "основа", duration=2)
    b = _task(conn, "середина", duration=2)
    c = _task(conn, "финал", duration=1)
    d = _task(conn, "параллель", duration=1)
    e = _task(conn, "параллель2", duration=1)
    with tx(conn):
        board.depend(conn, b, a, USER)
        board.depend(conn, c, b, USER)
        board.depend(conn, e, d, USER)

    rows = _rows(conn)
    assert rows["основа"]["start"] == "2026-12-29"
    assert rows["основа"]["finish"] == "2026-12-30"
    assert rows["середина"]["start"] == "2026-12-31"
    assert rows["середина"]["finish"] == "2027-01-01"
    assert rows["финал"]["start"] == "2027-01-04"  # после пятницы 01.01 — понедельник
    assert rows["финал"]["finish"] == "2027-01-04"
    assert rows["параллель"]["start"] == "2026-12-29"
    assert rows["параллель2"]["start"] == "2026-12-30"
    assert rows["основа"]["critical"]
    assert rows["середина"]["critical"]
    assert rows["финал"]["critical"]
    assert not rows["параллель"]["critical"]
    assert not rows["параллель2"]["critical"]


def test_critical_path_gives_slack_after_manual_start(conn):
    """Ручной старт преемника позже расчёта даёт предшественнику резерв."""
    a = _task(conn, "основа", duration=1)
    b = _task(conn, "позже", start=_ts(2027, 1, 7), duration=1)
    with tx(conn):
        board.depend(conn, b, a, USER)
    rows = _rows(conn)
    assert rows["основа"]["start"] == "2026-12-29"
    assert rows["позже"]["start"] == "2027-01-07"
    assert not rows["основа"]["critical"]  # резерв: мог бы стартовать позже
    assert rows["позже"]["critical"]       # конец проекта — его финиш


def test_baseline_snapshot_and_variance(conn):
    """Бейзлайн — снимок расчёта; сдвиг задачи потом виден как отклонение."""
    first = _task(conn, "основа", duration=2)
    second = _task(conn, "след", duration=2)
    with tx(conn):
        board.depend(conn, second, first, USER)
    plan.reschedule_board(conn, BOARD, USER, ts=TODAY)
    result = plan.set_baseline(conn, BOARD, USER, ts=TODAY)
    assert result["changed"] == 2
    rows = {r["title"]: r for r in result["rows"]}
    assert rows["основа"]["baseline_start"] == "2026-12-29"
    assert rows["основа"]["baseline_finish"] == "2026-12-30"
    assert rows["след"]["baseline_start"] == "2026-12-31"

    # drag: старт предшественника позже — бейзлайн не трогается, расчёт сдвигается
    with tx(conn):
        board.set_schedule(conn, first, USER, start_at=_ts(2027, 1, 4))
    plan.reschedule_board(conn, BOARD, USER, ts=TODAY)
    rows = {r["title"]: r for r in plan.gantt_data(conn, BOARD)["rows"]}
    assert rows["основа"]["start"] == "2027-01-04"
    assert rows["основа"]["baseline_start"] == "2026-12-29"  # снимок остался
    assert rows["след"]["start"] == "2027-01-06"
    assert rows["след"]["baseline_start"] == "2026-12-31"
    assert rows["основа"]["critical"]


def test_xlsx_plan_export_shows_calc_baseline_and_critical(conn):
    """Экспорт плана: расчёт, бейзлайн и критический путь — только для чтения."""
    first = _task(conn, "основа", duration=2)
    second = _task(conn, "след", duration=2)
    with tx(conn):
        board.depend(conn, second, first, USER)
    plan.reschedule_board(conn, BOARD, USER, ts=TODAY)
    plan.set_baseline(conn, BOARD, USER, ts=TODAY)

    wb = load_workbook(io.BytesIO(xlsxio.form_xlsx(conn, BOARD, MSK, with_tasks=True)))
    header = [c.value for c in wb["Задачи"][1]]
    idx = {name: i + 1 for i, name in enumerate(header)}
    rows = {wb["Задачи"].cell(row=r, column=idx["Задача"]).value: r
            for r in range(2, wb["Задачи"].max_row + 1)}
    assert wb["Задачи"].cell(row=rows["основа"], column=idx["Расчёт: старт"]).value == "29.12.2026"
    assert wb["Задачи"].cell(row=rows["основа"], column=idx["Расчёт: финиш"]).value == "30.12.2026"
    assert wb["Задачи"].cell(row=rows["основа"], column=idx["Бейзлайн: старт"]).value == "29.12.2026"
    assert wb["Задачи"].cell(row=rows["след"], column=idx["Расчёт: старт"]).value == "31.12.2026"
    assert wb["Задачи"].cell(row=rows["основа"], column=idx["Крит. путь"]).value == "да"
    # импорт не трогает расчёт: колонки только для чтения
    exported = xlsxio.rows_from_xlsx(xlsxio.form_xlsx(conn, BOARD, MSK, with_tasks=True))
    assert exported[0].get("calc_start") is None


def test_reschedule_saves_calc_and_is_idempotent(conn):
    """Расчёт пишется в calc-поля, повтор ничего не меняет, в журнале — строка plan."""
    task_id = _task(conn, "основа", duration=3)
    result = plan.reschedule_board(conn, BOARD, USER, ts=TODAY)
    assert result["changed"] == 1
    assert result["planned"] == 1
    calendar = plan.calendar_for_board(conn, BOARD)
    task = board.get_task(conn, task_id)
    assert plan.day_of(task["calc_start"], calendar) == date(2026, 12, 29)
    assert plan.day_of(task["calc_finish"], calendar) == date(2026, 12, 31)
    assert plan.day_ts(date(2026, 12, 29), calendar) == int(task["calc_start"])
    row = conn.execute("SELECT action FROM audit_log WHERE action = 'plan'").fetchone()
    assert row is not None
    assert row[0] == "plan"

    again = plan.reschedule_board(conn, BOARD, USER, ts=TODAY)
    assert again["changed"] == 0
    assert [r["start"] for r in again["rows"]] == ["2026-12-29"]


def test_gantt_reads_saved_plan_without_recalculating(conn):
    """Гантт-вид показывает сохранённое: новый ручной старт сам по себе даты не двигает."""
    task_id = _task(conn, "основа", duration=3)
    plan.reschedule_board(conn, BOARD, USER, ts=TODAY)
    board.set_schedule(conn, task_id, USER, start_at=_ts(2027, 1, 15))

    data = plan.gantt_data(conn, BOARD, ts=TODAY)
    row = data["rows"][0]
    assert row["start"] == "2026-12-29"  # сохранённый расчёт, не новый ручной старт
    assert row["manual"] is True
    assert row["cycle"] is False
    assert data["planned"] == 1
    assert data["today"] == "2026-12-29"


def test_work_day_helpers_skip_holidays(conn):
    """Календарные helper'ы: рабочий день, следующий рабочий, длина в рабочих днях."""
    board.set_setting(conn, "holidays", ["2027-01-01"], scope="area", scope_id=1)
    calendar = plan.calendar_for_board(conn, BOARD)
    assert plan.is_work_day(date(2026, 12, 31), calendar)
    assert not plan.is_work_day(date(2027, 1, 1), calendar)
    assert plan.next_work_day(date(2026, 12, 31), calendar) == date(2027, 1, 4)
    assert plan.add_work_days(date(2027, 1, 4), 0, calendar) == date(2027, 1, 4)
    assert plan.add_work_days(date(2027, 1, 4), 1, calendar) == date(2027, 1, 5)
    assert plan.day_of(None, calendar) is None
