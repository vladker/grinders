# Пояснения по-русски живут в комментариях: в строках кириллица не смешивается
# с латиницей. Докстринги — только русские.
"""Политики поверх базы: очередь уведомлений, смотритель хранения,
рабочий день, календарь и агрегаты аналитики.

Здесь нет мессенджер: функции работают с базой и возвращают словари.
Тексты для человека собирает render.py, отправку делает bot.py.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from . import board
from .db import now

# Дней хранения по объектам: значения по умолчанию, если политика не задана.
RETENTION_DEFAULTS = {
    "tasks": (365, "archive"),
    "events": (365, "delete"),
    "cards": (180, "delete"),
    "attachments": (365, "delete"),
    "notifications": (30, "delete"),
    "audit": (365, "delete"),
    "undo": (30, "delete"),
    "views": (120, "archive"),
    "deliveries": (30, "delete"),
}
RETENTION_TARGETS = tuple(sorted(RETENTION_DEFAULTS))
EXPIRE_ACTIONS = ("delete", "archive", "keep")

# Кого уведомлять по умолчанию: владелец задачи, исполнитель, помощники.
NOTIFY_DEFAULT = "owner,executor,helpers"

# --- очередь уведомлений -----------------------------------------------


def wants_notice(
    conn: sqlite3.Connection, user_id: int, task: dict[str, Any], role: str | None = None
) -> bool:
    """Подписка пользователя на уведомления задачи, с учётом роли участника."""
    prefs = board.settings_for(conn, "notify", user_id) or {}
    kinds = str(prefs.get("kinds", NOTIFY_DEFAULT))
    if kinds in ("", "off", "none"):
        return False
    allowed = [k.strip() for k in kinds.split(",")]
    return kinds == "*" or role is None or role in allowed


def enqueue(
    conn: sqlite3.Connection, user_id: int, kind: str, payload: dict[str, Any], task_id: int | None = None
) -> dict[str, Any] | None:
    """Ставит уведомление в очередь; подписка проверяется при постановке."""
    if task_id is not None:
        task = board.get_task(conn, int(task_id))
        role = payload.get("role") or None
        if not wants_notice(conn, user_id, task, str(role) if role is not None else None):
            return None
    cur = conn.execute(
        "INSERT INTO notifications (user_id, task_id, kind, payload, status, created_at) "
        "VALUES (?, ?, ?, ?, 'queued', ?)",
        (user_id, task_id, kind, json.dumps(payload, ensure_ascii=False), now()),
    )
    return {"id": int(cur.lastrowid), "user_id": user_id, "kind": kind, "payload": payload}


def queue_watch_notices(conn: sqlite3.Connection, task_id: int, action: str) -> None:
    """Закрытие и комментарии задачи доходят до подписчиков (кнопка «🔔 следить»)."""
    if action not in ("move", "note"):
        return
    task = board.get_task(conn, task_id)
    if action == "move" and task["closed_at"] is None:
        return  # обычные переезды подписчиков не будят
    last = conn.execute(
        "SELECT actor_id, detail FROM events WHERE task_id = ? ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    actor = int(last["actor_id"]) if last else 0
    what = "closed" if action == "move" else "note"
    for uid in board.watchers_of(conn, task_id):
        if uid == actor:
            continue
        enqueue(
            conn, uid, "watch",
            {
                "task": task_id, "title": task["title"],
                "actor": board.display_name(conn, actor),
                "what": what, "text": str((last["detail"] if last else "") or "")[:200],
            },
            task_id,
        )


def pending(conn: sqlite3.Connection, limit: int = 20) -> list[dict[str, Any]]:
    """ queued уведомления для отправки; отправляет их слой мессенджера. """
    rows = conn.execute(
        "SELECT * FROM notifications WHERE status = 'queued' ORDER BY id LIMIT ?",
        (min(int(limit), 100),),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["payload"] = json.loads(d["payload"] or "{}")
        out.append(d)
    return out


def mark_sent(conn: sqlite3.Connection, notification_id: int, *, failed: bool = False) -> None:
    status = "failed" if failed else "sent"
    conn.execute(
        "UPDATE notifications SET status = ?, sent_at = ?, attempts = attempts + 1 WHERE id = ?",
        (status, now(), int(notification_id)),
    )


# --- хранение -----------------------------------------------------------


def policy(conn: sqlite3.Connection, target: str, scope: str, scope_id: int) -> tuple[int, str]:
    row = conn.execute(
        "SELECT days, on_expire FROM retention_policies WHERE scope = ? AND scope_id = ? AND target = ?",
        (scope, scope_id, target),
    ).fetchone()
    if row is None:
        return RETENTION_DEFAULTS[target]
    return int(row["days"]), str(row["on_expire"])


def set_policy(
    conn: sqlite3.Connection, target: str, scope: str, scope_id: int, days: int, on_expire: str
) -> None:
    if target not in RETENTION_TARGETS:
        raise board.BadInput("данных с таким именем нет")
    if on_expire not in EXPIRE_ACTIONS:
        raise board.BadInput("действия по истечении нет")
    conn.execute(
        "INSERT INTO retention_policies (scope, scope_id, target, days, on_expire, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(scope, scope_id, target) "
        "DO UPDATE SET days = excluded.days, on_expire = excluded.on_expire",
        (scope, scope_id, target, int(days), on_expire, now()),
    )


# Тихое окно: выходные весь день; ночь — по глобальной настройке «quiet_hours»
# вида «22-09» (по умолчанию), «off» — ночной тишины нет. В тихое время бот не
# шлёт напоминания, уведомлений, стендапов и сводок; очереди копят и догоняют
# в ближайшее рабочее окно.
QUIET_FROM_HOUR = 22
QUIET_TO_HOUR = 9
QUIET_SPEC = re.compile(r"(\d{1,2})\s*[\-–]\s*(\d{1,2})")


def quiet_hours_of(conn: sqlite3.Connection | None) -> str:
    """Действующее ночное окно: «22-09» или «off»; пусто — значения по умолчанию."""
    if conn is None:
        return f"{QUIET_FROM_HOUR:02}-{QUIET_TO_HOUR:02}"
    prefs = board.settings_for(conn, "quiet_hours") or {}
    return str(prefs.get("value", "") or "").strip().lower()


def quiet(ts: int, tz: ZoneInfo, conn: sqlite3.Connection | None = None) -> bool:
    """Сейчас тишина: суббота/воскресенье или ночное окно настройки."""
    local = datetime.fromtimestamp(ts, tz)
    if local.weekday() >= 5:
        return True  # выходные — как заказчик просил, весь день
    spec = quiet_hours_of(conn)
    if spec in ("off", "нет", "выкл"):
        return False
    if spec:
        m = QUIET_SPEC.fullmatch(spec)
        if not m:
            return False
        start, end = int(m.group(1)) % 24, int(m.group(2)) % 24
    else:
        start, end = QUIET_FROM_HOUR, QUIET_TO_HOUR
    if start == end:
        return False
    if start < end:  # дневное окно, например «12-14»
        return start <= local.hour < end
    return local.hour >= start or local.hour < end


def run_retention(conn: sqlite3.Connection, ts: int | None = None) -> dict[str, int]:
    """Один проход смотрителя: по каждой политике своё действие; счётчики в ответ."""
    ts = ts or now()
    removed: dict[str, int] = {}
    for target in RETENTION_TARGETS:
        for row in conn.execute(
            "SELECT scope, scope_id, days, on_expire FROM retention_policies WHERE target = ?", (target,)
        ):
            days, action = int(row["days"]), str(row["on_expire"])
            if action == "keep":
                continue
            counts = _apply_retention(conn, target, str(row["scope"]), int(row["scope_id"]),
                                     ts - days * 86400, action)
            for name, n in counts.items():
                removed[name] = removed.get(name, 0) + n
    # Без заданной политики действует значение по умолчанию для всей базы.
    for target, (days, action) in RETENTION_DEFAULTS.items():
        if conn.execute("SELECT 1 FROM retention_policies WHERE target = ? LIMIT 1", (target,)).fetchone():
            continue
        counts = _apply_retention(conn, target, "global", 0, ts - days * 86400, action)
        for name, n in counts.items():
            removed[name] = removed.get(name, 0) + n
    return removed


def _apply_retention(
    conn: sqlite3.Connection, target: str, scope: str, scope_id: int, cut: int, action: str
) -> dict[str, int]:
    table = {
        "tasks": "tasks",
        "events": "events",
        "cards": "cards",
        "attachments": "attachments",
        "notifications": "notifications",
        "audit": "audit_log",
        "undo": "undo",
        "views": "task_views",
        "deliveries": "webhook_deliveries",
    }[target]
    column = {
        "tasks": "closed_at",
        "events": "created_at",
        "cards": "created_at",
        "attachments": "created_at",
        "notifications": "created_at",
        "audit": "created_at",
        "undo": "created_at",
        "views": "last_used_at",
        "deliveries": "created_at",
    }[target]
    if target in ("tasks", "views") and action == "archive":
        params: list[Any] = [now(), cut]
        sql = f"UPDATE {table} SET archived_at = ? WHERE {column} < ? AND archived_at IS NULL"
        if column == "last_used_at":
            sql = f"UPDATE {table} SET archived_at = ? WHERE {column} IS NULL OR {column} < ?"
        if scope == "area":
            if table == "tasks":
                sql = (
                    f"UPDATE {table} SET archived_at = ? WHERE {column} < ? AND archived_at IS NULL "
                    "AND board_id IN (SELECT id FROM boards WHERE area_id = ?)"
                )
                params.append(scope_id)
            else:
                sql += " AND area_id = ?"
                params.append(scope_id)
        elif scope == "board" and table == "tasks":
            sql += " AND board_id = ?"
            params.append(scope_id)
        return {target: conn.execute(sql, params).rowcount}
    sql = f"DELETE FROM {table} WHERE {column} < ?"
    params = [cut]
    if scope == "area":
        if table == "tasks":
            sql = (
                "DELETE FROM tasks WHERE closed_at < ? "
                "AND board_id IN (SELECT id FROM boards WHERE area_id = ?)"
            )
            params.append(scope_id)
        else:
            sql += " AND area_id = ?"
            params.append(scope_id)
    elif scope == "board":
        sql += " AND board_id = ?"
        params.append(scope_id)
    return {target: conn.execute(sql, params).rowcount}


# --- исходящие вебхуки -----------------------------------------------------


def create_webhook(
    conn: sqlite3.Connection, area_id: int, actor_id: int, url: str,
    events: str = "*", secret: str | None = None, board_id: int | None = None,
) -> dict[str, Any]:
    """Подписка области на события: '*' или список «create,move,close»."""
    board.require(conn, actor_id, int(area_id), "settings.manage")
    if not str(url).startswith(("http://", "https://")):
        raise board.BadInput("адрес вебхука должен начинаться с http")
    cur = conn.execute(
        "INSERT INTO webhooks (area_id, board_id, url, secret, events, created_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (int(area_id), board_id, str(url), secret, events.strip(), int(actor_id), now()),
    )
    return dict(conn.execute("SELECT * FROM webhooks WHERE id = ?", (cur.lastrowid,)).fetchone())


def list_webhooks(conn: sqlite3.Connection, area_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM webhooks WHERE area_id = ? AND disabled_at IS NULL ORDER BY id", (int(area_id),)
    ).fetchall()
    return [dict(r) for r in rows]


def delete_webhook(conn: sqlite3.Connection, hook_id: int, actor_id: int) -> None:
    row = conn.execute("SELECT * FROM webhooks WHERE id = ?", (int(hook_id),)).fetchone()
    if row is None:
        raise board.NotFound("нет такого вебхука")
    board.require(conn, actor_id, int(row["area_id"]), "settings.manage")
    conn.execute("UPDATE webhooks SET disabled_at = ? WHERE id = ?", (now(), int(hook_id)))


def queue_webhooks(conn: sqlite3.Connection, task_id: int, event: str) -> None:
    """Событие по задаче раскладывается в очередь доставки нужным вебхукам."""
    t = conn.execute(
        "SELECT t.*, c.name AS column_name, b.area_id, b.id AS bid FROM tasks t "
        "JOIN columns c ON c.id = t.column_id JOIN boards b ON b.id = t.board_id WHERE t.id = ?",
        (int(task_id),),
    ).fetchone()
    if t is None:
        return
    for hook in conn.execute(
        "SELECT * FROM webhooks WHERE area_id = ? AND disabled_at IS NULL", (int(t["area_id"]),)
    ):
        wanted = [x.strip() for x in str(hook["events"]).split(",")]
        if "*" not in wanted and event not in wanted:
            continue
        if hook["board_id"] is not None and int(hook["board_id"]) != int(t["bid"]):
            continue
        payload = {
            "hook_id": int(hook["id"]),
            "event": event,
            "task": {
                "id": int(t["id"]),
                "title": str(t["title"]),
                "column": str(t["column_name"]),
                "assignee": board.display_name(conn, t["assignee_id"]),
                "priority": int(t["priority"] or 1),
                "due_at": t["due_at"],
                "board": int(t["bid"]),
            },
        }
        conn.execute(
            "INSERT INTO webhook_deliveries (webhook_id, task_id, event, payload, created_at, "
            "next_attempt_at) VALUES (?, ?, ?, ?, ?, ?)",
            (int(hook["id"]), int(task_id), event, json.dumps(payload, ensure_ascii=False), now(), now()),
        )


def pending_deliveries(conn: sqlite3.Connection, limit: int = 10) -> list[dict[str, Any]]:
    ts = now()
    rows = conn.execute(
        "SELECT d.*, w.url, w.secret FROM webhook_deliveries d JOIN webhooks w ON w.id = d.webhook_id "
        "WHERE d.status = 'pending' AND (d.next_attempt_at IS NULL OR d.next_attempt_at <= ?) "
        "ORDER BY d.id LIMIT ?",
        (ts, min(int(limit), 50)),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["payload"] = json.loads(d["payload"] or "{}")
        out.append(d)
    return out


def mark_delivery(
    conn: sqlite3.Connection, delivery_id: int, *, ok: bool, error: str = "", max_attempts: int = 5
) -> None:
    row = conn.execute("SELECT attempts FROM webhook_deliveries WHERE id = ?", (int(delivery_id),)).fetchone()
    attempts = int(row["attempts"] or 0) + 1 if row else 1
    if ok:
        conn.execute(
            "UPDATE webhook_deliveries SET status = 'sent', sent_at = ?, attempts = ?, "
            "last_error = NULL WHERE id = ?",
            (now(), attempts, int(delivery_id)),
        )
        return
    status = "dead_letter" if attempts >= max_attempts else "pending"
    delay = 300 * attempts
    conn.execute(
        "UPDATE webhook_deliveries SET status = ?, attempts = ?, last_error = ?, next_attempt_at = ? "
        "WHERE id = ?",
        (status, attempts, str(error)[:300], now() + delay, int(delivery_id)),
    )


# --- рабочий день и календарь -------------------------------------------


def day_of(ts: int, tz_name: str = "UTC") -> str:
    return datetime.fromtimestamp(int(ts), ZoneInfo(tz_name)).strftime("%Y-%m-%d")


def is_late(task: dict[str, Any], ts: int | None = None) -> bool:
    ts = ts or now()
    return task.get("due_at") is not None and task.get("closed_at") is None and int(task["due_at"]) < ts


def stale_days(task: dict[str, Any], ts: int | None = None) -> float:
    ts = ts or now()
    return round((ts - int(task["updated_at"])) / 86400.0, 1)


def calendar_of(conn: sqlite3.Connection, board_id: int, ts: int | None = None) -> dict[str, Any]:
    """Вехи и сроки: что просрочено, что в ближайшие дни, что закрыто."""
    ts = ts or now()
    milestones: list[dict[str, Any]] = []
    late: list[dict[str, Any]] = []
    soon: list[dict[str, Any]] = []
    done: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT t.*, COALESCE(tt.name, 'задача') AS type_name FROM tasks t "
        "LEFT JOIN task_types tt ON tt.id = t.type_id WHERE t.board_id = ? AND t.due_at IS NOT NULL",
        (board_id,),
    ).fetchall()
    for r in rows:
        d = dict(r)
        days_left = round((int(d["due_at"]) - ts) / 86400.0, 1)
        item = {
            "id": int(d["id"]),
            "title": str(d["title"]),
            "due_at": int(d["due_at"]),
            "days_left": days_left,
            "type": str(d["type_name"]),
        }
        if d["closed_at"] is not None:
            done.append(item)
        elif days_left < 0:
            late.append(item)
        elif days_left <= 14:
            soon.append(item)
        elif str(d["type_name"]) == "веха":
            milestones.append(item)
    return {
        "board_id": board_id,
        "ts": ts,
        "milestones": milestones,
        "late": late,
        "soon": soon,
        "done": done,
    }


# --- аналитика -----------------------------------------------------------


def focus(conn: sqlite3.Connection, board_id: int, ts: int | None = None) -> dict[str, Any]:
    """Состояние работы сейчас: сколько в каждой колонке и кто что держит."""
    ts = ts or now()
    by_status: dict[str, int] = {}
    limits: dict[str, int | None] = {}
    for c in conn.execute("SELECT * FROM columns WHERE board_id = ? ORDER BY position", (board_id,)):
        n = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE column_id = ? AND closed_at IS NULL AND archived_at IS NULL",
            (int(c["id"]),),
        ).fetchone()[0]
        by_status[str(c["name"])] = int(n)
        limits[str(c["name"])] = c["wip_limit"]
    per_person: dict[int, int] = {}
    for row in conn.execute(
        "SELECT assignee_id, COUNT(*) AS n FROM tasks "
        "WHERE board_id = ? AND closed_at IS NULL AND archived_at IS NULL GROUP BY assignee_id",
        (board_id,),
    ):
        if row["assignee_id"] is not None:
            per_person[int(row["assignee_id"])] = int(row["n"])
    return {
        "board_id": board_id,
        "ts": ts,
        "by_status": by_status,
        "limits": limits,
        "over_limit": {k: v for k, v in by_status.items() if limits.get(k) and v > int(limits[k])},
        "per_person": per_person,
    }


def aging(conn: sqlite3.Connection, board_id: int, ts: int | None = None) -> list[dict[str, Any]]:
    ts = ts or now()
    rows = conn.execute(
        "SELECT t.*, c.name AS column_name FROM tasks t JOIN columns c ON c.id = t.column_id "
        "WHERE t.board_id = ? AND t.closed_at IS NULL",
        (board_id,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["days_in_column"] = round((ts - int(d["updated_at"])) / 86400.0, 1)
        d["age_days"] = round((ts - int(d["created_at"])) / 86400.0, 1)
        out.append(d)
    return sorted(out, key=lambda d: -d["days_in_column"])


def block_reasons(conn: sqlite3.Connection, board_id: int, ts: int | None = None) -> dict[str, int]:
    ts = ts or now()
    out: dict[str, int] = {}
    rows = conn.execute(
        "SELECT t.blocked_reason FROM tasks t JOIN columns c ON c.id = t.column_id "
        "WHERE t.board_id = ? AND c.kind = 'blocked' AND t.closed_at IS NULL",
        (board_id,),
    ).fetchall()
    for r in rows:
        reason = str(r["blocked_reason"] or "без причины")
        out[reason] = out.get(reason, 0) + 1
    return out


def throughput(
    conn: sqlite3.Connection, board_id: int, days: int = 30, ts: int | None = None
) -> dict[str, Any]:
    ts = ts or now()
    done_by_type: dict[str, int] = {}
    for row in conn.execute(
        "SELECT COALESCE(tt.name, 'задача') AS name, COUNT(*) AS n FROM tasks t "
        "LEFT JOIN task_types tt ON tt.id = t.type_id "
        "WHERE t.board_id = ? AND t.closed_at >= ? GROUP BY tt.name",
        (board_id, ts - int(days) * 86400),
    ).fetchall():
        done_by_type[str(row["name"])] = int(row["n"])
    closed = conn.execute(
        "SELECT t.* FROM tasks t WHERE t.board_id = ? AND t.closed_at IS NOT NULL", (board_id,)
    ).fetchall()
    durations = [(int(r["closed_at"]) - int(r["created_at"])) / 86400.0 for r in closed]
    distribution: dict[str, int] = {}
    for c in conn.execute("SELECT * FROM columns WHERE board_id = ?", (board_id,)):
        n = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE column_id = ? AND closed_at IS NOT NULL", (int(c["id"]),)
        ).fetchone()[0]
        distribution[str(c["name"])] = int(n)
    return {
        "days": int(days),
        "done_by_type": done_by_type,
        "closed_total": len(closed),
        "avg_lead_days": round(sum(durations) / len(durations), 1) if durations else 0.0,
        "distribution": distribution,
        "block_reasons": block_reasons(conn, board_id, ts),
    }


def workload(conn: sqlite3.Connection, user_id: int, days: int = 5, ts: int | None = None) -> dict[str, Any]:
    ts = ts or now()
    open_tasks = conn.execute(
        "SELECT t.*, c.name AS column_name FROM tasks t JOIN columns c ON c.id = t.column_id "
        "WHERE t.assignee_id = ? AND t.closed_at IS NULL AND t.archived_at IS NULL",
        (user_id,),
    ).fetchall()
    # соисполнительство: помогать — такая же загрузка, как вести задачу самому
    helping = conn.execute(
        "SELECT t.*, c.name AS column_name FROM tasks t JOIN columns c ON c.id = t.column_id "
        "JOIN task_helpers h ON h.task_id = t.id AND h.user_id = ? "
        "WHERE t.closed_at IS NULL AND t.archived_at IS NULL",
        (user_id,),
    ).fetchall()
    all_tasks = list(open_tasks) + list(helping)
    late = [r for r in all_tasks if is_late(dict(r), ts)]
    soon = [r for r in all_tasks if r["due_at"] and int(r["due_at"]) <= ts + int(days) * 86400]
    return {
        "user_id": user_id,
        "open": len(all_tasks),
        "helping": len(helping),
        "late": len(late),
        "due_within_days": len(soon),
    }


# --- рабочие дни и праздники -------------------------------------------

DEFAULT_TZ = "Europe/Moscow"
DEFAULT_WEEKDAYS = (1, 2, 3, 4, 5)
DEFAULT_WORK_START = "09:00"
DEFAULT_WORK_END = "18:00"


def _setting_value(
    conn: sqlite3.Connection, key: str, user_id: int, *, area_id: int | None, board_id: int | None
) -> Any:
    """Настройка по каскаду: простое значение или сам объект, если он записан."""
    prefs = board.settings_for(conn, key, user_id, area_id=area_id, board_id=board_id)
    return prefs.get("value", prefs)


def _parse_weekdays(raw: Any) -> list[int]:
    """Числа рабочих дней от 1 до 7; список или строка через запятую, прочее игнорируется."""
    items = raw if isinstance(raw, list) else str(raw).split(",")
    days = set()
    for item in items:
        try:
            n = int(str(item).strip())
        except ValueError:
            continue
        if 1 <= n <= 7:
            days.add(n)
    return sorted(days)


def _parse_holidays(raw: Any) -> list[str]:
    """Даты праздников через дефис; список или строка через запятую, мусор игнорируется."""
    items = raw if isinstance(raw, list) else str(raw).split(",")
    out: list[str] = []
    for item in items:
        try:
            day = datetime.fromisoformat(str(item).strip())
        except ValueError:
            continue
        out.append(day.date().isoformat())
    return sorted(set(out))


def _parse_clock(raw: Any, fallback: str) -> str:
    """Время вида часы и минуты пополам с дефисом; иначе значение по умолчанию."""
    try:
        moment = datetime.strptime(str(raw).strip(), "%H:%M")
    except ValueError:
        return fallback
    return moment.strftime("%H:%M")


def _zone(name: Any) -> ZoneInfo:
    """Пояс по имени; при неудаче — московский, чтобы календарь не ломался."""
    try:
        return ZoneInfo(str(name))
    except (KeyError, ValueError):
        return ZoneInfo(DEFAULT_TZ)


def work_calendar(
    conn: sqlite3.Connection, user_id: int, *, area_id: int | None = None, board_id: int | None = None
) -> dict[str, Any]:
    """Рабочий календарь человека: пояс, рабочие дни недели, праздники, рабочие часы."""
    prefs = {
        key: _setting_value(conn, key, user_id, area_id=area_id, board_id=board_id)
        for key in ("tz", "weekdays", "holidays", "work_start", "work_end")
    }
    return {
        "tz": str(prefs["tz"] or DEFAULT_TZ),
        "weekdays": _parse_weekdays(prefs["weekdays"]) or list(DEFAULT_WEEKDAYS),
        "holidays": _parse_holidays(prefs["holidays"]),
        "work_start": _parse_clock(prefs["work_start"], DEFAULT_WORK_START),
        "work_end": _parse_clock(prefs["work_end"], DEFAULT_WORK_END),
    }


def _work_day_ok(day, calendar: dict[str, Any]) -> bool:
    """День недели входит в рабочие и дата не праздник."""
    return day.isoweekday() in calendar["weekdays"] and day.isoformat() not in calendar["holidays"]


def is_work_day(
    conn: sqlite3.Connection,
    user_id: int,
    ts: int,
    *,
    area_id: int | None = None,
    board_id: int | None = None,
) -> bool:
    """Рабочий ли день по календарю человека; дата считается в его поясе."""
    calendar = work_calendar(conn, user_id, area_id=area_id, board_id=board_id)
    day = datetime.fromtimestamp(int(ts), _zone(calendar["tz"])).date()
    return _work_day_ok(day, calendar)


def work_days_between(
    conn: sqlite3.Connection,
    user_id: int,
    start_ts: int,
    end_ts: int,
    *,
    area_id: int | None = None,
    board_id: int | None = None,
) -> int:
    """Рабочие дни между моментами: конец включается, начало нет; минус при обратном порядке."""
    calendar = work_calendar(conn, user_id, area_id=area_id, board_id=board_id)
    tz = _zone(calendar["tz"])
    first = datetime.fromtimestamp(int(start_ts), tz).date()
    last = datetime.fromtimestamp(int(end_ts), tz).date()
    sign = 1
    if last < first:
        first, last, sign = last, first, -1
    count = 0
    day = first + timedelta(days=1)
    while day <= last:
        if _work_day_ok(day, calendar):
            count += 1
        day += timedelta(days=1)
    return sign * count


def work_days_until(
    conn: sqlite3.Connection,
    user_id: int,
    due_at: int | None,
    *,
    ts: int | None = None,
    area_id: int | None = None,
    board_id: int | None = None,
) -> int:
    """Рабочие дни от момента до срока; минус, если срок уже прошёл; ноль, если срока нет."""
    if due_at is None:
        return 0
    return work_days_between(conn, user_id, ts or now(), int(due_at), area_id=area_id, board_id=board_id)


def work_end_ts(
    conn: sqlite3.Connection,
    user_id: int,
    ts: int,
    *,
    area_id: int | None = None,
    board_id: int | None = None,
) -> int:
    """Конец рабочего дня: тот же день, если момент внутри него; иначе ближайший рабочий день.

    Если момент уже после рабочих часов, считается конец того же дня: на него и
    ставится ближайший срок.
    """
    calendar = work_calendar(conn, user_id, area_id=area_id, board_id=board_id)
    tz = _zone(calendar["tz"])
    day = datetime.fromtimestamp(int(ts), tz).date()
    while not _work_day_ok(day, calendar):
        day += timedelta(days=1)
    hh, mm = calendar["work_end"].split(":")
    end = datetime(day.year, day.month, day.day, int(hh), int(mm), tzinfo=tz)
    return int(end.timestamp())
