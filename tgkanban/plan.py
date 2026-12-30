"""Планировщик: даты по рабочим дням, зависимостям и ручным стартам.

Поля разделены по назначению. start_at и duration_days — то, что задал человек;
calc_start и calc_finish — то, что вышло после расстановки по связям. Борд, лента
и экспорт показывают расчёт, ручное поле остаётся ограничением «не ранее».

Правила расчёта:
- длительность считается рабочими днями; оценка (planned_min) живёт отдельно;
- ручной старт — ограничение «не ранее»: назад его не двигаем, но предшественник
  может поставить задачу позже;
- предшественник заканчивается в свой рабочий день, преемник начинается на
  следующем рабочем, лаг добавляется уже после этого шага;
- задача без ручного старта и без предшественников начинается сегодня;
- задача без опоры — ни старта, ни длительности, ни предшественника — остаётся
  без расчёта;
- цикл не раскручивается: его вершина считается от своего ручного старта или от
  сегодня, и всё, до чего цикл касается, помечается cycle.

Модуль — лист зависимостей: он читает board и lifecycle, сам себя никто не
импортирует, поэтому импорт lifecycle здесь безопасен.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from . import board, lifecycle, times
from .db import now, tx

MAX_ROWS = 200
MAX_LOOK = 366


def calendar_for_board(conn: sqlite3.Connection, board_id: int) -> dict[str, Any]:
    """Календарь доски по каскаду настроек; к обычным ключам добавлен пояс."""
    row = conn.execute("SELECT id, area_id FROM boards WHERE id = ?", (int(board_id),)).fetchone()
    if row is None:
        raise KeyError(f"board {board_id} not found")
    calendar = lifecycle.work_calendar(conn, None, area_id=row["area_id"], board_id=int(board_id))
    return {**calendar, "zone": times.get_tz(calendar["tz"])}


def day_of(ts: Any, calendar: dict[str, Any]) -> date | None:
    """Дата момента в поясе календаря; пусто — если момента нет."""
    if ts is None:
        return None
    return datetime.fromtimestamp(int(ts), calendar["zone"]).date()


def day_ts(day: date, calendar: dict[str, Any]) -> int:
    """Момент на начало дня в поясе календаря: так и хранятся расчётные даты."""
    return int(datetime(day.year, day.month, day.day, tzinfo=calendar["zone"]).timestamp())


def is_work_day(day: date, calendar: dict[str, Any]) -> bool:
    """Рабочий ли день: день недели в списке weekdays и дата не праздник."""
    return lifecycle._work_day_ok(day, calendar)


def next_work_day(day: date, calendar: dict[str, Any]) -> date:
    """Первый рабочий день строго после даты; если кругом выходные — далеко, но честно."""
    nxt = day + timedelta(days=1)
    for _ in range(MAX_LOOK):
        if is_work_day(nxt, calendar):
            return nxt
        nxt += timedelta(days=1)
    return nxt


def add_work_days(day: date, count: int, calendar: dict[str, Any]) -> date:
    """Рабочие дни от даты. Сама дата — нулевой шаг, поэтому длительность 1 это тот же день."""
    out = day
    for _ in range(max(0, int(count))):
        out = next_work_day(out, calendar)
    return out


def prev_work_day(day: date, calendar: dict[str, Any]) -> date:
    """Первый рабочий день строго до даты."""
    prev = day - timedelta(days=1)
    for _ in range(MAX_LOOK):
        if is_work_day(prev, calendar):
            return prev
        prev -= timedelta(days=1)
    return prev


def sub_work_days(day: date, count: int, calendar: dict[str, Any]) -> date:
    """Рабочие дни назад: prev_work_day, применённый count раз."""
    out = day
    for _ in range(max(0, int(count))):
        out = prev_work_day(out, calendar)
    return out


def critical_ids(
    starts: dict[int, date],
    finishes: dict[int, date],
    preds: dict[int, list[tuple[int, int]]],
    succs: dict[int, list[tuple[int, int]]],
    durations: dict[int, int],
    calendar: dict[str, Any],
) -> set[int]:
    """Критический путь: задачи без резерва. Обратный проход от конца проекта:
    latest_finish — самое позднее окончание, при котором преемник всё ещё
    успевает на свой latest_start (next_work_day + лаг). Резерв 0 — критично."""
    ids = [i for i in starts if i in finishes]
    if not ids:
        return set()
    keep = set(ids)
    preds = {i: [(p, lag) for p, lag in preds.get(i, []) if p in keep] for i in ids}
    succs = {i: [(s, lag) for s, lag in succs.get(i, []) if s in keep] for i in ids}
    indeg = {i: len(preds[i]) for i in ids}
    queue = sorted(i for i in ids if indeg[i] == 0)
    order: list[int] = []
    while queue:
        i = queue.pop(0)
        order.append(i)
        for to, _lag in succs[i]:
            indeg[to] -= 1
            if indeg[to] == 0:
                queue.append(to)
    if len(order) != len(ids):  # цикл: критический путь не раскручивается
        return set()
    project_end = max(finishes.values())
    latest_finish: dict[int, date] = {}
    latest_start: dict[int, date] = {}
    for i in reversed(order):
        if not succs[i]:
            latest_finish[i] = project_end
        else:
            latest_finish[i] = min(
                sub_work_days(latest_start[s], lag + 1, calendar) for s, lag in succs[i]
            )
        latest_start[i] = sub_work_days(
            latest_finish[i], max(0, durations.get(i, 0) - 1), calendar
        )
    return {i for i in ids if latest_start[i] == starts[i]}


def _begin(task: dict[str, Any], calendar: dict[str, Any], today: date) -> date:
    """С чего начинается задача без предшественников: ручной старт или сегодня."""
    manual = day_of(task["start_at"], calendar)
    if manual is not None:
        return manual
    return today if is_work_day(today, calendar) else next_work_day(today, calendar)


def _duration(task: dict[str, Any]) -> int:
    """Длительность в рабочих днях; 0 — веха."""
    return max(0, int(task["duration_days"] or 0))


def _supported(task: dict[str, Any], preds: list[tuple[int, int]]) -> bool:
    """Есть ли у задачи опора: названный старт, длительность или предшественник."""
    return task["start_at"] is not None or _duration(task) > 0 or bool(preds)


def _schedule(
    ids: list[int],
    preds: dict[int, list[tuple[int, int]]],
    succs: dict[int, list[tuple[int, int]]],
    by_id: dict[int, dict[str, Any]],
    calendar: dict[str, Any],
    today: date,
) -> tuple[dict[int, date], dict[int, date], set[int]]:
    """Расстановка по топологическому порядку; цикл остаётся помеченным, но не раскручивается."""
    start: dict[int, date] = {}
    finish: dict[int, date] = {}
    earliest: dict[int, date] = {}
    cycle: set[int] = set()
    indeg = {i: len(preds[i]) for i in ids}
    queue = sorted(i for i in ids if indeg[i] == 0)
    seen: set[int] = set()
    while queue:
        i = queue.pop(0)
        seen.add(i)
        if _supported(by_id[i], preds[i]):
            day = _begin(by_id[i], calendar, today)
            # ручной старт — «не ранее»: предшественник может поставить позже, но не раньше
            if earliest.get(i) is not None and earliest[i] > day:
                day = earliest[i]
            start[i] = day
            dur = _duration(by_id[i])
            finish[i] = day if dur == 0 else add_work_days(day, dur - 1, calendar)
            for to, lag in succs[i]:
                cand = add_work_days(next_work_day(finish[i], calendar), lag, calendar)
                if earliest.get(to) is None or cand > earliest[to]:
                    earliest[to] = cand
        # связь проходит и через безопорную вершину: её successors всё равно считаются
        for to, _lag in succs[i]:
            indeg[to] -= 1
            if indeg[to] == 0:
                queue.append(to)
    for i in ids:
        if i in seen or not _supported(by_id[i], preds[i]):
            continue
        cycle.add(i)
        day = _begin(by_id[i], calendar, today)
        start[i] = day
        dur = _duration(by_id[i])
        finish[i] = day if dur == 0 else add_work_days(day, dur - 1, calendar)
    return start, finish, cycle


def _grid(rows: list[dict[str, Any]], today: date, calendar: dict[str, Any]) -> dict[str, Any]:
    """Границы сетки: от начала недели самого раннего дня до конца недели самого позднего."""
    week_start = int(calendar["weekdays"][0]) if calendar["weekdays"] else 1
    days = [date.fromisoformat(r[key]) for r in rows for key in ("start", "finish") if r[key]]
    bounds = [*days, today]
    lo = min(bounds)
    hi = max(bounds)
    first = lo - timedelta(days=(lo.isoweekday() - week_start) % 7)
    last = hi + timedelta(days=(week_start + 6 - hi.isoweekday()) % 7)
    total = (last - first).days + 1
    workdays = sum(1 for n in range(total) if is_work_day(first + timedelta(days=n), calendar))
    return {"from": first.isoformat(), "to": last.isoformat(), "days": total, "workdays": workdays}


def plan_rows(
    conn: sqlite3.Connection,
    board_id: int,
    *,
    ts: int | None = None,
    only_open: bool = True,
    include_archived: bool = False,
    include_subtasks: bool = True,
) -> dict[str, Any]:
    """План доски по связям: строки с датами рабочих дней. В базу не пишет."""
    board_id = int(board_id)
    calendar = calendar_for_board(conn, board_id)
    today = day_of(ts or now(), calendar)
    tasks = board.board_tasks(
        conn,
        board_id,
        only_open=only_open,
        include_archived=include_archived,
        include_subtasks=include_subtasks,
    )
    if len(tasks) > MAX_ROWS:
        tasks = tasks[:MAX_ROWS]
    ids = [int(t["id"]) for t in tasks]
    by_id = {int(t["id"]): t for t in tasks}
    preds: dict[int, list[tuple[int, int]]] = defaultdict(list)
    succs: dict[int, list[tuple[int, int]]] = defaultdict(list)
    edges: list[tuple[int, int, int]] = []
    for link in conn.execute(
        "SELECT l.task_id, l.depends_on, l.lag_days FROM links l "
        "JOIN tasks a ON a.id = l.task_id JOIN tasks b ON b.id = l.depends_on "
        "WHERE a.board_id = ? AND b.board_id = ? ORDER BY l.task_id, l.id",
        (board_id, board_id),
    ):
        to, frm = int(link["task_id"]), int(link["depends_on"])
        if to in by_id and frm in by_id:
            lag = int(link["lag_days"] or 0)
            preds[to].append((frm, lag))
            succs[frm].append((to, lag))
            edges.append((frm, to, lag))
    start, finish, cycle = _schedule(ids, preds, succs, by_id, calendar, today)
    durations = {int(t["id"]): _duration(t) for t in tasks}
    crit = critical_ids(start, finish, preds, succs, durations, calendar)
    columns = {int(c["id"]): c for c in board.columns_of(conn, board_id)}
    rows = []
    for t in tasks:
        task_id = int(t["id"])
        col = columns.get(int(t["column_id"] or 0), {})
        dur = _duration(t)
        rows.append({
            "id": task_id,
            "title": t["title"],
            "column": col.get("name", ""),
            "kind": col.get("kind", ""),
            "assignee": board.display_name(conn, t["assignee_id"]),
            "parent_id": t["parent_id"],
            "start": start[task_id].isoformat() if task_id in start else None,
            "finish": finish[task_id].isoformat() if task_id in finish else None,
            "duration": dur,
            "milestone": dur == 0,
            "manual": t["start_at"] is not None,
            "cycle": task_id in cycle,
            "critical": task_id in crit,
            "planned": _supported(t, preds[task_id]),
        })
    rows.sort(key=lambda r: (r["start"] is None, r["start"] or "", r["id"]))
    return {
        "tz": calendar["tz"],
        "today": today.isoformat(),
        "week_start": int(calendar["weekdays"][0]) if calendar["weekdays"] else 1,
        "weekdays": calendar["weekdays"],
        "holidays": calendar["holidays"],
        "range": _grid(rows, today, calendar),
        "rows": rows,
        "links": [{"from": frm, "to": to, "lag": lag} for frm, to, lag in edges],
    }


def reschedule_board(
    conn: sqlite3.Connection, board_id: int, actor_id: int, *, ts: int | None = None
) -> dict[str, Any]:
    """Считает план и сохраняет его в calc_start/calc_finish, потом отдаёт результат."""
    board_id = int(board_id)
    fresh = plan_rows(conn, board_id, ts=ts)
    calendar = calendar_for_board(conn, board_id)
    changed = 0
    with tx(conn):
        for row in fresh["rows"]:
            task_id = int(row["id"])
            old = conn.execute(
                "SELECT calc_start, calc_finish FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            new_start = day_ts(date.fromisoformat(row["start"]), calendar) if row["start"] else None
            new_finish = day_ts(date.fromisoformat(row["finish"]), calendar) if row["finish"] else None
            if (old["calc_start"], old["calc_finish"]) == (new_start, new_finish):
                continue
            changed += 1
            conn.execute(
                "UPDATE tasks SET calc_start = ?, calc_finish = ? WHERE id = ?",
                (new_start, new_finish, task_id),
            )
        board.audit(
            conn,
            "plan",
            "board",
            board_id,
            actor_id=actor_id,
            area_id=board.area_for_board(conn, board_id),
            board_id=board_id,
            after={"changed": changed},
        )
    result = gantt_data(conn, board_id)
    result["changed"] = changed
    return result


def set_baseline(
    conn: sqlite3.Connection, board_id: int, actor_id: int, *, ts: int | None = None
) -> dict[str, Any]:
    """Фиксирует бейзлайн: снимок текущего расчёта в baseline_start/baseline_finish.
    Отклонение потом считается как разница между расчётом и снимком."""
    board_id = int(board_id)
    fresh = plan_rows(conn, board_id, ts=ts)
    calendar = calendar_for_board(conn, board_id)
    changed = 0
    with tx(conn):
        for row in fresh["rows"]:
            task_id = int(row["id"])
            old = conn.execute(
                "SELECT baseline_start, baseline_finish FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            new_start = day_ts(date.fromisoformat(row["start"]), calendar) if row["start"] else None
            new_finish = day_ts(date.fromisoformat(row["finish"]), calendar) if row["finish"] else None
            if (old["baseline_start"], old["baseline_finish"]) == (new_start, new_finish):
                continue
            changed += 1
            conn.execute(
                "UPDATE tasks SET baseline_start = ?, baseline_finish = ? WHERE id = ?",
                (new_start, new_finish, task_id),
            )
        board.audit(
            conn,
            "baseline",
            "board",
            board_id,
            actor_id=actor_id,
            area_id=board.area_for_board(conn, board_id),
            board_id=board_id,
            after={"changed": changed},
        )
    result = gantt_data(conn, board_id)
    result["changed"] = changed
    return result


def gantt_data(
    conn: sqlite3.Connection,
    board_id: int,
    *,
    only_open: bool = True,
    include_archived: bool = False,
    include_subtasks: bool = True,
    ts: int | None = None,
) -> dict[str, Any]:
    """Сетки гantt-видя: строки по сохранённым расчётным датам, без пересчёта."""
    board_id = int(board_id)
    calendar = calendar_for_board(conn, board_id)
    today = day_of(ts or now(), calendar)
    tasks = board.board_tasks(
        conn,
        board_id,
        only_open=only_open,
        include_archived=include_archived,
        include_subtasks=include_subtasks,
    )
    if len(tasks) > MAX_ROWS:
        tasks = tasks[:MAX_ROWS]
    columns = {int(c["id"]): c for c in board.columns_of(conn, board_id)}
    rows = []
    for t in tasks:
        col = columns.get(int(t["column_id"] or 0), {})
        start = day_of(t["calc_start"], calendar)
        finish = day_of(t["calc_finish"], calendar)
        base_start = day_of(t["baseline_start"], calendar)
        base_finish = day_of(t["baseline_finish"], calendar)
        dur = _duration(t)
        rows.append({
            "id": int(t["id"]),
            "title": t["title"],
            "column": col.get("name", ""),
            "kind": col.get("kind", ""),
            "assignee": board.display_name(conn, t["assignee_id"]),
            "parent_id": t["parent_id"],
            "start": start.isoformat() if start else None,
            "finish": finish.isoformat() if finish else None,
            "baseline_start": base_start.isoformat() if base_start else None,
            "baseline_finish": base_finish.isoformat() if base_finish else None,
            "duration": dur,
            "milestone": dur == 0,
            "manual": t["start_at"] is not None,
            "cycle": False,
            "critical": False,
            "planned": bool(start or finish),
        })
    rows.sort(key=lambda r: (r["start"] is None, r["start"] or "", r["id"]))
    links = [
        {"from": int(link["depends_on"]), "to": int(link["task_id"]), "lag": int(link["lag_days"] or 0)}
        for link in conn.execute(
            "SELECT l.task_id, l.depends_on, l.lag_days FROM links l "
            "JOIN tasks a ON a.id = l.task_id JOIN tasks b ON b.id = l.depends_on "
            "WHERE a.board_id = ? AND b.board_id = ? ORDER BY l.task_id, l.id",
            (board_id, board_id),
        )
    ]
    # критический путь по сохранённому расчёту: latest от конца проекта назад
    starts = {int(r["id"]): date.fromisoformat(r["start"]) for r in rows if r["start"]}
    finishes = {int(r["id"]): date.fromisoformat(r["finish"]) for r in rows if r["finish"]}
    durations = {int(r["id"]): int(r["duration"]) for r in rows}
    preds: dict[int, list[tuple[int, int]]] = defaultdict(list)
    succs: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for link in links:
        preds[link["to"]].append((link["from"], link["lag"]))
        succs[link["from"]].append((link["to"], link["lag"]))
    crit = critical_ids(starts, finishes, preds, succs, durations, calendar)
    for r in rows:
        r["critical"] = int(r["id"]) in crit
    return {
        "tz": calendar["tz"],
        "today": today.isoformat(),
        "week_start": int(calendar["weekdays"][0]) if calendar["weekdays"] else 1,
        "weekdays": calendar["weekdays"],
        "holidays": calendar["holidays"],
        "range": _grid(rows, today, calendar),
        "rows": rows,
        "links": links,
        "planned": sum(1 for r in rows if r["planned"]),
    }
