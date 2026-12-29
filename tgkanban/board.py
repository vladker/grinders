"""Ядро борда: области, команды, роли, задачи, переходы, лимиты, отмена.

Слой не знает про мессенджер: только база и чистые функции. Любая ошибка —
подкласс BoardError, его текст можно показать человеку как есть.

Правила прав (стандартный набор ролей):
  наблюдатель  — только чтение
  участник     — создаёт задачи, ведёт свои и взятые из очереди без исполнителя
  руководитель — любые задачи, лимиты начала, состав команды
  админ        — колонки, роли, архив области
  владелец     — удаление области
"""

from __future__ import annotations

import csv
import difflib
import io
import json
import re
import secrets
import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .db import now
from .times import DAY_END, next_occurrence, parse_due, parse_recurrence


class BoardError(Exception):
    """База всех ошибок борда; текст уже человеческий."""


class NotFound(BoardError):
    """Задача, область или колонка не найдены."""


class Forbidden(BoardError):
    """Роль не даёт делать это действие."""


class WipLimit(BoardError):
    """Колонка заполнена: больше задач в неё брать нельзя."""


class BadMove(BoardError):
    """Переход невозможен."""


class BadInput(BoardError):
    """Команда неполная или значение непонятное."""


class Archived(BoardError):
    """Объект в архиве: он читается, но уже не меняется."""


ROLE_ORDER = ("viewer", "requester", "member", "manager", "admin", "owner")
ROLE_RANK = {role: i for i, role in enumerate(ROLE_ORDER)}
ROLE_LABEL = {
    "guest": "гость",
    "owner": "владелец",
    "admin": "админ",
    "manager": "руководитель",
    "member": "участник",
    "requester": "проситель",
    "viewer": "наблюдатель",
}

_NEW: dict[str, frozenset[str]] = {
    "viewer": frozenset(),
    "requester": frozenset(
        {
            "task.create",
            "task.comment",
            "task.attach",
            "task.update.free",
            "task.update.self",
        }
    ),
    "member": frozenset(
        {
            "task.create",
            "task.comment",
            "task.attach",
            "task.update.free",
            "task.update.self",
            "task.delete.own",
            "note.delete.own",
            "view.create",
            "task.type.set",
        }
    ),
    "manager": frozenset(
        {
            "task.update.any",
            "task.delete.any",
            "note.delete.any",
            "wip.set",
            "member.manage",
            "team.manage",
            "plan.run",
        }
    ),
    "admin": frozenset(
        {
            "column.manage",
            "role.assign",
            "role.transfer",
            "area.archive",
            "area.unarchive",
            "area.rename",
            "board.create",
            "board.manage",
            "board.rename",
            "type.manage",
            "label.manage",
            "theme.delete",
            "settings.manage",
            "retention.set",
            "audit.read",
            "view.manage",
        }
    ),
    "owner": frozenset({"area.delete", "role.owner"}),
}

# Роль получает всё, что умеют роли ниже неё.
PERMISSIONS: dict[str, frozenset[str]] = {}
_acc: set[str] = set()
for _role in ROLE_ORDER:
    _acc |= set(_NEW[_role])
    PERMISSIONS[_role] = frozenset(_acc)
PERMISSIONS["guest"] = frozenset({"board.read"})

PRIO_LABEL = {0: "низкий", 1: "обычный", 2: "высокий", 3: "критичный"}
PRIO_ALIASES = {
    "0": 0,
    "низкий": 0,
    "low": 0,
    "низ": 0,
    "1": 1,
    "обычный": 1,
    "normal": 1,
    "норм": 1,
    "": 1,
    "2": 2,
    "высокий": 2,
    "high": 2,
    "выс": 2,
    "3": 3,
    "критичный": 3,
    "critical": 3,
    "крит": 3,
    "аврал": 3,
}


def allowed(role: str | None, action: str) -> bool:
    return action in PERMISSIONS.get(role or "guest", PERMISSIONS["guest"])


def _last_id(cur: sqlite3.Cursor) -> int:
    """sqlite3 отдаёт lastrowid как int | None; дальше по коду нужен точно int."""
    if cur.lastrowid is None:
        raise BoardError("база не вернула идентификатор записи")
    return int(cur.lastrowid)


# --- люди -------------------------------------------------------------


def ensure_user(
    conn: sqlite3.Connection, user_id: int, username: str | None = None, full_name: str | None = None
) -> None:
    conn.execute(
        """
        INSERT INTO users (tg_user_id, username, full_name, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(tg_user_id) DO UPDATE SET
            last_seen = excluded.last_seen,
            username  = COALESCE(excluded.username, users.username),
            full_name = COALESCE(excluded.full_name, users.full_name)
        """,
        (user_id, username, full_name, now(), now()),
    )


def user_by_username(conn: sqlite3.Connection, username: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM users WHERE lower(username) = lower(?)", (username.lstrip("@"),)
    ).fetchone()


def display_name(conn: sqlite3.Connection, user_id: int | None) -> str:
    if user_id is None:
        return "без исполнителя"
    row = conn.execute("SELECT username, full_name FROM users WHERE tg_user_id = ?", (user_id,)).fetchone()
    if row is None:
        return f"id{user_id}"
    return "@" + row["username"] if row["username"] else (row["full_name"] or f"id{user_id}")


# --- настройки, аудит --------------------------------------------------

# Порядок каскада настроек: слой ниже перекрывает слой выше.
SETTINGS_ORDER = ("global", "group", "area", "board", "user")


def _cascades(
    user_id: int | None,
    *,
    area_id: int | None,
    board_id: int | None,
    group_id: int | None,
) -> list[tuple[str, int | None]]:
    """Слои каскада по порядку: от общего к личному; пустые слои пропускаются."""
    ids = {"global": 0, "group": group_id, "area": area_id, "board": board_id, "user": user_id}
    return [(scope, ids[scope]) for scope in SETTINGS_ORDER if ids[scope] is not None]



def _setting_dict(raw: str | None) -> dict[str, Any]:
    """Значение настройки: объект, если он записан как JSON, иначе одно значение."""
    if raw is None:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {"value": raw}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


def settings_for(
    conn: sqlite3.Connection,
    key: str,
    user_id: int | None = None,
    *,
    area_id: int | None = None,
    board_id: int | None = None,
    group_id: int | None = None,
) -> dict[str, Any]:
    """Настройка ключа по каскаду: общий слой, затем группа, область, доска, человек."""
    merged: dict[str, Any] = {}
    legacy = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if legacy is not None:
        merged.update(_setting_dict(legacy["value"]))
    for scope, scope_id in _cascades(user_id, area_id=area_id, board_id=board_id, group_id=group_id):
        row = conn.execute(
            "SELECT value FROM settings_scoped WHERE scope = ? AND scope_id = ? AND key = ?",
            (scope, int(scope_id), key),
        ).fetchone()
        if row is not None:
            merged.update(_setting_dict(row["value"]))
    return merged


def get_settings(
    conn: sqlite3.Connection,
    user_id: int,
    *,
    area_id: int | None = None,
    board_id: int | None = None,
    group_id: int | None = None,
) -> dict[str, Any]:
    """Все настройки человека: тот же порядок слоёв, что и у чтения одного ключа."""
    out: dict[str, Any] = {}
    for row in conn.execute("SELECT key, value FROM settings"):
        out[str(row["key"])] = _setting_dict(row["value"])
    for scope, scope_id in _cascades(user_id, area_id=area_id, board_id=board_id, group_id=group_id):
        for row in conn.execute(
            "SELECT key, value FROM settings_scoped WHERE scope = ? AND scope_id = ?",
            (scope, int(scope_id)),
        ):
            out[str(row["key"])] = _setting_dict(row["value"])
    return out


def set_setting(
    conn: sqlite3.Connection,
    key: str,
    value: Any,
    *,
    scope: str = "global",
    scope_id: int = 0,
    actor_id: int | None = None,
    area_id: int | None = None,
) -> None:
    """Запись настройки в свой слой; право проверяется, если назван автор.

    Общий слой пишется и в старую таблицу settings, чтобы чтение прошлых
    версий продолало работать. Другие слои в неё не пишутся: иначе личный
    слой стал бы общим для всех.
    """
    if scope not in SETTINGS_ORDER:
        raise BadInput("слой настройки: общий, группа, область, доска или человек")
    if actor_id is not None and area_id is not None:
        require(conn, int(actor_id), int(area_id), "settings.manage")
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if scope == "global":
        conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, text, now()),
        )
        return
    conn.execute(
        "INSERT INTO settings_scoped (scope, scope_id, key, value, updated_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(scope, scope_id, key) DO UPDATE SET value = excluded.value, "
        "updated_at = excluded.updated_at",
        (scope, int(scope_id), key, text, now()),
    )


def audit(
    conn: sqlite3.Connection,
    action: str,
    target_type: str,
    target_id: int | None,
    *,
    actor_id: int | None = None,
    area_id: int | None = None,
    board_id: int | None = None,
    before: Any = None,
    after: Any = None,
) -> None:
    """Строка журнала: что, с чем, кем и как было до."""
    conn.execute(
        "INSERT INTO audit_log (area_id, board_id, user_id, action, target_type, target_id, "
        "before, after, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            area_id,
            board_id,
            actor_id,
            action,
            target_type,
            target_id,
            json.dumps(before, ensure_ascii=False) if before is not None else None,
            json.dumps(after, ensure_ascii=False) if after is not None else None,
            now(),
        ),
    )


def _audit(
    conn: sqlite3.Connection,
    area_id: int,
    actor_id: int | None,
    action: str,
    target_type: str,
    target_id: int | None,
    before: Any = None,
    after: Any = None,
) -> None:
    """Короткая запись журнала для области: та же строка, что пишет audit()."""
    audit(
        conn,
        action,
        target_type,
        target_id,
        actor_id=actor_id,
        area_id=int(area_id),
        before=before,
        after=after,
    )


def read_audit(
    conn: sqlite3.Connection,
    area_id: int,
    *,
    limit: int = 20,
    action: str | None = None,
    target_type: str | None = None,
    user_id: int | None = None,
) -> list[dict[str, Any]]:
    """Журнал области; право на чтение проверяется, если назван человек."""
    if user_id is not None:
        require(conn, int(user_id), int(area_id), "audit.read")
    sql = "SELECT * FROM audit_log WHERE area_id = ?"
    params: list[Any] = [area_id]
    if action:
        sql += " AND action = ?"
        params.append(action)
    if target_type:
        sql += " AND target_type = ?"
        params.append(target_type)
    if user_id is not None:
        sql += " AND user_id = ?"
        params.append(int(user_id))
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(min(int(limit), 100))
    out = []
    for row in conn.execute(sql, params):
        d = dict(row)
        d["before"] = json.loads(d["before"]) if d["before"] else None
        d["after"] = json.loads(d["after"]) if d["after"] else None
        d["actor"] = display_name(conn, d["user_id"])
        out.append(d)
    return out


# --- области, команды, роли -------------------------------------------


def slugify(name: str) -> str:
    # Транслитерия короткая: слаги нужны человеку для /bind.
    table = {
        "а": "a",
        "б": "b",
        "в": "v",
        "г": "g",
        "д": "d",
        "е": "e",
        "ё": "e",
        "ж": "zh",
        "з": "z",
        "и": "i",
        "й": "y",
        "к": "k",
        "л": "l",
        "м": "m",
        "н": "n",
        "о": "o",
        "п": "p",
        "р": "r",
        "с": "s",
        "т": "t",
        "у": "u",
        "ф": "f",
        "х": "h",
        "ц": "ts",
        "ч": "ch",
        "ш": "sh",
        "щ": "sch",
        "ъ": "",
        "ы": "y",
        "ь": "",
        "э": "e",
        "ю": "yu",
        "я": "ya",
    }
    out = []
    for ch in name.lower():
        if ch in table:
            out.append(table[ch])
        elif re.match(r"[a-z0-9]", ch):
            out.append(ch)
        elif ch in " -_":
            out.append("-")
    slug = re.sub(r"-+", "-", "".join(out)).strip("-")
    return slug or "oblast"


def create_area(
    conn: sqlite3.Connection, name: str, owner_id: int, description: str | None = None
) -> dict[str, Any]:
    base = slugify(name)
    slug, i = base, 2
    while conn.execute("SELECT 1 FROM areas WHERE slug = ?", (slug,)).fetchone():
        slug = f"{base}-{i}"
        i += 1
    cur = conn.execute(
        "INSERT INTO areas (slug, name, description, owner_id, created_at) VALUES (?, ?, ?, ?, ?)",
        (slug, name.strip(), description, owner_id, now()),
    )
    conn.execute(
        "INSERT INTO area_members (area_id, user_id, role, joined_at) VALUES (?, ?, 'owner', ?)",
        (_last_id(cur), owner_id, now()),
    )
    return area(conn, _last_id(cur))


def area(conn: sqlite3.Connection, area_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM areas WHERE id = ?", (area_id,)).fetchone()
    if row is None:
        raise NotFound("область не найдена")
    return dict(row)


def area_for_board(conn: sqlite3.Connection, board_id: int) -> int:
    row = conn.execute("SELECT area_id FROM boards WHERE id = ?", (board_id,)).fetchone()
    if row is None:
        raise NotFound("борд не найден")
    return int(row["area_id"])


def list_areas(
    conn: sqlite3.Connection, user_id: int | None = None, *, include_archived: bool = False
) -> list[dict[str, Any]]:
    """Области человека; в архиве их не видно, пока не спросили явно."""
    hidden = "" if include_archived else "archived = 0"
    if user_id is not None:
        clauses = [] if include_archived else ["a.archived = 0"]
        clauses.append(
            "((am.user_id IS NOT NULL AND am.left_at IS NULL) "
            "OR (tm.user_id IS NOT NULL AND tm.left_at IS NULL))"
        )
        rows = conn.execute(
            "SELECT DISTINCT a.* FROM areas a "
            "LEFT JOIN area_members am ON am.area_id = a.id AND am.user_id = ? "
            "LEFT JOIN teams t ON t.area_id = a.id "
            "LEFT JOIN team_members tm ON tm.team_id = t.id AND tm.user_id = ? "
            f"WHERE {' AND '.join(clauses)} ORDER BY a.id",
            (user_id, user_id),
        ).fetchall()
    else:
        where = f"WHERE {hidden} " if hidden else ""
        rows = conn.execute(f"SELECT * FROM areas {where}ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def rename_area(conn: sqlite3.Connection, area_id: int, name: str, actor_id: int) -> dict[str, Any]:
    """Имя области меняет админ или владелец; слаг остаётся, по нему идёт /bind."""
    row = area(conn, area_id)
    require(conn, actor_id, int(row["id"]), "area.rename")
    name = (name or "").strip()
    if not name:
        raise BadInput("нужно имя области")
    conn.execute("UPDATE areas SET name = ? WHERE id = ?", (name, int(row["id"])))
    _audit(
        conn,
        int(row["id"]),
        actor_id,
        "rename",
        "area",
        int(row["id"]),
        {"name": row["name"]},
        {"name": name},
    )
    return area(conn, int(row["id"]))


def archive_area(conn: sqlite3.Connection, area_id: int, actor_id: int) -> dict[str, Any]:
    """Архив области: всё читается, ничего не меняется; выход — тем же правом."""
    row = area(conn, area_id)
    require(conn, actor_id, int(row["id"]), "area.archive")
    if int(row["archived"]):
        raise BadInput("область уже в архиве")
    conn.execute("UPDATE areas SET archived = 1 WHERE id = ?", (int(row["id"]),))
    _audit(conn, int(row["id"]), actor_id, "archive", "area", int(row["id"]), None, {"archived": 1})
    return area(conn, int(row["id"]))


def unarchive_area(conn: sqlite3.Connection, area_id: int, actor_id: int) -> dict[str, Any]:
    row = area(conn, area_id)
    require(conn, actor_id, int(row["id"]), "area.unarchive")
    if not int(row["archived"]):
        raise BadInput("область не в архиве")
    conn.execute("UPDATE areas SET archived = 0 WHERE id = ?", (int(row["id"]),))
    _audit(conn, int(row["id"]), actor_id, "unarchive", "area", int(row["id"]), {"archived": 1}, None)
    return area(conn, int(row["id"]))


def area_counts(conn: sqlite3.Connection, area_id: int) -> dict[str, int]:
    """Сколько в области записей по каждому объекту — для подтверждения удаления."""
    counts = {
        name: int(conn.execute(f"SELECT COUNT(*) FROM {name} WHERE area_id = ?", (area_id,)).fetchone()[0])
        for name in ("boards", "teams", "themes", "labels")
    }
    counts["tasks"] = int(
        conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE board_id IN (SELECT id FROM boards WHERE area_id = ?)",
            (area_id,),
        ).fetchone()[0]
    )
    return counts


def delete_area(conn: sqlite3.Connection, area_id: int, actor_id: int) -> dict[str, Any]:
    """Смерть области: hard-удаление всего, что в ней. Подтверждение и копия — в слое чата."""
    row = area(conn, area_id)
    require(conn, actor_id, int(row["id"]), "area.delete")
    counts = area_counts(conn, int(row["id"]))
    _audit(conn, int(row["id"]), actor_id, "delete", "area", int(row["id"]), {"name": row["name"]}, None)
    conn.execute("DELETE FROM areas WHERE id = ?", (int(row["id"]),))
    return {"name": str(row["name"]), "counts": counts}


def create_team(conn: sqlite3.Connection, area_id: int, name: str, actor_id: int) -> dict[str, Any]:
    require(conn, actor_id, area_id, "team.manage")
    cur = conn.execute(
        "INSERT INTO teams (area_id, slug, name, visibility, created_by, created_at) "
        "VALUES (?, ?, ?, 'area', ?, ?)",
        (area_id, slugify(name), name.strip(), actor_id, now()),
    )
    return dict(conn.execute("SELECT * FROM teams WHERE id = ?", (_last_id(cur),)).fetchone())


def list_teams(conn: sqlite3.Connection, area_id: int) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM teams WHERE area_id = ? ORDER BY id", (area_id,)).fetchall()
    out = []
    for t in rows:
        d = dict(t)
        d["members"] = [
            dict(r)
            for r in conn.execute(
                "SELECT tm.user_id, tm.role, u.username, u.full_name FROM team_members tm "
                "JOIN users u ON u.tg_user_id = tm.user_id WHERE tm.team_id = ? ORDER BY tm.user_id",
                (t["id"],),
            )
        ]
        out.append(d)
    return out


def add_all_members(conn: sqlite3.Connection, team_id: int, area_id: int) -> int:
    """Поставить в команду всех участников области; вернуть число добавленных.

    В команде роль владельца не нужна (CHECK в team_members): владелец
    области входит в команду с ролью администратора.
    """
    rows = conn.execute("SELECT user_id, role FROM area_members WHERE area_id = ?", (area_id,)).fetchall()
    for r in rows:
        role = "admin" if r["role"] == "owner" else str(r["role"])
        conn.execute(
            "INSERT OR REPLACE INTO team_members (team_id, user_id, role, joined_at) VALUES (?, ?, ?, ?)",
            (team_id, int(r["user_id"]), role, now()),
        )
    return len(rows)


# Командные роли — часть той же лестницы, но без владельца.
TEAM_ROLES = ("viewer", "member", "manager", "admin")


def team(conn: sqlite3.Connection, team_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    if row is None:
        raise NotFound("команда не найдена")
    return dict(row)


def team_role(conn: sqlite3.Connection, team_id: int, user_id: int) -> str | None:
    """Роль человека в команде; вышедший из команды не считается."""
    row = conn.execute(
        "SELECT role FROM team_members WHERE team_id = ? AND user_id = ? AND left_at IS NULL",
        (team_id, user_id),
    ).fetchone()
    return str(row["role"]) if row else None


def join_team(
    conn: sqlite3.Connection, team_id: int, actor_id: int, user_id: int, role: str | None = None
) -> str:
    """Вход в команду: сам участник или тот, кто ведает составом.

    Командная роль не может быть выше роли человека в области, и владельца
    области в команде нет — он входит администратором.
    """
    t = team(conn, team_id)
    area_id = int(t["area_id"])
    if t["archived_at"] is not None:
        raise Archived("команда в архиве: состав не меняется")
    target_role = role_of(conn, user_id, area_id)
    if actor_id != user_id:
        require(conn, actor_id, area_id, "member.manage")
    elif target_role is None:
        raise Forbidden("в команду входит тот, кто уже участвует в области")
    if target_role == "owner":
        target_role = "admin"
    wanted = role or target_role or "member"
    if wanted not in TEAM_ROLES:
        raise BadInput("роль в команде: наблюдатель, участник, руководитель, администратор")
    if target_role is not None and ROLE_RANK[wanted] > ROLE_RANK[target_role]:
        raise Forbidden("роль в команде не может быть выше роли в области")
    conn.execute(
        "INSERT OR REPLACE INTO team_members (team_id, user_id, role, joined_at) VALUES (?, ?, ?, ?)",
        (team_id, int(user_id), wanted, now()),
    )
    _audit(conn, area_id, actor_id, "join", "team", int(team_id), None, {"role": wanted})
    return wanted


def leave_team(conn: sqlite3.Connection, team_id: int, actor_id: int, user_id: int) -> None:
    """Выход из команды: роль в области остаётся, строка состава закрывается."""
    t = team(conn, team_id)
    area_id = int(t["area_id"])
    if actor_id != user_id:
        require(conn, actor_id, area_id, "member.manage")
    cur = conn.execute(
        "UPDATE team_members SET left_at = ? WHERE team_id = ? AND user_id = ? AND left_at IS NULL",
        (now(), team_id, int(user_id)),
    )
    if cur.rowcount == 0:
        raise NotFound("человек не в этой команде")
    _audit(conn, area_id, actor_id, "leave", "team", int(team_id), None, None)


def rename_team(conn: sqlite3.Connection, team_id: int, name: str, actor_id: int) -> dict[str, Any]:
    """Команду переименовывает тот, кто ведает составом; slug остаётся."""
    t = team(conn, team_id)
    require(conn, actor_id, int(t["area_id"]), "team.manage")
    name = (name or "").strip()
    if not name:
        raise BadInput("нужно название команды")
    conn.execute("UPDATE teams SET name = ? WHERE id = ?", (name, team_id))
    _audit(conn, int(t["area_id"]), actor_id, "rename", "team", int(team_id), t["name"], name)
    return team(conn, team_id)


def delete_team(conn: sqlite3.Connection, team_id: int, actor_id: int) -> str:
    """Удаление команды: состав каскадом, приглашения остаются без команды."""
    t = team(conn, team_id)
    require(conn, actor_id, int(t["area_id"]), "team.manage")
    conn.execute("DELETE FROM teams WHERE id = ?", (team_id,))
    _audit(conn, int(t["area_id"]), actor_id, "delete", "team", int(team_id), t["name"], None)
    return str(t["name"])


def role_of(conn: sqlite3.Connection, user_id: int, area_id: int) -> str | None:
    """Лучшая роль человека в области: личная роль или роль в её команде.

    Вышедший из области или из команды роли не даёт: строка остаётся как
    история, но перестает учитываться.
    """
    roles = [
        r["role"]
        for r in conn.execute(
            "SELECT role FROM area_members WHERE area_id = ? AND user_id = ? AND left_at IS NULL",
            (area_id, user_id),
        )
    ]
    roles += [
        r["role"]
        for r in conn.execute(
            "SELECT tm.role FROM team_members tm JOIN teams t ON t.id = tm.team_id "
            "WHERE t.area_id = ? AND tm.user_id = ? AND tm.left_at IS NULL",
            (area_id, user_id),
        )
    ]
    if not roles:
        return None
    return max(roles, key=lambda r: ROLE_RANK[r])


def require(conn: sqlite3.Connection, user_id: int, area_id: int, action: str) -> str:
    role = role_of(conn, user_id, area_id)
    if not allowed(role, action):
        have = ROLE_LABEL.get(role or "guest", ROLE_LABEL["guest"])
        raise Forbidden(f"роль «{have}» не позволяет это делать")
    # Область в архиве читается вся; меняется только сам архив и передача владения.
    archived_actions = {"area.archive", "area.unarchive", "role.transfer", "role.owner", "board.read"}
    if action not in archived_actions and area(conn, area_id)["archived"]:
        raise Archived("область в архиве: только чтение")
    return role or "guest"


def invite(
    conn: sqlite3.Connection,
    area_id: int,
    invitee_id: int | None,
    role: str,
    inviter_id: int,
    team_id: int | None = None,
    username: str | None = None,
) -> dict[str, Any]:
    """Звать можно и того, кто ещё не писал боту: тогда держим @username."""
    require(conn, inviter_id, area_id, "member.manage")
    if role not in ROLE_RANK or role == "owner":
        raise BadInput("роли: наблюдатель, проситель, участник, руководитель, админ")
    handle = (username or "").lstrip("@").strip().lower() or None
    if invitee_id is not None:
        known = conn.execute("SELECT username FROM users WHERE tg_user_id = ?", (invitee_id,)).fetchone()
        if known is not None and not handle:
            handle = str(known["username"] or "").lower() or None
    if invitee_id is None and not handle:
        raise BadInput("нужен @username: /invite @anna участник")
    if handle is not None:
        found = user_by_username(conn, handle)
        if found is not None:
            invitee_id = int(found["tg_user_id"])
    if invitee_id is not None and role_of(conn, invitee_id, area_id):
        raise BadInput("человек уже в области; поменяй роль через /role")
    if team_id is not None and invitee_id is not None:
        conn.execute(
            "INSERT OR REPLACE INTO team_members (team_id, user_id, role, joined_at) VALUES (?, ?, ?, ?)",
            (team_id, invitee_id, role, now()),
        )
    conn.execute(
        "INSERT OR REPLACE INTO invites\n"
        "    (area_id, team_id, role, inviter_id, invitee_id, invitee_username, status, created_at)\n"
        "    VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
        (area_id, team_id, role, inviter_id, invitee_id, handle, now()),
    )
    if invitee_id is not None:
        row = conn.execute(
            "SELECT * FROM invites WHERE area_id = ? AND invitee_id = ? AND status = 'pending'",
            (area_id, invitee_id),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM invites WHERE area_id = ? AND invitee_username = ? AND status = 'pending'",
            (area_id, handle),
        ).fetchone()
    return dict(row)


def _invite_is_for(conn: sqlite3.Connection, row: sqlite3.Row, user_id: int) -> bool:
    if row["invitee_id"] is not None:
        return int(row["invitee_id"]) == user_id
    mine = conn.execute("SELECT username FROM users WHERE tg_user_id = ?", (user_id,)).fetchone()
    handle = str(mine["username"] or "").lower() if mine else ""
    wanted = str(row["invitee_username"] or "").lower().lstrip("@")
    return bool(handle) and bool(wanted) and handle == wanted


def accept_invite(conn: sqlite3.Connection, invite_id: int, user_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM invites WHERE id = ?", (invite_id,)).fetchone()
    if row is None:
        raise NotFound("приглашение не найдено")
    if not _invite_is_for(conn, row, user_id):
        raise Forbidden("это приглашение другого человека")
    if row["status"] != "pending":
        raise BadInput("приглашение уже обработано")
    conn.execute(
        "INSERT OR REPLACE INTO area_members (area_id, user_id, role, joined_at) VALUES (?, ?, ?, ?)",
        (row["area_id"], user_id, row["role"], now()),
    )
    if row["team_id"] is not None:
        conn.execute(
            "INSERT OR REPLACE INTO team_members (team_id, user_id, role, joined_at) VALUES (?, ?, ?, ?)",
            (row["team_id"], user_id, row["role"], now()),
        )
    conn.execute(
        "UPDATE invites SET invitee_id = ?, status = 'accepted', answered_at = ? WHERE id = ?",
        (user_id, now(), invite_id),
    )
    return dict(row)


def decline_invite(conn: sqlite3.Connection, invite_id: int, user_id: int) -> None:
    row = conn.execute("SELECT * FROM invites WHERE id = ?", (invite_id,)).fetchone()
    if row is None:
        raise NotFound("приглашение не найдено")
    if not _invite_is_for(conn, row, user_id):
        raise Forbidden("это приглашение другого человека")
    conn.execute("UPDATE invites SET status = 'declined', answered_at = ? WHERE id = ?", (now(), invite_id))


def set_role(conn: sqlite3.Connection, area_id: int, target_id: int, role: str, actor_id: int) -> str:
    if role not in ROLE_RANK or role == "owner":
        raise BadInput("роли: наблюдатель, проситель, участник, руководитель, админ")
    mine = require(conn, actor_id, area_id, "role.assign")
    current = role_of(conn, target_id, area_id)
    if current == "owner":
        raise Forbidden("роль владельца меняется только вместе с самой областью")
    if current is not None and ROLE_RANK[current] >= ROLE_RANK[mine] and mine != "owner":
        raise Forbidden("нельзя менять роль человеку не ниже себя")
    # Живую запись составля обновляем, а не добавляем новую: без уникального ключа
    # вставка оставила бы прежнюю строку, и понижение роли не применилось бы.
    cur = conn.execute(
        "UPDATE area_members SET role = ? WHERE area_id = ? AND user_id = ? AND left_at IS NULL",
        (role, int(area_id), int(target_id)),
    )
    if cur.rowcount == 0:
        conn.execute(
            "INSERT INTO area_members (area_id, user_id, role, joined_at) VALUES (?, ?, ?, ?)",
            (int(area_id), int(target_id), role, now()),
        )
    _audit(conn, area_id, actor_id, "role", "member", int(target_id), current, role)
    return role


def _close_membership(conn: sqlite3.Connection, area_id: int, user_id: int) -> None:
    """Закрывает состав области и, следом, команды этой области для человека."""
    cur = conn.execute(
        "UPDATE area_members SET left_at = ? WHERE area_id = ? AND user_id = ? AND left_at IS NULL",
        (now(), int(area_id), int(user_id)),
    )
    if cur.rowcount == 0:
        raise NotFound("человек не в составе области")
    conn.execute(
        "UPDATE team_members SET left_at = ? WHERE user_id = ? AND left_at IS NULL "
        "AND team_id IN (SELECT id FROM teams WHERE area_id = ?)",
        (now(), int(user_id), int(area_id)),
    )


def add_area_member(
    conn: sqlite3.Connection, area_id: int, user_id: int, role: str, actor_id: int
) -> str:
    """Возвращает человека в состав: строка, закрытая выходом, открывается снова."""
    require(conn, actor_id, int(area_id), "member.manage")
    if role not in ROLE_RANK or role == "owner":
        raise BadInput("роли: наблюдатель, проситель, участник, руководитель, админ")
    row = conn.execute(
        "SELECT role, left_at FROM area_members WHERE area_id = ? AND user_id = ?", (area_id, int(user_id))
    ).fetchone()
    if row is not None and row["left_at"] is None:
        raise BadInput("человек уже в составе области — измени роль через /role")
    if row is None:
        conn.execute(
            "INSERT INTO area_members (area_id, user_id, role, joined_at) VALUES (?, ?, ?, ?)",
            (int(area_id), int(user_id), role, now()),
        )
    else:
        conn.execute(
            "UPDATE area_members SET role = ?, left_at = NULL WHERE area_id = ? AND user_id = ?",
            (role, int(area_id), int(user_id)),
        )
    _audit(conn, int(area_id), actor_id, "join", "member", int(user_id), None, role)
    return role


def leave_area(conn: sqlite3.Connection, area_id: int, actor_id: int, user_id: int) -> None:
    """Свой выход: любой участник области. Человек остаётся в реестре users."""
    if int(actor_id) != int(user_id):
        raise BadInput("из области выходит сам человек; других выселяет /people remove")
    require(conn, actor_id, int(area_id), "task.create")
    before = role_of(conn, int(user_id), int(area_id))
    _close_membership(conn, int(area_id), int(user_id))
    _audit(conn, int(area_id), actor_id, "leave", "member", int(user_id), before, None)


def kick(conn: sqlite3.Connection, area_id: int, actor_id: int, user_id: int) -> str:
    """Выселение: руководитель и выше, и только того, кто ниже самого себя."""
    mine = require(conn, actor_id, int(area_id), "member.manage")
    if int(actor_id) == int(user_id):
        raise BadInput("себя выселить нельзя — выйди сам")
    current = role_of(conn, int(user_id), int(area_id))
    if current is None:
        raise NotFound("человек не в составе области")
    if current == "owner":
        raise Forbidden("владельца нельзя выселить: передай область через /area transfer")
    if ROLE_RANK[current] >= ROLE_RANK[mine]:
        raise Forbidden("нельзя выселять того, кто не ниже себя")
    _close_membership(conn, int(area_id), int(user_id))
    _audit(conn, int(area_id), actor_id, "remove", "member", int(user_id), current, None)
    return str(current)


def transfer_owner(conn: sqlite3.Connection, area_id: int, new_owner_id: int, actor_id: int) -> int:
    """Область передаёт только её владелец; уходящий становится админом."""
    mine = require(conn, actor_id, int(area_id), "role.transfer")
    if mine != "owner":
        raise Forbidden("область передаёт только её владелец")
    current = conn.execute(
        "SELECT user_id FROM area_members WHERE area_id = ? AND role = 'owner' AND left_at IS NULL",
        (int(area_id),),
    ).fetchone()
    if current is None:
        raise NotFound("у области нет владельца")
    if int(new_owner_id) == int(current["user_id"]):
        raise BadInput("область уже принадлежит этому человеку")
    if role_of(conn, int(new_owner_id), int(area_id)) is None:
        raise BadInput("нужен участник области: сначала /invite")
    _audit(
        conn,
        int(area_id),
        actor_id,
        "transfer",
        "area",
        int(area_id),
        {"owner": int(current["user_id"])},
        {"owner": int(new_owner_id)},
    )
    conn.execute(
        "UPDATE area_members SET role = 'admin' WHERE area_id = ? AND user_id = ?",
        (int(area_id), int(current["user_id"])),
    )
    conn.execute(
        "UPDATE area_members SET role = 'owner' WHERE area_id = ? AND user_id = ?",
        (int(area_id), int(new_owner_id)),
    )
    conn.execute("UPDATE areas SET owner_id = ? WHERE id = ?", (int(new_owner_id), int(area_id)))
    return int(new_owner_id)


def members(conn: sqlite3.Connection, area_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT am.user_id, am.role, am.joined_at, am.left_at, u.username, u.full_name FROM area_members am "
        "JOIN users u ON u.tg_user_id = am.user_id "
        "WHERE am.area_id = ? AND am.left_at IS NULL ORDER BY am.role DESC, u.username",
        (area_id,),
    ).fetchall()
    teams = {
        t["id"]: t["name"] for t in conn.execute("SELECT id, name FROM teams WHERE area_id = ?", (area_id,))
    }
    by_user: dict[int, list[str]] = {}
    for row in conn.execute(
        "SELECT tm.user_id, tm.team_id, tm.role FROM team_members tm "
        "WHERE tm.team_id IN (SELECT id FROM teams WHERE area_id = ?)",
        (area_id,),
    ):
        by_user.setdefault(int(row["user_id"]), []).append(
            f"{teams[row['team_id']]} ({ROLE_LABEL[row['role']]})"
        )
    out = []
    for m in rows:
        d = dict(m)
        d["teams"] = by_user.get(int(m["user_id"]), [])
        out.append(d)
    return out


def pending_invites(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT i.*, a.name AS area_name, t.name AS team_name FROM invites i "
        "JOIN areas a ON a.id = i.area_id LEFT JOIN teams t ON t.id = i.team_id "
        "WHERE i.status = 'pending' ORDER BY i.created_at"
    ).fetchall()
    return [dict(r) for r in rows]


def invites_for(conn: sqlite3.Connection, user_id: int) -> list[dict[str, Any]]:
    """Приглашения человека: и по id, и по @username, если он объявился только что."""
    rows = conn.execute(
        "SELECT i.*, a.name AS area_name, t.name AS team_name, u.username AS my_username FROM invites i "
        "JOIN areas a ON a.id = i.area_id LEFT JOIN teams t ON t.id = i.team_id "
        "JOIN users u ON u.tg_user_id = ? "
        "WHERE i.status = 'pending' AND (i.invitee_id = ? OR lower(i.invitee_username) = lower(u.username)) "
        "ORDER BY i.created_at",
        (user_id, user_id),
    ).fetchall()
    return [dict(r) for r in rows]


def autojoin(conn: sqlite3.Connection, area_id: int, user_id: int, role: str = "member") -> bool:
    """Кто пишет в чат с доской области — тот участник области (роль поднимут отдельно)."""
    if role_of(conn, user_id, area_id) is not None:
        return False
    conn.execute(
        "INSERT OR IGNORE INTO area_members (area_id, user_id, role, joined_at) VALUES (?, ?, ?, ?)",
        (area_id, user_id, role, now()),
    )
    return True


# --- борд и колонки ---------------------------------------------------

DEFAULT_COLUMNS = (
    ("backlog", "Бэклог", None),
    ("queue", "Очередь", None),
    ("doing", "В работе", 3),
    ("blocked", "Блок", None),
    ("review", "Ревью", 2),
    ("done", "Готово", None),
)


def ensure_board_for_chat(
    conn: sqlite3.Connection, chat_id: int, title: str, actor_id: int
) -> tuple[int, int, bool]:
    """Возвращает (область, борд, создали_ли). Новый чат получает свою область."""
    row = conn.execute("SELECT board_id FROM chat_board WHERE chat_id = ?", (chat_id,)).fetchone()
    if row:
        board_id = int(row["board_id"])
        return area_for_board(conn, board_id), board_id, False
    a = create_area(conn, title or f"чат {chat_id}", actor_id)
    cur = conn.execute("INSERT INTO boards (area_id, name) VALUES (?, 'Основной')", (a["id"],))
    board_id = _last_id(cur)
    add_default_columns(conn, board_id)
    conn.execute("INSERT INTO chat_board (chat_id, board_id) VALUES (?, ?)", (chat_id, board_id))
    return int(a["id"]), board_id, True


def ensure_personal_board(
    conn: sqlite3.Connection, user_id: int, chat_id: int
) -> tuple[int, int, bool]:
    """Личная область и доска «Личная» — априори у каждого, кто пишет боту в личку.

    Идемпотентно: уже созданная личная область не переименовывается и не дублируется.
    """
    row = conn.execute("SELECT board_id FROM chat_board WHERE chat_id = ?", (chat_id,)).fetchone()
    if row:
        board_id = int(row["board_id"])
        return area_for_board(conn, board_id), board_id, False
    a = create_area(conn, "Личная", user_id)
    cur = conn.execute("INSERT INTO boards (area_id, name) VALUES (?, 'Личная')", (int(a["id"]),))
    board_id = _last_id(cur)
    add_default_columns(conn, board_id)
    conn.execute("INSERT INTO chat_board (chat_id, board_id) VALUES (?, ?)", (chat_id, board_id))
    return int(a["id"]), board_id, True


def personal_board_id(conn: sqlite3.Connection, user_id: int) -> int | None:
    """Доска личного чата: в Telegram id приватного чата совпадает с id человека."""
    row = conn.execute("SELECT board_id FROM chat_board WHERE chat_id = ?", (int(user_id),)).fetchone()
    return None if row is None else int(row["board_id"])


def add_default_columns(conn: sqlite3.Connection, board_id: int) -> None:
    for pos, (slug, name, wip) in enumerate(DEFAULT_COLUMNS, start=1):
        conn.execute(
            "INSERT OR IGNORE INTO columns (board_id, slug, name, position, kind, wip_limit, is_done) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (board_id, slug, name, pos, slug, wip, 1 if slug == "done" else 0),
        )


def bind_chat(conn: sqlite3.Connection, chat_id: int, board_id: int, actor_id: int) -> None:
    require(conn, actor_id, area_for_board(conn, board_id), "board.create")
    conn.execute("INSERT OR REPLACE INTO chat_board (chat_id, board_id) VALUES (?, ?)", (chat_id, board_id))


def board_info(conn: sqlite3.Connection, board_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT b.*, a.name AS area_name, a.slug AS area_slug FROM boards b JOIN areas a ON a.id = b.area_id "
        "WHERE b.id = ?",
        (board_id,),
    ).fetchone()
    if row is None:
        raise NotFound("борда не найдено")
    out = dict(row)
    chat = conn.execute("SELECT chat_id FROM chat_board WHERE board_id = ?", (board_id,)).fetchone()
    out["chat_id"] = int(chat["chat_id"]) if chat else None
    out["open_tasks"] = int(
        conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE board_id = ? AND closed_at IS NULL "
            "AND archived_at IS NULL",
            (board_id,),
        ).fetchone()[0]
    )
    return out


def create_board(
    conn: sqlite3.Connection, area_id: int, name: str, actor_id: int, chat_id: int | None = None
) -> dict[str, Any]:
    """Новая доска области: проектная или общая, к чату привязывается сразу."""
    require(conn, actor_id, area_id, "board.create")
    cur = conn.execute("INSERT INTO boards (area_id, name) VALUES (?, ?)", (area_id, name.strip()))
    board_id = _last_id(cur)
    add_default_columns(conn, board_id)
    if chat_id is not None:
        conn.execute(
            "INSERT OR REPLACE INTO chat_board (chat_id, board_id) VALUES (?, ?)", (chat_id, board_id)
        )
    return board_info(conn, board_id)


def list_boards(
    conn: sqlite3.Connection, area_id: int, *, include_archived: bool = False
) -> list[dict[str, Any]]:
    """Доски области; архивные видны только когда их явно спросили."""
    rows = conn.execute(
        "SELECT id FROM boards WHERE area_id = ?"
        f"{'' if include_archived else ' AND archived_at IS NULL'} ORDER BY id",
        (area_id,),
    ).fetchall()
    return [board_info(conn, int(r["id"])) for r in rows]


def pick_board(conn: sqlite3.Connection, area_id: int, ref: str) -> dict[str, Any]:
    needle = ref.strip().lower()
    found = list_boards(conn, area_id, include_archived=True)
    for item in found:
        if needle in (str(item["id"]), str(item["name"]).lower()):
            return item
    for item in found:
        if str(item["name"]).lower().startswith(needle):
            return item
    raise NotFound("нет такой доски; есть: " + ", ".join(str(i["name"]) for i in found))


def _guard_board(conn: sqlite3.Connection, board_id: int) -> dict[str, Any]:
    """Доска в архиве читается вся, но на ней ничего не меняется."""
    info = board_info(conn, board_id)
    if info.get("archived_at") is not None:
        raise Archived(f"доска «{info['name']}» в архиве: только чтение")
    return info


def rename_board(conn: sqlite3.Connection, board_id: int, name: str, actor_id: int) -> dict[str, Any]:
    """Название доски меняет админ области; привязка чата при этом не трогается."""
    info = board_info(conn, board_id)
    require(conn, actor_id, int(info["area_id"]), "board.rename")
    name = (name or "").strip()
    if not name:
        raise BadInput("нужно название доски")
    try:
        conn.execute("UPDATE boards SET name = ? WHERE id = ?", (name, int(info["id"])))
    except sqlite3.IntegrityError as exc:
        raise BadInput(f"доска «{name}» уже есть") from exc
    _audit(
        conn,
        int(info["area_id"]),
        actor_id,
        "rename",
        "board",
        int(info["id"]),
        {"name": info["name"]},
        {"name": name},
    )
    return board_info(conn, int(info["id"]))


def archive_board(conn: sqlite3.Connection, board_id: int, actor_id: int) -> dict[str, Any]:
    """Архив доски: задачи и лента остаются, но на доске ничего не меняется."""
    info = board_info(conn, board_id)
    require(conn, actor_id, int(info["area_id"]), "board.manage")
    if info.get("archived_at") is not None:
        raise BadInput("доска уже в архиве")
    conn.execute("UPDATE boards SET archived_at = ? WHERE id = ?", (now(), int(info["id"])))
    _audit(conn, int(info["area_id"]), actor_id, "archive", "board", int(info["id"]), None, {"archived": 1})
    return board_info(conn, int(info["id"]))


def unarchive_board(conn: sqlite3.Connection, board_id: int, actor_id: int) -> dict[str, Any]:
    info = board_info(conn, board_id)
    require(conn, actor_id, int(info["area_id"]), "board.manage")
    if info.get("archived_at") is None:
        raise BadInput("доска не в архиве")
    conn.execute("UPDATE boards SET archived_at = NULL WHERE id = ?", (int(info["id"]),))
    _audit(conn, int(info["area_id"]), actor_id, "unarchive", "board", int(info["id"]), {"archived": 1}, None)
    return board_info(conn, int(info["id"]))


def board_counts(conn: sqlite3.Connection, board_id: int) -> dict[str, int]:
    """Сколько на доске записей — для подтверждения удаления."""
    counts = {
        name: int(conn.execute(f"SELECT COUNT(*) FROM {name} WHERE board_id = ?", (board_id,)).fetchone()[0])
        for name in ("columns", "tasks", "feeds")
    }
    return counts


def delete_board(conn: sqlite3.Connection, board_id: int, actor_id: int) -> dict[str, Any]:
    """Смерть доски: hard-удаление колонок, задач и лент. Копию делает слой чата."""
    info = board_info(conn, board_id)
    require(conn, actor_id, int(info["area_id"]), "board.manage")
    if info.get("chat_id") is not None:
        raise BadInput("доска привязана к чату: сначала привяжи чат к другой доске")
    counts = board_counts(conn, int(info["id"]))
    _audit(
        conn,
        int(info["area_id"]),
        actor_id,
        "delete",
        "board",
        int(info["id"]),
        {"name": info["name"]},
        None,
    )
    conn.execute("DELETE FROM boards WHERE id = ?", (int(info["id"]),))
    return {"name": str(info["name"]), "counts": counts}


def rebind_chat(conn: sqlite3.Connection, chat_id: int, board_id: int, actor_id: int) -> dict[str, Any]:
    """Чат начинает жить другой доской; старые закреплённые ленты снимаем."""
    require(conn, actor_id, area_for_board(conn, board_id), "board.create")
    conn.execute("DELETE FROM chat_board WHERE chat_id = ?", (chat_id,))
    conn.execute("INSERT INTO chat_board (chat_id, board_id) VALUES (?, ?)", (chat_id, board_id))
    conn.execute("DELETE FROM feeds WHERE chat_id = ?", (chat_id,))
    return board_info(conn, board_id)


def board_for_chat(conn: sqlite3.Connection, chat_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT b.*, a.slug AS area_slug, a.name AS area_name FROM boards b "
        "JOIN chat_board cb ON cb.board_id = b.id JOIN areas a ON a.id = b.area_id WHERE cb.chat_id = ?",
        (chat_id,),
    ).fetchone()
    return dict(row) if row else None


def columns_of(conn: sqlite3.Connection, board_id: int) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM columns WHERE board_id = ? ORDER BY position", (board_id,)).fetchall()
    return [dict(r) for r in rows]


def column(conn: sqlite3.Connection, column_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM columns WHERE id = ?", (column_id,)).fetchone()
    if row is None:
        raise NotFound("колонка не найдена")
    return dict(row)


def pick_column(conn: sqlite3.Connection, board_id: int, ref: str) -> dict[str, Any]:
    needle = ref.strip().lower().rstrip(".")
    for c in columns_of(conn, board_id):
        if needle == c["slug"] or needle == c["name"].lower():
            return c
    for c in columns_of(conn, board_id):
        if c["name"].lower().startswith(needle) or c["slug"].startswith(needle):
            return c
    raise NotFound(f"нет колонки «{ref}»; есть: " + ", ".join(c["name"] for c in columns_of(conn, board_id)))


def shift_column(conn: sqlite3.Connection, current: dict[str, Any], step: int) -> dict[str, Any]:
    cols = columns_of(conn, int(current["board_id"]))
    idx = next(i for i, c in enumerate(cols) if c["id"] == current["id"])
    target = idx + step
    if target < 0 or target >= len(cols):
        raise BadMove("дальше некуда")
    return cols[target]


def set_wip(
    conn: sqlite3.Connection, board_id: int, ref: str, limit: int | None, actor_id: int
) -> dict[str, Any]:
    c = pick_column(conn, board_id, ref)
    require(conn, actor_id, area_for_board(conn, board_id), "wip.set")
    conn.execute("UPDATE columns SET wip_limit = ? WHERE id = ?", (limit, c["id"]))
    return column(conn, int(c["id"]))


def active_count(conn: sqlite3.Connection, column_id: int) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE column_id = ? AND closed_at IS NULL "
            "AND archived_at IS NULL AND parent_id IS NULL",
            (column_id,),
        ).fetchone()[0]
    )


# --- задачи -----------------------------------------------------------


def get_task(conn: sqlite3.Connection, task_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise NotFound(f"задачи {task_id} нет")
    return dict(row)


def _event(
    conn: sqlite3.Connection, task_id: int, actor_id: int, action: str, detail: str | None = None
) -> None:
    conn.execute(
        "INSERT INTO events (task_id, actor_id, action, detail, created_at) VALUES (?, ?, ?, ?, ?)",
        (task_id, actor_id, action, detail, now()),
    )
    if EVENT_HOOK is not None and task_id is not None:
        EVENT_HOOK(conn, int(task_id), action)


# Слой мессенджера может поставить сюда callback: (conn, task_id, kind).
# Так доменное событие попадает в очередь исходящих вебхуков без цикла импортов.
EVENT_HOOK: Callable | None = None


# Поля задачи, которые снимок хранит; спутники хранятся отдельно, целиком.
_SNAPSHOT_FIELDS = (
    "column_id",
    "position",
    "priority",
    "assignee_id",
    "due_at",
    "blocked_reason",
    "closed_at",
    "title",
    "notes",
    "description",
    "theme_id",
    "type_id",
    "archived_at",
    "recurrence",
    "recurrence_next",
    "planned_min",
    "spent_min",
    "accept_by_id",
)

# Спутники в children: имя таблицы и как её читать.
_SNAPSHOT_CHILDREN = (
    ("labels", "SELECT l.id, l.name, l.color, l.explicit FROM labels l "
               "JOIN task_labels tl ON tl.label_id = l.id WHERE tl.task_id = ? ORDER BY l.id"),
    ("notes", "SELECT id, author_id, body, created_at FROM comments WHERE task_id = ? ORDER BY id"),
    ("checks", "SELECT id, text, done FROM checks WHERE task_id = ? ORDER BY id"),
    ("links", "SELECT task_id, depends_on FROM links WHERE task_id = ? OR depends_on = ? "
              "ORDER BY task_id, depends_on"),
    ("participants", "SELECT user_id, role FROM task_participants WHERE task_id = ? ORDER BY user_id"),
)


def _snapshot(conn: sqlite3.Connection, t: dict[str, Any]) -> str:
    """Снимок задачи целиком: поля и все спутники, чтобы отмена восстанавливала всё."""
    task_id = int(t["id"])
    children: dict[str, Any] = {}
    for name, sql in _SNAPSHOT_CHILDREN:
        params = (task_id,) if sql.count("?") == 1 else (task_id, task_id)
        children[name] = [dict(r) for r in conn.execute(sql, params)]
    return json.dumps(
        {"task": {k: t.get(k) for k in _SNAPSHOT_FIELDS}, "children": children},
        ensure_ascii=False,
    )


def _read_snapshot(raw: str | None) -> dict[str, Any]:
    """Снимок как словарь: старые строки были плоскими, новые — task с children."""
    try:
        parsed = json.loads(raw or "{}")
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    task = parsed.get("task", parsed)
    children = parsed.get("children", {})
    return {
        "task": task if isinstance(task, dict) else {},
        "children": children if isinstance(children, dict) else {},
    }


def _restore_children(conn: sqlite3.Connection, task_id: int, children: dict[str, Any]) -> None:
    """Возвращает спутники снимка; идентификаторы не сохраняются, порядок — по снимку."""
    area_id = area_for_board(conn, get_task(conn, task_id)["board_id"])
    for row in children.get("labels", []):
        label_id = conn.execute(
            "SELECT id FROM labels WHERE area_id = ? AND name = ?", (area_id, row["name"])
        ).fetchone()
        if label_id is None:
            cur = conn.execute(
                "INSERT INTO labels (area_id, name, color, explicit) VALUES (?, ?, ?, ?)",
                (area_id, row["name"], row["color"], int(row["explicit"] or 0)),
            )
            label_id = {"id": _last_id(cur)}
        conn.execute(
            "INSERT OR IGNORE INTO task_labels (task_id, label_id) VALUES (?, ?)",
            (task_id, int(label_id["id"])),
        )
    for row in children.get("notes", []):
        conn.execute(
            "INSERT INTO comments (task_id, author_id, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id, row["author_id"], row["body"], row["created_at"]),
        )
    for row in children.get("checks", []):
        conn.execute(
            "INSERT INTO checks (task_id, text, done, position, created_by) VALUES (?, ?, ?, ?, ?)",
            (task_id, row["text"], int(row["done"]), row.get("position", 0), row.get("created_by")),
        )
    for row in children.get("links", []):
        conn.execute(
            "INSERT OR IGNORE INTO links (task_id, depends_on) VALUES (?, ?)",
            (int(row["task_id"]), int(row["depends_on"])),
        )
    for row in children.get("participants", []):
        conn.execute(
            "INSERT OR IGNORE INTO task_participants (task_id, user_id, role, added_at) "
            "VALUES (?, ?, ?, ?)",
            (task_id, int(row["user_id"]), str(row["role"]), now()),
        )


def _undo(conn: sqlite3.Connection, user_id: int, t: dict[str, Any], kind: str) -> None:
    conn.execute(
        "INSERT INTO undo (user_id, task_id, kind, before, created_at) VALUES (?, ?, ?, ?, ?)",
        (user_id, t["id"], kind, _snapshot(conn, t), now()),
    )


def _touch(conn: sqlite3.Connection, task_id: int) -> None:
    conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now(), task_id))


def _insert_position(conn: sqlite3.Connection, column_id: int, priority: int) -> float:
    """Новая задача встаёт выше тех, у кого приоритет ниже её."""
    rows = conn.execute(
        "SELECT position, priority FROM tasks WHERE column_id = ? ORDER BY position", (column_id,)
    ).fetchall()
    for i, r in enumerate(rows):
        if int(r["priority"]) < priority:
            hi = float(r["position"])
            lo = float(rows[i - 1]["position"]) if i else hi - 2.0
            return (lo + hi) / 2.0
    return (float(rows[-1]["position"]) + 1.0) if rows else 1.0


def create_task(
    conn: sqlite3.Connection,
    *,
    board_id: int,
    actor_id: int,
    title: str,
    notes: str | None = None,
    priority: int = 1,
    assignee_id: int | None = None,
    due_at: int | None = None,
    labels: tuple[str, ...] = (),
    column_ref: str | None = None,
    column_id: int | None = None,
    parent_id: int | None = None,
) -> dict[str, Any]:
    area_id = area_for_board(conn, board_id)
    require(conn, actor_id, area_id, "task.create")
    _guard_board(conn, board_id)
    title = (title or "").strip()
    if not title:
        raise BadInput("нужен текст задачи")
    if parent_id is not None:
        parent = get_task(conn, parent_id)
        if int(parent["board_id"]) != int(board_id):
            raise BadInput("подзадача живёт на той же доске, что и родитель")
        if parent["parent_id"] is not None:
            raise BadInput("подзадача уже сама чья-то: вложенность только в один уровень")
    if column_id is not None:
        target = column(conn, int(column_id))
        if int(target["board_id"]) != int(board_id):
            raise BadInput("колонка с другой доски")
    else:
        ref = column_ref or "queue"
        target = pick_column(conn, board_id, ref)
    # Лимит колонки проверяется при создании, а не только при переносе: иначе
    # «В работе» заполняется задачами без исполнителя, которых никто не считает.
    # Подзадачи в лимит не входят — они свёрнуты в родителя.
    _check_wip(conn, target, incoming=0 if parent_id is not None else 1)
    cur = conn.execute(
        "INSERT INTO tasks (board_id, column_id, title, notes, priority, assignee_id, created_by, due_at, "
        "position, created_at, updated_at, parent_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            board_id,
            target["id"],
            title,
            notes,
            priority,
            assignee_id,
            actor_id,
            due_at,
            _insert_position(conn, int(target["id"]), priority),
            now(),
            now(),
            parent_id,
        ),
    )
    task_id = _last_id(cur)
    conn.execute(
        "INSERT OR IGNORE INTO watchers (task_id, user_id, added_at) VALUES (?, ?, ?)",
        (task_id, actor_id, now()),
    )
    for name in labels:
        add_label(conn, task_id, name, actor_id)
    conn.execute(
        "INSERT INTO undo (user_id, task_id, kind, before, created_at) VALUES (?, ?, 'create', ?, ?)",
        (actor_id, task_id, _snapshot(conn, get_task(conn, task_id)), now()),
    )
    _event(conn, task_id, actor_id, "create", title)
    return get_task(conn, task_id)


def _check_wip(conn: sqlite3.Connection, target: dict[str, Any], incoming: int = 1) -> None:
    if target["wip_limit"] is None or target["kind"] in ("done", "blocked"):
        return
    if active_count(conn, int(target["id"])) + incoming > int(target["wip_limit"]):
        raise WipLimit(
            f"в колонке «{target['name']}» лимит {target['wip_limit']}: "
            f"уже {active_count(conn, int(target['id']))}. "
            f"Освободи место или подними лимит: /limit {target['slug']} N"
        )


def move_task(
    conn: sqlite3.Connection,
    task_id: int,
    actor_id: int,
    *,
    to: str | None = None,
    step: int | None = None,
    reason: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    t = get_task(conn, task_id)
    board_id = int(t["board_id"])
    _guard_board(conn, board_id)
    current = column(conn, int(t["column_id"]))
    target = pick_column(conn, board_id, to) if to else shift_column(conn, current, int(step or 0))
    if target["id"] == current["id"]:
        raise BadMove(f"задача и так в «{current['name']}»")
    if target["is_done"] and t["accept_by_id"] is not None:
        _check_acceptance(conn, t, actor_id)
    if t["assignee_id"] == actor_id:
        action = "task.update.self"
    elif t["assignee_id"] is None:
        action = "task.update.free"
    else:
        action = "task.update.any"
    require(conn, actor_id, area_for_board(conn, board_id), action)
    if reason:
        conn.execute("UPDATE tasks SET blocked_reason = ? WHERE id = ?", (reason.strip(), task_id))
        t = get_task(conn, task_id)
    if target["kind"] == "blocked" and not t["blocked_reason"]:
        raise BadInput("в колонке «Блок» нужна причина: /block " + str(task_id) + " «ждём доступ к тестам»")
    _check_flow(conn, t, current, target, actor_id)
    if t["parent_id"] is None:
        _check_wip(conn, target)  # подзадачи в лимит колонки не входят
    _undo(conn, actor_id, t, "move")
    conn.execute(
        "UPDATE tasks SET column_id = ?, position = ?, closed_at = ?, blocked_reason = ?, updated_at = ? "
        "WHERE id = ?",
        (
            target["id"],
            _insert_position(conn, int(target["id"]), int(t["priority"])),
            now() if target["is_done"] else None,
            t["blocked_reason"],
            now(),
            task_id,
        ),
    )
    _event(conn, task_id, actor_id, "move", f"{current['name']} -> {target['name']}")
    # задача сдвинулась — алерты о застои и вопросы о блоке назревают заново
    conn.execute("DELETE FROM reminders WHERE task_id = ? AND kind IN ('stale','blockedask')", (task_id,))
    freed: list[dict[str, Any]] = []
    if target["is_done"]:
        _close_children(conn, task_id, actor_id)
        freed = _release_dependents(conn, task_id, actor_id)
        if t["recurrence"] is not None:
            _spawn_recurrence(conn, t)
    return get_task(conn, task_id), freed


def _close_children(conn: sqlite3.Connection, task_id: int, actor_id: int) -> None:
    """Закрыли родителя — открытые подзадачи закрываются вместе с ним."""
    for ch in conn.execute(
        "SELECT id FROM tasks WHERE parent_id = ? AND closed_at IS NULL AND archived_at IS NULL",
        (int(task_id),),
    ).fetchall():
        conn.execute(
            "UPDATE tasks SET closed_at = ?, updated_at = ? WHERE id = ?",
            (now(), now(), int(ch["id"])),
        )
        _event(conn, int(ch["id"]), actor_id, "close", "закрыта вместе с родителем")


def close_task(
    conn: sqlite3.Connection, task_id: int, actor_id: int
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    return move_task(conn, task_id, actor_id, to="done")


def reopen_task(conn: sqlite3.Connection, task_id: int, actor_id: int) -> dict[str, Any]:
    """Вернуть закрытое к жизни: подзадача встаёт в колонку родителя,
    остальным возвращаем closed_at = NULL в их же колонке."""
    t = _guard_edit(conn, task_id, actor_id)
    if t["closed_at"] is None:
        raise BadInput("задача и так открыта")
    column_id = int(t["column_id"])
    if t["parent_id"] is not None:
        column_id = int(get_task(conn, int(t["parent_id"]))["column_id"])
    _undo(conn, actor_id, t, "reopen")
    conn.execute(
        "UPDATE tasks SET column_id = ?, closed_at = NULL, updated_at = ? WHERE id = ?",
        (column_id, now(), int(task_id)),
    )
    _event(conn, int(task_id), actor_id, "reopen", None)
    return get_task(conn, task_id)


# --- приёмка ------------------------------------------------------------


def _check_acceptance(conn: sqlite3.Connection, t: dict[str, Any], actor_id: int) -> None:
    """Закрыть может только заказчик приёмки; остальные ждут."""
    if int(t["accept_by_id"]) != int(actor_id):
        who = display_name(conn, int(t["accept_by_id"]))
        raise Forbidden(f"задачу принимает {who} — пусть закрывает сам или снимите приёмку")


def _member(conn: sqlite3.Connection, user_id: int, area_id: int) -> None:
    """Участник области обязателен: чужого не назначить и не уволить в отпуске."""
    row = conn.execute(
        "SELECT 1 FROM area_members WHERE area_id = ? AND user_id = ?", (int(area_id), int(user_id))
    ).fetchone()
    if row is None:
        raise BadInput(f"{display_name(conn, user_id)} не состоит в области")


def set_acceptance(
    conn: sqlite3.Connection, task_id: int, actor_id: int, user_id: int | None
) -> dict[str, Any]:
    """Заказчик приёмки: без него задачу не закрыть; None снимает требование."""
    _guard_edit(conn, task_id, actor_id)
    if user_id is not None:
        t0 = get_task(conn, task_id)
        _member(conn, int(user_id), area_for_board(conn, int(t0["board_id"])))
    conn.execute(
        "UPDATE tasks SET accept_by_id = ?, updated_at = ? WHERE id = ?",
        (user_id, now(), int(task_id)),
    )
    if user_id is not None:
        # приёмщик подписывается автоматически: закрытие задачи прилетит ему в личку
        conn.execute(
            "INSERT OR IGNORE INTO watchers (task_id, user_id, added_at) VALUES (?, ?, ?)",
            (int(task_id), int(user_id), now()),
        )
    _event(
        conn, int(task_id), actor_id, "accept",
        "" if user_id is None else display_name(conn, int(user_id)),
    )
    return get_task(conn, task_id)


def set_estimate(
    conn: sqlite3.Connection, task_id: int, actor_id: int, minutes: int | None
) -> dict[str, Any]:
    """Оценка задачи в минутах; None снимает."""
    _guard_edit(conn, task_id, actor_id)
    conn.execute(
        "UPDATE tasks SET planned_min = ?, updated_at = ? WHERE id = ?",
        (minutes, now(), int(task_id)),
    )
    _event(conn, int(task_id), actor_id, "est", "" if minutes is None else str(minutes))
    return get_task(conn, task_id)


def add_spent(
    conn: sqlite3.Connection, task_id: int, actor_id: int, minutes: int | None
) -> dict[str, Any]:
    """Приписать потраченное время; None обнуляет счётчик."""
    _guard_edit(conn, task_id, actor_id)
    if minutes is None:
        total: int | None = 0
    else:
        t = get_task(conn, task_id)
        total = int(t["spent_min"] or 0) + int(minutes)
    conn.execute("UPDATE tasks SET spent_min = ?, updated_at = ? WHERE id = ?", (total, now(), int(task_id)))
    _event(conn, int(task_id), actor_id, "spent", str(total))
    return get_task(conn, task_id)


# --- отпуск и передача дел ------------------------------------------------


def set_vacation(
    conn: sqlite3.Connection, area_id: int, actor_id: int, target_id: int, until: int | None
) -> None:
    """Отпуск участника до даты: его не трогают напоминания, очередь обходит."""
    if int(actor_id) != int(target_id):
        require(conn, actor_id, int(area_id), "wip.set")
    _member(conn, int(target_id), int(area_id))
    conn.execute(
        "UPDATE area_members SET vacation = ? WHERE area_id = ? AND user_id = ?",
        (int(until or 0), int(area_id), int(target_id)),
    )


def on_vacation(conn: sqlite3.Connection, user_id: int | None, ts: int) -> bool:
    if user_id is None:
        return False
    row = conn.execute(
        "SELECT 1 FROM area_members WHERE user_id = ? AND vacation > ? LIMIT 1",
        (int(user_id), int(ts)),
    ).fetchone()
    return row is not None


def transfer_tasks(
    conn: sqlite3.Connection, area_id: int, actor_id: int, from_id: int, to_id: int
) -> int:
    """Все открытые задачи from_id в области переходят к to_id."""
    if int(actor_id) != int(from_id):
        require(conn, actor_id, int(area_id), "wip.set")
    _member(conn, int(to_id), int(area_id))
    rows = conn.execute(
        "SELECT t.id FROM tasks t JOIN columns c ON c.id = t.column_id "
        "JOIN boards b ON b.id = c.board_id "
        "WHERE b.area_id = ? AND t.assignee_id = ? AND t.closed_at IS NULL "
        "AND t.archived_at IS NULL",
        (int(area_id), int(from_id)),
    ).fetchall()
    for row in rows:
        conn.execute("UPDATE tasks SET assignee_id = ?, updated_at = ? WHERE id = ?",
                     (int(to_id), now(), int(row["id"])))
        _event(conn, int(row["id"]), actor_id, "assign", display_name(conn, int(to_id)))
    return len(rows)


# --- типы задач -----------------------------------------------------------


def _slugify(name: str) -> str:
    table = str.maketrans({
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
        "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
        "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts",
        "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
        "я": "ya",
    })
    slug = str(name).strip().lower().translate(table)
    slug = re.sub(r"[^a-z0-9]+", "-", slug).strip("-")
    return slug or "тип"


def create_type(
    conn: sqlite3.Connection, area_id: int, actor_id: int, name: str
) -> dict[str, Any]:
    """Новый тип задач области."""
    require(conn, actor_id, int(area_id), "wip.set")
    title = str(name).strip()
    if not title:
        raise BadInput("название типа пустое")
    cur = conn.execute(
        "INSERT INTO task_types (area_id, slug, name, created_at) VALUES (?, ?, ?, ?)",
        (int(area_id), _slugify(title), title, now()),
    )
    return dict(conn.execute("SELECT * FROM task_types WHERE id = ?", (cur.lastrowid,)).fetchone())


def list_types(conn: sqlite3.Connection, area_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT tt.*, "
        "(SELECT COUNT(*) FROM tasks t WHERE t.type_id = tt.id AND t.closed_at IS NULL) AS open_tasks "
        "FROM task_types tt WHERE tt.area_id = ? AND tt.archived_at IS NULL ORDER BY tt.name",
        (int(area_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def _pick_type(conn: sqlite3.Connection, area_id: int, ref: str) -> dict[str, Any]:
    ref = str(ref).strip().lower()
    for item in list_types(conn, area_id):
        if str(item["name"]).lower() == ref or str(item["slug"]) == ref:
            return item
    raise NotFound(f"нет типа «{ref}»")


def delete_type(conn: sqlite3.Connection, type_id: int, actor_id: int) -> str:
    row = conn.execute("SELECT * FROM task_types WHERE id = ?", (int(type_id),)).fetchone()
    if row is None:
        raise NotFound("нет такого типа")
    require(conn, actor_id, int(row["area_id"]), "wip.set")
    used = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE type_id = ? AND closed_at IS NULL", (int(type_id),)
    ).fetchone()[0]
    if used:
        raise BadInput(f"на типе ещё {used} открытых задач")
    conn.execute("DELETE FROM task_types WHERE id = ?", (int(type_id),))
    return str(row["name"])


def set_task_type(
    conn: sqlite3.Connection, task_id: int, actor_id: int, type_id: int | None
) -> dict[str, Any]:
    """Тип задачи; None снимает."""
    _guard_edit(conn, task_id, actor_id)
    if type_id is not None and conn.execute(
        "SELECT 1 FROM task_types WHERE id = ? AND archived_at IS NULL", (int(type_id),)
    ).fetchone() is None:
        raise NotFound("нет такого типа")
    conn.execute("UPDATE tasks SET type_id = ?, updated_at = ? WHERE id = ?",
                 (type_id, now(), int(task_id)))
    name = "" if type_id is None else str(conn.execute(
        "SELECT name FROM task_types WHERE id = ?", (int(type_id),)
    ).fetchone()["name"])
    _event(conn, int(task_id), actor_id, "type", name)
    return get_task(conn, task_id)


def type_of(conn: sqlite3.Connection, task_id: int) -> str | None:
    row = conn.execute(
        "SELECT tt.name FROM task_types tt JOIN tasks t ON t.type_id = tt.id WHERE t.id = ?",
        (int(task_id),),
    ).fetchone()
    return None if row is None else str(row["name"])


# --- сохраняемые шаблоны ---------------------------------------------------


def save_template(
    conn: sqlite3.Connection, task_id: int, actor_id: int, name: str
) -> dict[str, Any]:
    """Задача становится шаблоном области: заголовок, описание, ярлыки, чек-лист."""
    t = get_task(conn, task_id)
    area_id = area_for_board(conn, int(t["board_id"]))
    require(conn, actor_id, area_id, "task.create")
    title = str(name).strip()
    if not title:
        raise BadInput("название шаблона пустое")
    fields = {
        "title": str(t["title"]),
        "notes": t["notes"],
        "description": t["description"],
        "priority": int(t["priority"] or 1),
        "labels": labels_of(conn, int(task_id)),
        "checks": [str(c["text"]) for c in checks_of(conn, int(task_id))],
    }
    theme_row = (
        conn.execute("SELECT title FROM themes WHERE id = ?", (t["theme_id"],)).fetchone()
        if t["theme_id"] is not None else None
    )
    if theme_row is not None:
        fields["theme"] = str(theme_row["title"])
    conn.execute(
        "INSERT INTO templates (area_id, name, fields, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
        (area_id, title, json.dumps(fields, ensure_ascii=False), int(actor_id), now()),
    )
    return dict(conn.execute(
        "SELECT * FROM templates WHERE area_id = ? AND name = ?", (area_id, title)
    ).fetchone())


def list_templates(conn: sqlite3.Connection, area_id: int) -> list[dict[str, Any]]:
    out = []
    for row in conn.execute(
        "SELECT * FROM templates WHERE area_id = ? AND archived_at IS NULL ORDER BY name",
        (int(area_id),),
    ):
        item = dict(row)
        item["fields"] = json.loads(item["fields"] or "{}")
        out.append(item)
    return out


def _pick_template(conn: sqlite3.Connection, area_id: int, ref: str) -> dict[str, Any]:
    ref = str(ref).strip().lower()
    for item in list_templates(conn, area_id):
        if str(item["name"]).lower() == ref:
            return item
    raise NotFound(f"нет шаблона «{ref}»")


def delete_template(conn: sqlite3.Connection, tpl_id: int, actor_id: int) -> str:
    row = conn.execute("SELECT * FROM templates WHERE id = ?", (int(tpl_id),)).fetchone()
    if row is None:
        raise NotFound("нет такого шаблона")
    if int(row["created_by"]) != int(actor_id):
        require(conn, actor_id, int(row["area_id"]), "wip.set")
    conn.execute("DELETE FROM templates WHERE id = ?", (int(tpl_id),))
    return str(row["name"])


def use_template(
    conn: sqlite3.Connection, tpl_id: int, actor_id: int, board_id: int,
    title: str | None = None,
) -> dict[str, Any]:
    """Шаблон рождает задачу: поля и ярлыки те же, исполнитель не назначается."""
    tpl = conn.execute("SELECT * FROM templates WHERE id = ?", (int(tpl_id),)).fetchone()
    if tpl is None:
        raise NotFound("нет такого шаблона")
    area_id = area_for_board(conn, int(board_id))
    if int(tpl["area_id"]) != int(area_id):
        raise BadInput("шаблон из другой области")
    require(conn, actor_id, int(area_id), "task.create")
    fields = json.loads(tpl["fields"] or "{}")
    new_title = (title or "").strip() or str(fields.get("title") or tpl["name"])
    task = create_task(
        conn, board_id=int(board_id), actor_id=int(actor_id), title=new_title,
        notes=fields.get("notes"), priority=int(fields.get("priority") or 1),
        labels=tuple(fields.get("labels") or ()),
    )
    task_id = int(task["id"])
    if fields.get("description"):
        set_description(conn, task_id, int(actor_id), str(fields["description"]))
    for text in fields.get("checks") or ():
        add_check(conn, task_id, str(text), int(actor_id))
    theme_name = fields.get("theme")
    if theme_name:
        existing = conn.execute(
            "SELECT id FROM themes WHERE area_id = ? AND title = ?", (int(area_id), str(theme_name))
        ).fetchone()
        theme_id = int(existing["id"]) if existing else int(
            create_theme(conn, area_id=int(area_id), actor_id=int(actor_id), title=str(theme_name))["id"]
        )
        set_task_theme(conn, task_id, int(actor_id), theme_id)
    _event(conn, task_id, int(actor_id), "tpl", str(tpl["name"]))
    return get_task(conn, task_id)


# --- правила переходов ------------------------------------------------------


def list_transitions(conn: sqlite3.Connection, board_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT ft.id, f.name AS from_name, t.name AS to_name, ft.role, ft.action "
        "FROM flow_transitions ft "
        "JOIN columns f ON f.id = ft.from_column JOIN columns t ON t.id = ft.to_column "
        "WHERE ft.board_id = ? ORDER BY f.position, t.position",
        (int(board_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def add_transition(
    conn: sqlite3.Connection, board_id: int, actor_id: int,
    from_ref: str, to_ref: str, role: str, action: str = "move",
) -> dict[str, Any]:
    """Разрешает переход from->to участникам с ролью role (owner/executor/helper/watcher)."""
    require(conn, actor_id, area_for_board(conn, int(board_id)), "column.manage")
    role_map = {"owner": "owner", "автор": "owner", "executor": "executor", "исполнитель": "executor",
                "helper": "helper", "помощник": "helper", "watcher": "watcher", "наблюдатель": "watcher"}
    if role.lower() not in role_map:
        raise BadInput("роли: автор, исполнитель, помощник, наблюдатель")
    current = pick_column(conn, int(board_id), from_ref)
    target = pick_column(conn, int(board_id), to_ref)
    conn.execute(
        "INSERT OR IGNORE INTO flow_transitions "
        "(board_id, from_column, to_column, role, action, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (int(board_id), int(current["id"]), int(target["id"]), role_map[role.lower()], action, now()),
    )
    return {"from": str(current["name"]), "to": str(target["name"]), "role": role_map[role.lower()]}


def delete_transition(conn: sqlite3.Connection, trans_id: int, actor_id: int) -> None:
    row = conn.execute("SELECT * FROM flow_transitions WHERE id = ?", (int(trans_id),)).fetchone()
    if row is None:
        raise NotFound("нет такого правила")
    require(conn, actor_id, area_for_board(conn, int(row["board_id"])), "column.manage")
    conn.execute("DELETE FROM flow_transitions WHERE id = ?", (int(trans_id),))


def _actor_task_role(conn: sqlite3.Connection, t: dict[str, Any], actor_id: int) -> str:
    """Роль человека применительно к задаче — для правил переходов."""
    if int(t["created_by"]) == int(actor_id):
        return "owner"
    if t["assignee_id"] is not None and int(t["assignee_id"]) == int(actor_id):
        return "executor"
    if _is_helper(conn, int(t["id"]), int(actor_id)):
        return "helper"
    return "watcher"


def _check_flow(
    conn: sqlite3.Connection, t: dict[str, Any], current: dict, target: dict, actor_id: int
) -> None:
    """Если для перехода заданы правила — пускать только разрешённые роли."""
    rows = conn.execute(
        "SELECT role FROM flow_transitions WHERE board_id = ? AND from_column = ? AND to_column = ? "
        "AND action = 'move'",
        (int(t["board_id"]), int(current["id"]), int(target["id"])),
    ).fetchall()
    if not rows:
        return
    role = _actor_task_role(conn, t, actor_id)
    allowed = {str(r["role"]) for r in rows}
    if "watcher" in allowed:  # наблюдателю можно всё — правило для всех
        return
    if role not in allowed and role_of(conn, actor_id, area_for_board(conn, int(t["board_id"]))) not in (
        "manager",
        "admin",
        "owner",
    ):
        names = ", ".join(sorted(allowed))
        raise Forbidden(f"этот переход разрешён только ролям: {names}")


# --- гостевая ссылка --------------------------------------------------------


def set_guest_link(conn: sqlite3.Connection, board_id: int, actor_id: int, on: bool) -> str | None:
    """Включает/выключает гостевую ссылку борда; возвращает токен или None."""
    require(conn, actor_id, area_for_board(conn, int(board_id)), "column.manage")
    if not on:
        conn.execute("UPDATE boards SET guest_token = NULL WHERE id = ?", (int(board_id),))
        return None
    row = conn.execute("SELECT guest_token FROM boards WHERE id = ?", (int(board_id),)).fetchone()
    if row is not None and row["guest_token"]:
        return str(row["guest_token"])
    token = secrets.token_urlsafe(9)
    conn.execute("UPDATE boards SET guest_token = ? WHERE id = ?", (token, int(board_id)))
    return token


def join_by_token(conn: sqlite3.Connection, user_id: int, token: str) -> dict[str, Any] | None:
    """Гость входит по ссылке: становится наблюдателем области борда."""
    row = conn.execute(
        "SELECT b.* FROM boards b WHERE b.guest_token = ? AND b.archived_at IS NULL",
        (str(token),),
    ).fetchone()
    if row is None:
        return None
    area_id = int(row["area_id"])
    exists = conn.execute(
        "SELECT role FROM area_members WHERE area_id = ? AND user_id = ?", (area_id, int(user_id))
    ).fetchone()
    if exists is None:
        conn.execute(
            "INSERT INTO area_members (area_id, user_id, role, joined_at) VALUES (?, ?, 'viewer', ?)",
            (area_id, int(user_id), now()),
        )
    return dict(row)


# --- ключи HTTP-API --------------------------------------------------------


def create_api_key(
    conn: sqlite3.Connection, area_id: int, actor_id: int, name: str, scopes: str = "read"
) -> tuple[dict[str, Any], str]:
    """Новый ключ: наружу отдаётся один раз, в базе лежит только хэш."""
    require(conn, actor_id, int(area_id), "settings.manage")
    import hashlib

    plain = "tgk_" + secrets.token_urlsafe(24)
    digest = hashlib.sha256(plain.encode("utf-8")).hexdigest()
    cur = conn.execute(
        "INSERT INTO api_keys (area_id, key_hash, name, scopes, created_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (int(area_id), digest, str(name).strip() or "ключ", scopes, int(actor_id), now()),
    )
    row = dict(conn.execute("SELECT * FROM api_keys WHERE id = ?", (cur.lastrowid,)).fetchone())
    return row, plain


def list_api_keys(conn: sqlite3.Connection, area_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, name, scopes, created_at, last_used_at, expires_at, revoked_at "
        "FROM api_keys WHERE area_id = ? AND revoked_at IS NULL ORDER BY id",
        (int(area_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def revoke_api_key(conn: sqlite3.Connection, key_id: int, actor_id: int) -> str:
    row = conn.execute("SELECT * FROM api_keys WHERE id = ?", (int(key_id),)).fetchone()
    if row is None:
        raise NotFound("нет такого ключа")
    require(conn, actor_id, int(row["area_id"]), "settings.manage")
    conn.execute("UPDATE api_keys SET revoked_at = ? WHERE id = ?", (now(), int(key_id)))
    return str(row["name"])


def check_api_key(conn: sqlite3.Connection, plain: str) -> dict[str, Any] | None:
    """Живой ли ключ: хэш, срок, отзыв; отмечает использование."""
    if not plain:
        return None
    import hashlib

    digest = hashlib.sha256(plain.encode("utf-8")).hexdigest()
    row = conn.execute(
        "SELECT * FROM api_keys WHERE key_hash = ? AND revoked_at IS NULL", (digest,)
    ).fetchone()
    if row is None:
        return None
    if row["expires_at"] is not None and int(row["expires_at"]) < now():
        return None
    conn.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (now(), int(row["id"])))
    return dict(row)


# --- повторяющиеся задачи ----------------------------------------------


def set_recurrence(
    conn: sqlite3.Connection, task_id: int, actor_id: int, spec: str | None,
    tz: ZoneInfo | None = None,
) -> dict[str, Any]:
    """Назначает правило повтора; «нет» снимает его вместе с следующим заходом."""
    t = _guard_edit(conn, task_id, actor_id)
    try:
        rule = parse_recurrence(spec)
    except ValueError as exc:
        raise BadInput(str(exc)) from exc
    if rule is None:
        conn.execute(
            "UPDATE tasks SET recurrence = NULL, recurrence_next = NULL, updated_at = ? WHERE id = ?",
            (now(), int(task_id)),
        )
        _event(conn, int(task_id), actor_id, "repeat", "нет")
        return get_task(conn, task_id)
    base = int(t["due_at"]) if t["due_at"] is not None else now()
    nxt = next_occurrence(rule, base, tz or ZoneInfo("UTC"))
    conn.execute(
        "UPDATE tasks SET recurrence = ?, recurrence_next = ?, updated_at = ? WHERE id = ?",
        (rule, nxt, now(), int(task_id)),
    )
    _event(conn, int(task_id), actor_id, "repeat", rule)
    return get_task(conn, task_id)


def _alive_recurrence(conn: sqlite3.Connection, t: dict[str, Any]) -> bool:
    """Живой экземпляр серии: та же доска, заголовок и правило, ещё не закрыт."""
    row = conn.execute(
        "SELECT 1 FROM tasks WHERE board_id = ? AND title = ? AND recurrence = ? "
        "AND closed_at IS NULL LIMIT 1",
        (int(t["board_id"]), str(t["title"]), str(t["recurrence"])),
    ).fetchone()
    return row is not None


def _repeat_target(conn: sqlite3.Connection, board_id: int) -> dict[str, Any]:
    """Колонка для нового экземпляра: очередь, иначе бэклог, иначе первая."""
    for kind in ("queue", "backlog"):
        row = conn.execute(
            "SELECT * FROM columns WHERE board_id = ? AND kind = ? ORDER BY position LIMIT 1",
            (board_id, kind),
        ).fetchone()
        if row is not None:
            return dict(row)
    return columns_of(conn, board_id)[0]


def _spawn_recurrence(conn: sqlite3.Connection, t: dict[str, Any]) -> dict[str, Any] | None:
    """Закрытие экземпляра рождает следующий: та же доска, ярлыки и тема, срок — следующий заход."""
    rule = str(t["recurrence"])
    if _alive_recurrence(conn, t):
        return None
    tz = ZoneInfo("UTC")
    nxt = int(t["recurrence_next"]) if t["recurrence_next"] is not None else next_occurrence(rule, now(), tz)
    target = _repeat_target(conn, int(t["board_id"]))
    cur = conn.execute(
        "INSERT INTO tasks (board_id, column_id, title, notes, priority, assignee_id, created_by, "
        "due_at, position, created_at, updated_at, theme_id, recurrence, recurrence_next) "
        "VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            int(t["board_id"]),
            int(target["id"]),
            str(t["title"]),
            t["notes"],
            int(t["priority"]),
            int(t["created_by"]),
            nxt,
            _insert_position(conn, int(target["id"]), int(t["priority"])),
            now(),
            now(),
            t["theme_id"],
            rule,
            next_occurrence(rule, nxt, tz),
        ),
    )
    task_id = _last_id(cur)
    for name in labels_of(conn, int(t["id"])):
        conn.execute(
            "INSERT OR IGNORE INTO task_labels (task_id, label_id) "
            "SELECT ?, id FROM labels WHERE area_id = ? AND name = ?",
            (task_id, area_for_board(conn, int(t["board_id"])), name),
        )
    _event(conn, task_id, int(t["created_by"]), "repeat", rule)
    return get_task(conn, task_id)


def recurrence_catchup(conn: sqlite3.Connection, ts: int, tz: ZoneInfo | None = None) -> int:
    """Страховка в tick: закрытая серия без живого экземпляра догоняется по расписанию."""
    spawned = 0
    zone = tz or ZoneInfo("UTC")
    for row in conn.execute(
        "SELECT * FROM tasks WHERE recurrence IS NOT NULL AND closed_at IS NOT NULL"
    ).fetchall():
        t = dict(row)
        if t["recurrence_next"] is None:
            base = int(t["due_at"]) if t["due_at"] is not None else int(t["closed_at"])
            t["recurrence_next"] = next_occurrence(str(t["recurrence"]), base, zone)
            conn.execute(
                "UPDATE tasks SET recurrence_next = ? WHERE id = ?", (t["recurrence_next"], int(t["id"]))
            )
        if int(t["recurrence_next"]) <= ts and not _alive_recurrence(conn, t) and _spawn_recurrence(conn, t):
            spawned += 1
    return spawned


def _release_dependents(conn: sqlite3.Connection, closed_id: int, actor_id: int) -> list[dict[str, Any]]:
    """Закрыли блокирующую — снимаем «Блок» с тех, у кого больше нет блокеров."""
    waiting = conn.execute(
        "SELECT task_id FROM links WHERE depends_on = ? AND task_id != ?", (closed_id, closed_id)
    ).fetchall()
    out: list[dict[str, Any]] = []
    for w in waiting:
        tid = int(w["task_id"])
        t = get_task(conn, tid)
        if t["closed_at"] is not None:
            continue
        row = conn.execute(
            "SELECT COUNT(*) FROM links l JOIN tasks b ON b.id = l.depends_on "
            "WHERE l.task_id = ? AND b.closed_at IS NULL",
            (tid,),
        ).fetchone()
        still = int(row[0]) if row else 0
        if still:
            continue
        current = column(conn, int(t["column_id"]))
        if current["kind"] == "blocked":
            target = pick_column(conn, int(t["board_id"]), "queue")
            conn.execute(
                "UPDATE tasks SET column_id = ?, blocked_reason = NULL, updated_at = ? WHERE id = ?",
                (target["id"], now(), tid),
            )
            _event(conn, tid, actor_id, "auto-unblocked", f"блокирующая {closed_id} закрыта")
        out.append(get_task(conn, tid))
    return out


def _would_cycle(conn: sqlite3.Connection, task_id: int, blocker_id: int) -> bool:
    """Ждёт ли блокер (прямо или через цепочку) саму задачу — тогда получится круг."""
    seen: set[int] = set()
    stack = [int(blocker_id)]
    while stack:
        node = stack.pop()
        if node == int(task_id):
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(
            int(r["depends_on"])
            for r in conn.execute("SELECT depends_on FROM links WHERE task_id = ?", (node,))
        )
    return False


def _mirror_link(conn: sqlite3.Connection, blocker_id: int, task_id: int, actor_id: int, kind: str) -> None:
    """Зависимость пишется и в словарь связей: там вид связи и автор."""
    conn.execute(
        "INSERT OR IGNORE INTO task_links (from_task, to_task, kind, created_by, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (int(blocker_id), int(task_id), kind, actor_id, now()),
    )


def depend(
    conn: sqlite3.Connection, task_id: int, blocker_id: int, actor_id: int,
    *, lag_days: int | None = None,
) -> None:
    t, b = get_task(conn, task_id), get_task(conn, blocker_id)
    require(
        conn,
        actor_id,
        area_for_board(conn, int(t["board_id"])),
        "task.update.any" if t["assignee_id"] not in (None, actor_id) else "task.update.self",
    )
    if task_id == blocker_id:
        raise BadInput("задача не может ждать сама себя")
    if _would_cycle(conn, task_id, blocker_id):
        raise BadInput(f"получается круг: {blocker_id} и так ждёт {task_id}")
    if lag_days is not None:
        lag_days = int(lag_days)
        if lag_days < 0:
            raise BadInput("лаг связи не может быть отрицательным")
    _mirror_link(conn, blocker_id, task_id, actor_id, "blocks")
    conn.execute(
        "INSERT OR IGNORE INTO links (task_id, depends_on) VALUES (?, ?)", (task_id, blocker_id)
    )
    if lag_days is not None:
        conn.execute(
            "UPDATE links SET lag_days = ? WHERE task_id = ? AND depends_on = ?",
            (lag_days, task_id, blocker_id),
        )
    _event(conn, task_id, actor_id, "depends", f"ждёт {blocker_id}")
    if b["closed_at"] is None and t["closed_at"] is None:
        reason = f"ждёт {blocker_id}: {b['title']}"
        move_to_blocked_reason(conn, task_id, actor_id, reason)


def set_link_lag(
    conn: sqlite3.Connection, task_id: int, blocker_id: int, actor_id: int, lag_days: int
) -> dict[str, Any]:
    """Задержка связи в рабочих днях (FS+lag из MS Project): преемник стартует
    через lag рабочих дней после окончания предшественника."""
    _guard_edit(conn, task_id, actor_id)
    if conn.execute(
        "SELECT 1 FROM links WHERE task_id = ? AND depends_on = ?", (task_id, blocker_id)
    ).fetchone() is None:
        raise NotFound(f"задача {task_id} не ждёт {blocker_id}")
    lag_days = int(lag_days)
    if lag_days < 0:
        raise BadInput("лаг связи не может быть отрицательным")
    conn.execute(
        "UPDATE links SET lag_days = ? WHERE task_id = ? AND depends_on = ?",
        (lag_days, task_id, blocker_id),
    )
    _touch(conn, task_id)
    _event(conn, task_id, actor_id, "lag", f"лаг связи с {blocker_id}: {lag_days} дн")
    return get_task(conn, task_id)


def unlink(
    conn: sqlite3.Connection, task_id: int, blocker_id: int, actor_id: int
) -> tuple[dict[str, Any], bool]:
    """Снимает зависимость (`/depends 12 -`).

    Колонка сама не меняется: задача остаётся в «Блоке». Если это был последний
    открытый блокер, авто-причина «ждёт N: …» теряет источник и становится
    причиной человека — текст сохраняется, но требует редактирования, и об этом
    говорит второй ответ.
    """
    t = _guard_edit(conn, task_id, actor_id)
    area_id = area_for_board(conn, int(t["board_id"]))
    if conn.execute(
        "SELECT 1 FROM links WHERE task_id = ? AND depends_on = ?", (task_id, blocker_id)
    ).fetchone() is None:
        raise NotFound(f"задача {task_id} не ждёт {blocker_id}")
    conn.execute("DELETE FROM links WHERE task_id = ? AND depends_on = ?", (task_id, blocker_id))
    conn.execute(
        "DELETE FROM task_links WHERE from_task = ? AND to_task = ? AND kind = 'blocks'",
        (blocker_id, task_id),
    )
    _touch(conn, task_id)
    _event(conn, task_id, actor_id, "unlink", f"снята зависимость от {blocker_id}")
    current = column(conn, int(t["column_id"]))
    if current["kind"] != "blocked":
        return get_task(conn, task_id), False
    open_blockers = conn.execute(
        "SELECT COUNT(*) FROM links l JOIN tasks b ON b.id = l.depends_on "
        "WHERE l.task_id = ? AND b.closed_at IS NULL",
        (task_id,),
    ).fetchone()
    if int(open_blockers[0] or 0):
        return get_task(conn, task_id), False
    reason = str(t["blocked_reason"] or "")
    if not reason.startswith(f"ждёт {blocker_id}"):
        return get_task(conn, task_id), False
    _audit(
        conn,
        area_id,
        actor_id,
        "unlink",
        "task",
        int(task_id),
        {"reason": reason},
        {"reason": reason, "manual": True},
    )
    return get_task(conn, task_id), True


def move_to_blocked_reason(
    conn: sqlite3.Connection, task_id: int, actor_id: int, reason: str
) -> dict[str, Any]:
    t = get_task(conn, task_id)
    current = column(conn, int(t["column_id"]))
    if current["kind"] == "blocked" or t["closed_at"] is not None:
        return t
    _undo(conn, actor_id, t, "block")
    target = pick_column(conn, int(t["board_id"]), "blocked")
    conn.execute(
        "UPDATE tasks SET column_id = ?, blocked_reason = ?, updated_at = ? WHERE id = ?",
        (target["id"], reason, now(), task_id),
    )
    return get_task(conn, task_id)


def block_task(conn: sqlite3.Connection, task_id: int, actor_id: int, reason: str | None) -> dict[str, Any]:
    if not reason:
        raise BadInput("нужна причина: /block " + str(task_id) + " «ждём доступ к тестам»")
    t = get_task(conn, task_id)
    current = column(conn, int(t["column_id"]))
    if current["kind"] != "blocked":
        return move_task(conn, task_id, actor_id, to="blocked", reason=reason)[0]
    conn.execute(
        "UPDATE tasks SET blocked_reason = ?, updated_at = ? WHERE id = ?", (reason.strip(), now(), task_id)
    )
    _event(conn, task_id, actor_id, "block", reason)
    return get_task(conn, task_id)


def unblock_task(conn: sqlite3.Connection, task_id: int, actor_id: int) -> dict[str, Any]:
    """Снимает блокировку: возвращает задачу в очередь и убирает причину."""
    t = get_task(conn, task_id)
    current = column(conn, int(t["column_id"]))
    if current["kind"] == "blocked":
        t = move_task(conn, task_id, actor_id, to="queue")[0]
    if t["blocked_reason"] is not None:
        conn.execute("UPDATE tasks SET blocked_reason = NULL WHERE id = ?", (task_id,))
        _event(conn, task_id, actor_id, "unblock")
    return get_task(conn, task_id)


def set_priority(conn: sqlite3.Connection, task_id: int, actor_id: int, priority: int) -> dict[str, Any]:
    t = _guard_edit(conn, task_id, actor_id)
    _undo(conn, actor_id, t, "priority")
    conn.execute("UPDATE tasks SET priority = ?, updated_at = ? WHERE id = ?", (priority, now(), task_id))
    _event(conn, task_id, actor_id, "priority", PRIO_LABEL[priority])
    return get_task(conn, task_id)


def _is_helper(conn: sqlite3.Connection, task_id: int, actor_id: int) -> bool:
    """Помощник задачи: тот, кто в списке участников или в старой таблице helpers."""
    row = conn.execute(
        "SELECT 1 FROM task_helpers WHERE task_id = ? AND user_id = ? "
        "UNION SELECT 1 FROM task_participants WHERE task_id = ? AND user_id = ? AND removed_at IS NULL",
        (task_id, actor_id, task_id, actor_id),
    ).fetchone()
    return row is not None


def _guard_edit(conn: sqlite3.Connection, task_id: int, actor_id: int) -> dict[str, Any]:
    t = get_task(conn, task_id)
    # Помощник может править задачу так же, как её исполнитель; автор — свой заказ,
    # даже когда назначил его другому (так проситель правит свои задачи).
    if t["assignee_id"] == actor_id or t["created_by"] == actor_id or _is_helper(conn, task_id, actor_id):
        action = "task.update.self"
    elif t["assignee_id"] is None:
        action = "task.update.free"
    else:
        action = "task.update.any"
    require(conn, actor_id, area_for_board(conn, int(t["board_id"])), action)
    return t


def assign(conn: sqlite3.Connection, task_id: int, actor_id: int, user_id: int | None) -> dict[str, Any]:
    t = _guard_edit(conn, task_id, actor_id)
    # назначить другого может руководитель или автор задачи — проситель заказывает работу
    if user_id is not None and user_id != actor_id and int(t["created_by"]) != int(actor_id):
        require(conn, actor_id, area_for_board(conn, int(t["board_id"])), "task.update.any")
    _undo(conn, actor_id, t, "assign")
    conn.execute("UPDATE tasks SET assignee_id = ?, updated_at = ? WHERE id = ?", (user_id, now(), task_id))
    _event(conn, task_id, actor_id, "assign", display_name(conn, user_id))
    return get_task(conn, task_id)


def return_task(
    conn: sqlite3.Connection, task_id: int, actor_id: int, reason: str | None = None
) -> tuple[dict[str, Any], bool]:
    """Вернуть дело выдавшему: исполнитель и помощник могут, остальные — нет.

    Причина остаётся заметкой на карточке; задача сдвигается на колонку влево,
    если правила переходов и WIP этого не запрещают.
    """
    t = get_task(conn, task_id)
    if t["closed_at"] is not None:
        raise BadInput("задача уже закрыта")
    role = _actor_task_role(conn, t, actor_id)
    if role not in ("executor", "helper"):
        require(conn, actor_id, area_for_board(conn, int(t["board_id"])), "task.update.any")
    if reason:
        add_note(conn, task_id, actor_id, reason)
    moved = False
    cols = columns_of(conn, int(t["board_id"]))
    index = next((i for i, c in enumerate(cols) if int(c["id"]) == int(t["column_id"])), -1)
    if index > 0:
        try:
            move_task(conn, task_id, actor_id, step=-1)
            moved = True
        except (BadMove, WipLimit, Forbidden):
            pass  # правила или WIP не пускают: колонка остаётся как есть
    t = get_task(conn, task_id)
    creator = int(t["created_by"])
    if t["assignee_id"] is None or int(t["assignee_id"]) != creator:
        _undo(conn, actor_id, t, "back")
        conn.execute(
            "UPDATE tasks SET assignee_id = ?, updated_at = ? WHERE id = ?", (creator, now(), task_id)
        )
        _event(conn, task_id, actor_id, "assign", display_name(conn, creator))
    return get_task(conn, task_id), moved


def set_due(conn: sqlite3.Connection, task_id: int, actor_id: int, due_at: int | None) -> dict[str, Any]:
    t = _guard_edit(conn, task_id, actor_id)
    _undo(conn, actor_id, t, "due")
    conn.execute("UPDATE tasks SET due_at = ?, updated_at = ? WHERE id = ?", (due_at, now(), task_id))
    # Новый срок — новый отсчёт: отметки прошлой рассылки убираются, иначе
    # «через 24 часа» не придёт, а «просрочено» останется от старого срока.
    conn.execute("DELETE FROM reminders WHERE task_id = ?", (task_id,))
    _event(conn, task_id, actor_id, "due", str(due_at))
    return get_task(conn, task_id)


_KEEP = object()  # «параметр не прислали — не трогаем поле»


def set_schedule(
    conn: sqlite3.Connection, task_id: int, actor_id: int,
    *, start_at: Any = _KEEP, duration_days: Any = _KEEP,
) -> dict[str, Any]:
    """Поля проектного плана: старт (для планировщика — ограничение «не ранее»)
    и длительность в рабочих днях; длительность 0 — веха."""
    t = _guard_edit(conn, task_id, actor_id)
    if duration_days is not _KEEP and duration_days is not None:
        duration_days = int(duration_days)
        if duration_days < 0:
            raise BadInput("длительность не может быть отрицательной")
    _undo(conn, actor_id, t, "schedule")
    if start_at is not _KEEP:
        conn.execute(
            "UPDATE tasks SET start_at = ? WHERE id = ?",
            (None if start_at is None else int(start_at), task_id),
        )
    if duration_days is not _KEEP:
        conn.execute("UPDATE tasks SET duration_days = ? WHERE id = ?", (duration_days, task_id))
    _touch(conn, task_id)
    parts = []
    if start_at is not _KEEP:
        parts.append("старт: " + ("снят" if start_at is None else str(start_at)))
    if duration_days is not _KEEP:
        parts.append("длительность: " + ("снята" if duration_days is None else f"{duration_days} дн"))
    _event(conn, task_id, actor_id, "schedule", "; ".join(parts))
    return get_task(conn, task_id)


def reorder(conn: sqlite3.Connection, task_id: int, actor_id: int, up: bool) -> dict[str, Any]:
    t = _guard_edit(conn, task_id, actor_id)
    rows = conn.execute(
        "SELECT id, position FROM tasks WHERE column_id = ? AND closed_at IS NULL ORDER BY position",
        (t["column_id"],),
    ).fetchall()
    idx = next(i for i, r in enumerate(rows) if int(r["id"]) == task_id)
    swap = idx - 1 if up else idx + 1
    if swap < 0 or swap >= len(rows):
        raise BadMove("уже на краю колонки")
    _undo(conn, actor_id, t, "order")
    conn.execute("UPDATE tasks SET position = ? WHERE id = ?", (rows[swap]["position"], task_id))
    conn.execute("UPDATE tasks SET position = ? WHERE id = ?", (t["position"], int(rows[swap]["id"])))
    _touch(conn, task_id)
    return get_task(conn, task_id)


def delete_task(conn: sqlite3.Connection, task_id: int, actor_id: int) -> str:
    """Смерть задачи: строка удаляется, но полный снимок остаётся в undo."""
    t = get_task(conn, task_id)
    area_id = area_for_board(conn, int(t["board_id"]))
    if t["created_by"] == actor_id:
        require(conn, actor_id, area_id, "task.delete.own")
    else:
        require(conn, actor_id, area_id, "task.delete.any")
    conn.execute(
        "INSERT INTO undo (user_id, task_id, kind, before, created_at) VALUES (?, ?, 'delete', ?, ?)",
        (actor_id, task_id, _snapshot(conn, t), now()),
    )
    conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    _audit(conn, area_id, actor_id, "delete", "task", int(task_id), {"title": t["title"]}, None)
    return t["title"]


def archive_task(conn: sqlite3.Connection, task_id: int, actor_id: int) -> dict[str, Any]:
    """Задача уходит в архив: живёт в базе, но не светится ни в каких лентах."""
    t = _guard_edit(conn, task_id, actor_id)
    if t["archived_at"] is not None:
        raise BadInput("задача уже в архиве")
    conn.execute("UPDATE tasks SET archived_at = ? WHERE id = ?", (now(), int(task_id)))
    _event(conn, int(task_id), actor_id, "archive", None)
    return get_task(conn, task_id)


def unarchive_task(conn: sqlite3.Connection, task_id: int, actor_id: int) -> dict[str, Any]:
    """Возврат из архива: задача снова в своей колонке."""
    t = _guard_edit(conn, task_id, actor_id)
    if t["archived_at"] is None:
        raise BadInput("задача и так не в архиве")
    conn.execute("UPDATE tasks SET archived_at = NULL WHERE id = ?", (int(task_id),))
    _event(conn, int(task_id), actor_id, "unarchive", None)
    return get_task(conn, task_id)


def duplicate_task(conn: sqlite3.Connection, task_id: int, actor_id: int) -> dict[str, Any]:
    """Копия задачи в очереди: текст, описание, ярлыки, чек-лист, тип, тема, приоритет.

    Исполнитель, срок и связи не копируются — копия начинает жизнь сама.
    """
    src = get_task(conn, task_id)
    copy = create_task(
        conn,
        board_id=int(src["board_id"]),
        actor_id=actor_id,
        title=str(src["title"]),
        notes=src["notes"],
        priority=int(src["priority"] or 1),
    )
    new_id = int(copy["id"])
    if src["description"]:
        conn.execute("UPDATE tasks SET description = ? WHERE id = ?", (src["description"], new_id))
    if src["theme_id"] is not None:
        set_task_theme(conn, new_id, actor_id, int(src["theme_id"]))
    if src["type_id"] is not None:
        set_task_type(conn, new_id, actor_id, int(src["type_id"]))
    for name in labels_of(conn, int(task_id)):
        add_label(conn, new_id, name, actor_id)
    for row in conn.execute(
        "SELECT text FROM checks WHERE task_id = ? ORDER BY position", (int(task_id),)
    ):
        add_check(conn, new_id, str(row["text"]), actor_id)
    for ch in children_of(conn, int(task_id)):
        create_task(
            conn,
            board_id=int(src["board_id"]),
            actor_id=actor_id,
            title=str(ch["title"]),
            parent_id=new_id,
        )
    return get_task(conn, new_id)


def create_subtask(
    conn: sqlite3.Connection, parent_id: int, actor_id: int, title: str
) -> dict[str, Any]:
    """Подзадача: та же доска и колонка, что у родителя; исполнителя и срок наследует."""
    parent = get_task(conn, parent_id)
    return create_task(
        conn,
        board_id=int(parent["board_id"]),
        actor_id=actor_id,
        title=title,
        column_id=int(parent["column_id"]),
        parent_id=int(parent_id),
        assignee_id=parent["assignee_id"],
        priority=int(parent["priority"] or 1),
    )


def children_of(conn: sqlite3.Connection, task_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM tasks WHERE parent_id = ? ORDER BY position, id", (int(task_id),)
    )
    return [dict(r) for r in rows]


def subtask_rollup(conn: sqlite3.Connection, task_id: int) -> dict[str, Any]:
    """Сводка по подзадачам: сколько закрыто, какой труд свёрнут в родителя."""
    kids = conn.execute(
        "SELECT closed_at, planned_min, spent_min FROM tasks WHERE parent_id = ?", (int(task_id),)
    ).fetchall()
    return {
        "total": len(kids),
        "done": sum(1 for k in kids if k["closed_at"] is not None),
        "planned_min": sum(int(k["planned_min"] or 0) for k in kids),
        "spent_min": sum(int(k["spent_min"] or 0) for k in kids),
    }


def archived_tasks(conn: sqlite3.Connection, board_id: int) -> list[dict[str, Any]]:
    """Архив доски: свежие сверху."""
    rows = conn.execute(
        "SELECT * FROM tasks WHERE board_id = ? AND archived_at IS NOT NULL ORDER BY archived_at DESC",
        (int(board_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def undo_history(
    conn: sqlite3.Connection, user_id: int, limit: int = 10
) -> list[dict[str, Any]]:
    """Отменяемые шаги пользователя — список для `/undo list`."""
    rows = conn.execute(
        "SELECT * FROM undo WHERE user_id = ? AND undone = 0 ORDER BY id DESC LIMIT ?",
        (int(user_id), int(limit)),
    ).fetchall()
    out = []
    for r in rows:
        snap = _read_snapshot(r["before"])
        out.append(
            {
                "id": int(r["id"]),
                "task_id": int(r["task_id"]),
                "kind": str(r["kind"]),
                "title": str(snap["task"].get("title") or f"задача {r['task_id']}"),
                "created_at": int(r["created_at"]),
            }
        )
    return out


def undo_last(conn: sqlite3.Connection, user_id: int) -> str:
    """Отменяет последнее изменение пользователя: поля задачи и её спутники."""
    row = conn.execute(
        "SELECT * FROM undo WHERE user_id = ? AND undone = 0 ORDER BY id DESC LIMIT 1", (user_id,)
    ).fetchone()
    if row is None:
        raise NotFound("нечего отменять")
    return _undo_row(conn, user_id, dict(row))


def undo_entry(conn: sqlite3.Connection, user_id: int, undo_id: int) -> str:
    """Отменяет конкретный шаг из истории: только свой и только живой."""
    row = conn.execute("SELECT * FROM undo WHERE id = ?", (int(undo_id),)).fetchone()
    if row is None or int(row["user_id"]) != int(user_id):
        raise NotFound("такого шага нет")
    if int(row["undone"]):
        raise BadInput("этот шаг уже отменён")
    return _undo_row(conn, user_id, dict(row))


def _undo_row(conn: sqlite3.Connection, user_id: int, row: dict[str, Any]) -> str:
    """Тело отмены: снимок строки undo в дело."""
    snap = _read_snapshot(row["before"])
    before = snap["task"]
    t = conn.execute("SELECT * FROM tasks WHERE id = ?", (row["task_id"],)).fetchone()
    if row["kind"] == "create":
        if t is not None:
            conn.execute("DELETE FROM tasks WHERE id = ?", (row["task_id"],))
        conn.execute("UPDATE undo SET undone = 1 WHERE id = ?", (row["id"],))
        return f"задача {row['task_id']} удалена"
    if t is None:
        # Задачи больше нет: возвращаем её с тем же заголовком и всеми спутниками.
        cur = conn.execute(
            "INSERT INTO tasks (board_id, column_id, title, notes, priority, assignee_id, created_by, "
            "due_at, blocked_reason, position, created_at, updated_at, closed_at, type_id, theme_id, "
            "archived_at, recurrence, recurrence_next, planned_min, spent_min, accept_by_id) "
            "VALUES ((SELECT board_id FROM columns WHERE id = ?), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?, ?, ?)",
            (
                before["column_id"],
                before["column_id"],
                before.get("title") or f"задача {row['task_id']}",
                before.get("notes"),
                before.get("priority", 1),
                before.get("assignee_id"),
                user_id,
                before.get("due_at"),
                before.get("blocked_reason"),
                before.get("position", 1.0),
                now(),
                now(),
                before.get("closed_at"),
                before.get("type_id"),
                before.get("theme_id"),
                before.get("archived_at"),
                before.get("recurrence"),
                before.get("recurrence_next"),
                before.get("planned_min"),
                before.get("spent_min"),
                before.get("accept_by_id"),
            ),
        )
        task_id = _last_id(cur)
        _restore_children(conn, task_id, snap["children"])
        conn.execute("UPDATE undo SET undone = 1 WHERE id = ?", (row["id"],))
        return f"задача восстановлена как {task_id}"
    conn.execute(
        "UPDATE tasks SET column_id = ?, position = ?, priority = ?, assignee_id = ?, due_at = ?, "
        "blocked_reason = ?, closed_at = ?, title = ?, notes = ?, description = ?, updated_at = ? "
        "WHERE id = ?",
        (
            before["column_id"],
            before["position"],
            before["priority"],
            before["assignee_id"],
            before["due_at"],
            before["blocked_reason"],
            before["closed_at"],
            before.get("title") or t["title"],
            before.get("notes") if before.get("notes") is not None else t["notes"],
            before["description"] if "description" in before else t["description"],
            now(),
            row["task_id"],
        ),
    )
    conn.execute("UPDATE undo SET undone = 1 WHERE id = ?", (row["id"],))
    _event(conn, int(row["task_id"]), user_id, "undo", row["kind"])
    return f"задача {row['task_id']}: отменено {row['kind']}"


# --- ярлыки, заметки, чек-листы, вложения -----------------------------

# Цвет ярлыка выбирается только из этого списка; порядок — от нейтрального к тёмному.
LABEL_COLORS = ("⚪", "🔴", "🟠", "🟡", "🟢", "🔵", "🟣", "⚫")


def add_label(
    conn: sqlite3.Connection, task_id: int, name: str, actor_id: int, *, explicit: bool = False
) -> None:
    """Ярлык на задаче. Неявный рождается при первом использовании, явный — словарём области."""
    _guard_edit(conn, task_id, actor_id)
    name = name.lstrip("#").strip().lower()
    if not name:
        return
    area_id = area_for_board(conn, get_task(conn, task_id)["board_id"])
    row = conn.execute("SELECT id FROM labels WHERE area_id = ? AND name = ?", (area_id, name)).fetchone()
    if row:
        label_id = int(row["id"])
    else:
        cur = conn.execute(
            "INSERT INTO labels (area_id, name, explicit) VALUES (?, ?, ?)",
            (area_id, name, 1 if explicit else 0),
        )
        label_id = _last_id(cur)
    conn.execute("INSERT OR IGNORE INTO task_labels (task_id, label_id) VALUES (?, ?)", (task_id, label_id))
    _event(conn, task_id, actor_id, "label", name)


def remove_label(conn: sqlite3.Connection, task_id: int, name: str, actor_id: int) -> None:
    """Снимает ярлык с задачи; пустой неявный ярлык уходит и из словаря области."""
    t = _guard_edit(conn, task_id, actor_id)
    area_id = area_for_board(conn, int(t["board_id"]))
    row = conn.execute(
        "SELECT id, name, explicit FROM labels WHERE area_id = ? AND name = ?",
        (area_id, name.lstrip("#").strip().lower()),
    ).fetchone()
    if row is None:
        raise NotFound("такого ярлыка в области нет")
    label_id = int(row["id"])
    conn.execute("DELETE FROM task_labels WHERE task_id = ? AND label_id = ?", (task_id, label_id))
    _touch(conn, task_id)
    _event(conn, task_id, actor_id, "label", "- " + str(row["name"]))
    if not int(row["explicit"] or 0):
        _prune_label(conn, label_id)


def _prune_label(conn: sqlite3.Connection, label_id: int) -> None:
    """Ярлик без задач и без явного создания — не остаётся в словаре."""
    if conn.execute("SELECT 1 FROM task_labels WHERE label_id = ?", (label_id,)).fetchone() is None:
        conn.execute("DELETE FROM labels WHERE id = ?", (label_id,))


def list_labels(conn: sqlite3.Connection, area_id: int) -> list[dict[str, Any]]:
    """Словарь ярлыков области: имя, цвет, Usage-счёт, явно создан или нет."""
    rows = conn.execute(
        "SELECT l.id, l.name, l.color, l.explicit, "
        "(SELECT COUNT(*) FROM task_labels tl WHERE tl.label_id = l.id) AS usage "
        "FROM labels l WHERE l.area_id = ? ORDER BY l.name",
        (area_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def create_label(conn: sqlite3.Connection, area_id: int, name: str, actor_id: int) -> dict[str, Any]:
    """Явно созданный ярлык словаря: он переживает пустые задачи."""
    require(conn, actor_id, area_id, "label.manage")
    name = name.lstrip("#").strip().lower()
    if not name:
        raise BadInput("нужно имя ярлыка")
    try:
        cur = conn.execute("INSERT INTO labels (area_id, name, explicit) VALUES (?, ?, 1)", (area_id, name))
    except sqlite3.IntegrityError as exc:
        raise BadInput(f"ярлык «{name}» уже есть") from exc
    return label(conn, _last_id(cur))


def rename_label(conn: sqlite3.Connection, label_id: int, name: str, actor_id: int) -> dict[str, Any]:
    """Переименование ярлыка — право админа, задачи с ним не теряются."""
    row = label(conn, label_id)
    require(conn, actor_id, int(row["area_id"]), "label.manage")
    name = name.lstrip("#").strip().lower()
    if not name:
        raise BadInput("нужно имя ярлыка")
    try:
        conn.execute("UPDATE labels SET name = ?, explicit = 1 WHERE id = ?", (name, label_id))
    except sqlite3.IntegrityError as exc:
        raise BadInput(f"ярлык «{name}» уже есть") from exc
    return label(conn, label_id)


def delete_label(conn: sqlite3.Connection, label_id: int, actor_id: int) -> dict[str, Any]:
    """Ярлык уходит из словаря вместе со связками к задачам."""
    row = label(conn, label_id)
    require(conn, actor_id, int(row["area_id"]), "label.manage")
    _audit(
        conn,
        int(row["area_id"]),
        actor_id,
        "delete",
        "label",
        int(label_id),
        {"name": row["name"], "color": row["color"]},
        None,
    )
    conn.execute("DELETE FROM labels WHERE id = ?", (label_id,))
    return dict(row)


def set_label_color(conn: sqlite3.Connection, label_id: int, color: str, actor_id: int) -> dict[str, Any]:
    """Цвет ярлыка — из фиксированного набора, право админа."""
    row = label(conn, label_id)
    require(conn, actor_id, int(row["area_id"]), "label.manage")
    if color not in LABEL_COLORS:
        raise BadInput("цвет: " + " ".join(LABEL_COLORS))
    conn.execute("UPDATE labels SET color = ? WHERE id = ?", (color, label_id))
    return label(conn, label_id)


def label(conn: sqlite3.Connection, label_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM labels WHERE id = ?", (label_id,)).fetchone()
    if row is None:
        raise NotFound("такого ярлыка нет")
    out = dict(row)
    out["usage"] = int(
        conn.execute("SELECT COUNT(*) FROM task_labels WHERE label_id = ?", (label_id,)).fetchone()[0]
    )
    return out


def labels_of(conn: sqlite3.Connection, task_id: int) -> list[str]:
    return [
        r["name"]
        for r in conn.execute(
            "SELECT l.name FROM labels l JOIN task_labels tl ON tl.label_id = l.id "
            "WHERE tl.task_id = ? ORDER BY l.name",
            (task_id,),
        )
    ]


def add_note(conn: sqlite3.Connection, task_id: int, actor_id: int, body: str) -> dict[str, Any]:
    """Заметка к задаче: право на комментарий."""
    body = (body or "").strip()
    if not body:
        raise BadInput("пустая заметка")
    task = get_task(conn, task_id)
    require(conn, actor_id, area_for_board(conn, int(task["board_id"])), "task.comment")
    cur = conn.execute(
        "INSERT INTO comments (task_id, author_id, body, created_at) VALUES (?, ?, ?, ?)",
        (task_id, actor_id, body, now()),
    )
    _touch(conn, task_id)
    _event(conn, task_id, actor_id, "note", body[:80])
    return dict(conn.execute("SELECT * FROM comments WHERE id = ?", (_last_id(cur),)).fetchone())


def delete_note(conn: sqlite3.Connection, note_id: int, actor_id: int) -> dict[str, Any]:
    """Своя заметка — участнику и выше, чужая — руководителю и выше."""
    row = conn.execute("SELECT * FROM comments WHERE id = ?", (note_id,)).fetchone()
    if row is None:
        raise NotFound("такой заметки нет")
    task = get_task(conn, int(row["task_id"]))
    action = "note.delete.own" if int(row["author_id"]) == int(actor_id) else "note.delete.any"
    require(conn, actor_id, area_for_board(conn, int(task["board_id"])), action)
    conn.execute("DELETE FROM comments WHERE id = ?", (note_id,))
    _touch(conn, int(row["task_id"]))
    _event(conn, int(row["task_id"]), actor_id, "note", "− " + str(row["body"])[:80])
    return dict(row)


def note(conn: sqlite3.Connection, note_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM comments WHERE id = ?", (note_id,)).fetchone()
    if row is None:
        raise NotFound("такой заметки нет")
    return dict(row)


def notes_of(conn: sqlite3.Connection, task_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT c.*, u.username FROM comments c JOIN users u ON u.tg_user_id = c.author_id "
        "WHERE c.task_id = ? ORDER BY c.id",
        (task_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def add_attachment(
    conn: sqlite3.Connection,
    task_id: int,
    actor_id: int,
    file_id: str,
    kind: str,
    caption: str | None = None,
    local_path: str | None = None,
    ocr_text: str | None = None,
) -> dict[str, Any]:
    require(conn, actor_id, area_for_board(conn, get_task(conn, task_id)["board_id"]), "task.attach")
    cur = conn.execute(
        "INSERT INTO attachments "
        "(task_id, file_id, kind, caption, created_by, created_at, local_path, ocr_text) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (task_id, file_id, kind, caption, actor_id, now(), local_path, ocr_text),
    )
    _event(conn, task_id, actor_id, "attach", kind)
    return dict(conn.execute("SELECT * FROM attachments WHERE id = ?", (int(cur.lastrowid),)).fetchone())


def get_attachment(conn: sqlite3.Connection, attachment_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM attachments WHERE id = ?", (int(attachment_id),)).fetchone()
    if row is None:
        raise NotFound("вложение не найдено")
    return dict(row)


def set_ocr_text(
    conn: sqlite3.Connection, attachment_id: int, actor_id: int, text: str
) -> dict[str, Any]:
    row = get_attachment(conn, int(attachment_id))
    task = get_task(conn, int(row["task_id"]))
    require(conn, actor_id, area_for_board(conn, int(task["board_id"])), "task.attach")
    conn.execute("UPDATE attachments SET ocr_text = ? WHERE id = ?", (text, int(row["id"])))
    return dict(conn.execute("SELECT * FROM attachments WHERE id = ?", (int(row["id"]),)).fetchone())


def attachments_of(conn: sqlite3.Connection, task_id: int) -> list[dict[str, Any]]:
    return [
        dict(r) for r in conn.execute("SELECT * FROM attachments WHERE task_id = ? ORDER BY id", (task_id,))
    ]


def _guard_check(conn: sqlite3.Connection, task_id: int, actor_id: int | None) -> None:
    """Чек-лист живёт правами задачи: кто может править задачу, тот правит и пункты."""
    if actor_id is not None:
        _guard_edit(conn, task_id, actor_id)


def add_check(
    conn: sqlite3.Connection, task_id: int, text: str, actor_id: int | None = None
) -> dict[str, Any]:
    _guard_check(conn, task_id, actor_id)
    last = conn.execute("SELECT MAX(position) FROM checks WHERE task_id = ?", (task_id,)).fetchone()[0]
    cur = conn.execute(
        "INSERT INTO checks (task_id, text, position, created_by) VALUES (?, ?, ?, ?)",
        (task_id, text.strip(), int(last or 0) + 1, actor_id),
    )
    _touch(conn, task_id)
    return dict(conn.execute("SELECT * FROM checks WHERE id = ?", (_last_id(cur),)).fetchone())


def toggle_check(
    conn: sqlite3.Connection, task_id: int, index: int, actor_id: int | None = None
) -> dict[str, Any]:
    _guard_check(conn, task_id, actor_id)
    rows = conn.execute("SELECT * FROM checks WHERE task_id = ? ORDER BY position", (task_id,)).fetchall()
    if not 1 <= index <= len(rows):
        raise NotFound(f"в чек-листе {len(rows)} пунктов")
    row = rows[index - 1]
    conn.execute("UPDATE checks SET done = ? WHERE id = ?", (0 if row["done"] else 1, row["id"]))
    _touch(conn, task_id)
    return dict(conn.execute("SELECT * FROM checks WHERE id = ?", (row["id"],)).fetchone())


def delete_check(
    conn: sqlite3.Connection, task_id: int, index: int, actor_id: int | None = None
) -> dict[str, Any]:
    """Снимает пункт чек-листа. Своим считает тот, кто его добавил."""
    _guard_check(conn, task_id, actor_id)
    rows = conn.execute("SELECT * FROM checks WHERE task_id = ? ORDER BY position", (task_id,)).fetchall()
    if not 1 <= index <= len(rows):
        raise NotFound(f"в чек-листе {len(rows)} пунктов")
    row = dict(rows[index - 1])
    if actor_id is not None and row["created_by"] is not None and int(row["created_by"]) != int(actor_id):
        require(conn, actor_id, area_for_board(conn, get_task(conn, task_id)["board_id"]), "note.delete.any")
    conn.execute("DELETE FROM checks WHERE id = ?", (int(row["id"]),))
    _touch(conn, task_id)
    _event(conn, task_id, actor_id, "check", "− " + str(row["text"]))
    return row


def checks_of(conn: sqlite3.Connection, task_id: int) -> list[dict[str, Any]]:
    return [
        dict(r) for r in conn.execute("SELECT * FROM checks WHERE task_id = ? ORDER BY position", (task_id,))
    ]


# --- темы, помощники и шаблон задачи ---------------------------------

CHANNELS = ("почта", "telegram", "встреча", "документ", "комментарий в задаче")


def create_theme(
    conn: sqlite3.Connection, *, area_id: int, actor_id: int, title: str, notes: str | None = None
) -> dict[str, Any]:
    """Тема — связка задач. Её выбирают в шаблоне задачи."""
    require(conn, actor_id, area_id, "task.create")
    title = (title or "").strip()
    if not title:
        raise BadInput("нужно название темы")
    try:
        cur = conn.execute(
            "INSERT INTO themes (area_id, title, notes, creator_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (area_id, title, notes, actor_id, now()),
        )
    except sqlite3.IntegrityError as exc:
        raise BadInput(f"тема «{title}» уже есть") from exc
    return theme(conn, _last_id(cur))


def theme(conn: sqlite3.Connection, theme_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM themes WHERE id = ?", (theme_id,)).fetchone()
    if row is None:
        raise NotFound("нет такой темы")
    out = dict(row)
    out["open"], out["closed"] = theme_counts(conn, theme_id)
    return out


def theme_counts(conn: sqlite3.Connection, theme_id: int) -> tuple[int, int]:
    row = conn.execute(
        "SELECT SUM(closed_at IS NULL AND archived_at IS NULL), SUM(closed_at IS NOT NULL) "
        "FROM tasks WHERE theme_id = ?",
        (theme_id,),
    ).fetchone()
    return int(row[0] or 0), int(row[1] or 0)


def list_themes(conn: sqlite3.Connection, area_id: int, status: str | None = "open") -> list[dict[str, Any]]:
    if status is None:
        rows = conn.execute(
            "SELECT * FROM themes WHERE area_id = ? ORDER BY created_at", (area_id,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM themes WHERE area_id = ? AND status = ? ORDER BY created_at", (area_id, status)
        ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["open"], item["closed"] = theme_counts(conn, int(item["id"]))
        out.append(item)
    return out


def set_task_theme(
    conn: sqlite3.Connection, task_id: int, actor_id: int, theme_id: int | None
) -> dict[str, Any]:
    task = _guard_edit(conn, task_id, actor_id)
    if theme_id is not None:
        area_id = area_for_board(conn, int(task["board_id"]))
        found = conn.execute(
            "SELECT id FROM themes WHERE id = ? AND area_id = ?", (theme_id, area_id)
        ).fetchone()
        if found is None:
            raise BadInput("тема из другой области")
    _undo(conn, actor_id, task, "theme")
    conn.execute("UPDATE tasks SET theme_id = ?, updated_at = ? WHERE id = ?", (theme_id, now(), task_id))
    _touch(conn, task_id)
    name = "" if theme_id is None else str(theme(conn, int(theme_id))["title"])
    _event(conn, task_id, actor_id, "theme", name)
    return get_task(conn, task_id)


def close_theme(conn: sqlite3.Connection, theme_id: int, actor_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM themes WHERE id = ?", (theme_id,)).fetchone()
    if row is None:
        raise NotFound("нет такой темы")
    require(conn, actor_id, int(row["area_id"]), "wip.set")
    conn.execute(
        "UPDATE themes SET status = 'closed', closed_at = ?, asked_at = NULL WHERE id = ?", (now(), theme_id)
    )
    return theme(conn, theme_id)


def reopen_theme(conn: sqlite3.Connection, theme_id: int, actor_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM themes WHERE id = ?", (theme_id,)).fetchone()
    if row is None:
        raise NotFound("нет такой темы")
    require(conn, actor_id, int(row["area_id"]), "wip.set")
    conn.execute(
        "UPDATE themes SET status = 'open', closed_at = NULL, asked_at = NULL WHERE id = ?", (theme_id,)
    )
    return theme(conn, theme_id)


def set_theme_due(
    conn: sqlite3.Connection, theme_id: int, actor_id: int, due_at: int | None
) -> dict[str, Any]:
    """Веха: срок темы; «нет» снимает дату."""
    row = conn.execute("SELECT * FROM themes WHERE id = ?", (theme_id,)).fetchone()
    if row is None:
        raise NotFound("нет такой темы")
    if int(row["creator_id"]) != int(actor_id):
        require(conn, actor_id, int(row["area_id"]), "theme.delete")
    conn.execute("UPDATE themes SET due_at = ? WHERE id = ?", (due_at, int(theme_id)))
    return theme(conn, theme_id)


def delete_theme(conn: sqlite3.Connection, theme_id: int, actor_id: int) -> dict[str, Any]:
    """Тема уходит из словаря, только если в ней нет задач: с задачами — closed."""
    row = conn.execute("SELECT * FROM themes WHERE id = ?", (theme_id,)).fetchone()
    if row is None:
        raise NotFound("нет такой темы")
    used = int(conn.execute("SELECT COUNT(*) FROM tasks WHERE theme_id = ?", (theme_id,)).fetchone()[0])
    if used:
        raise BadInput("в теме есть задачи: сначала перенесите их или закройте тему")
    if int(row["creator_id"]) != int(actor_id):
        require(conn, actor_id, int(row["area_id"]), "theme.delete")
    _audit(
        conn,
        int(row["area_id"]),
        actor_id,
        "delete",
        "theme",
        int(theme_id),
        {"title": row["title"]},
        None,
    )
    conn.execute("DELETE FROM themes WHERE id = ?", (int(theme_id),))
    return dict(row)


def themes_finished(conn: sqlite3.Connection, cooldown: int = 7 * 86400) -> list[dict[str, Any]]:
    """Открытые темы, где все задачи закрыты: бот должен спросить, что с ними делать.

    Спрошенную тему вспоминаем не раньше, чем через неделю после вопроса.
    """
    rows = conn.execute(
        "SELECT * FROM themes WHERE status = 'open' "
        "AND (asked_at IS NULL OR asked_at <= ?) "
        "AND EXISTS (SELECT 1 FROM tasks WHERE theme_id = themes.id) "
        "AND NOT EXISTS (SELECT 1 FROM tasks WHERE theme_id = themes.id AND closed_at IS NULL "
        "AND archived_at IS NULL) "
        "ORDER BY id",
        (now() - cooldown,),
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["open"], item["closed"] = theme_counts(conn, int(item["id"]))
        out.append(item)
    return out


def mark_theme_asked(conn: sqlite3.Connection, theme_id: int) -> None:
    conn.execute("UPDATE themes SET asked_at = ? WHERE id = ?", (now(), theme_id))


def watchers_of(conn: sqlite3.Connection, task_id: int) -> list[int]:
    rows = conn.execute("SELECT user_id FROM watchers WHERE task_id = ?", (task_id,)).fetchall()
    return [int(r["user_id"]) for r in rows]


def set_watch(conn: sqlite3.Connection, task_id: int, user_id: int, on: bool) -> bool:
    get_task(conn, task_id)
    if on:
        conn.execute(
            "INSERT OR IGNORE INTO watchers (task_id, user_id, added_at) VALUES (?, ?, ?)",
            (task_id, user_id, now()),
        )
    else:
        conn.execute("DELETE FROM watchers WHERE task_id = ? AND user_id = ?", (task_id, user_id))
    return on


def toggle_watch(conn: sqlite3.Connection, task_id: int, user_id: int) -> bool:
    """Кнопка «🔔 следить»: подписываешься на закрытие и комментарии задачи."""
    watching = conn.execute(
        "SELECT 1 FROM watchers WHERE task_id = ? AND user_id = ?", (task_id, user_id)
    ).fetchone()
    return set_watch(conn, task_id, user_id, watching is None)


def set_title(
    conn: sqlite3.Connection, task_id: int, actor_id: int, text: str
) -> dict[str, Any]:
    """Переименование задачи: та же защита прав и путь для /undo."""
    clean = (text or "").strip()
    if not clean or len(clean) > 200:
        raise BadInput("заголовок: от 1 до 200 символов")
    task = _guard_edit(conn, task_id, actor_id)
    _undo(conn, actor_id, task, "title")
    conn.execute("UPDATE tasks SET title = ?, updated_at = ? WHERE id = ?", (clean, now(), task_id))
    _touch(conn, task_id)
    _event(conn, task_id, actor_id, "title", clean[:80])
    return get_task(conn, task_id)


def set_description(
    conn: sqlite3.Connection, task_id: int, actor_id: int, text: str | None
) -> dict[str, Any]:
    task = _guard_edit(conn, task_id, actor_id)
    _undo(conn, actor_id, task, "description")
    conn.execute("UPDATE tasks SET description = ?, updated_at = ? WHERE id = ?", (text, now(), task_id))
    _touch(conn, task_id)
    _event(conn, task_id, actor_id, "description", (text or "")[:80])
    return get_task(conn, task_id)


def set_result_channel(
    conn: sqlite3.Connection, task_id: int, actor_id: int, channel: str | None
) -> dict[str, Any]:
    task = _guard_edit(conn, task_id, actor_id)
    _undo(conn, actor_id, task, "channel")
    conn.execute(
        "UPDATE tasks SET result_channel = ?, updated_at = ? WHERE id = ?", (channel, now(), task_id)
    )
    _touch(conn, task_id)
    _event(conn, task_id, actor_id, "channel", channel or "")
    return get_task(conn, task_id)


def helpers_of(conn: sqlite3.Connection, task_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT u.* FROM task_helpers h JOIN users u ON u.tg_user_id = h.user_id WHERE h.task_id = ? "
        "ORDER BY h.added_at",
        (task_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def add_helper(conn: sqlite3.Connection, task_id: int, actor_id: int, user_id: int) -> dict[str, Any]:
    """Помощник — из состава области; он не ответственный, но его видно на карточке."""
    task = _guard_edit(conn, task_id, actor_id)
    area_id = area_for_board(conn, int(task["board_id"]))
    if role_of(conn, user_id, area_id) is None:
        raise BadInput("человека нет в составе области")
    if int(task["assignee_id"] or 0) == int(user_id):
        raise BadInput("это и так ответственный")
    conn.execute(
        "INSERT OR IGNORE INTO task_helpers (task_id, user_id, added_by, added_at) VALUES (?, ?, ?, ?)",
        (task_id, user_id, actor_id, now()),
    )
    _touch(conn, task_id)
    _event(conn, task_id, actor_id, "helper", display_name(conn, user_id))
    return get_task(conn, task_id)


def remove_helper(conn: sqlite3.Connection, task_id: int, actor_id: int, user_id: int) -> dict[str, Any]:
    _guard_edit(conn, task_id, actor_id)
    conn.execute("DELETE FROM task_helpers WHERE task_id = ? AND user_id = ?", (task_id, user_id))
    _touch(conn, task_id)
    _event(conn, task_id, actor_id, "helper", "− " + display_name(conn, user_id))
    return get_task(conn, task_id)


# --- участники задачи --------------------------------------------------

PARTICIPANT_ROLES = ("executor", "helper", "watcher", "requester")


def participants_of(
    conn: sqlite3.Connection, task_id: int, *, include_removed: bool = False
) -> list[dict[str, Any]]:
    """Живые участники задачи; история (removed_at) видна только по просьбе."""
    sql = "SELECT * FROM task_participants WHERE task_id = ?"
    if not include_removed:
        sql += " AND removed_at IS NULL"
    rows = conn.execute(sql + " ORDER BY added_at, user_id", (task_id,)).fetchall()
    return [dict(r) for r in rows]


def add_participant(
    conn: sqlite3.Connection, task_id: int, actor_id: int, user_id: int, role: str = "watcher"
) -> dict[str, Any]:
    """Добавить наблюдателя/заказчика; человек должен быть в составе области."""
    task = _guard_edit(conn, task_id, actor_id)
    if role not in PARTICIPANT_ROLES:
        raise BadInput("роли участников: исполнитель, помощник, наблюдатель, заказчик")
    area_id = area_for_board(conn, int(task["board_id"]))
    if role_of(conn, user_id, area_id) is None:
        raise BadInput("человека нет в составе области")
    if int(task["assignee_id"] or 0) == int(user_id) and role != "executor":
        raise BadInput("это и есть исполнитель задачи")
    row = conn.execute(
        "SELECT removed_at FROM task_participants WHERE task_id = ? AND user_id = ?",
        (task_id, user_id),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO task_participants (task_id, user_id, role, added_by, added_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (task_id, int(user_id), role, actor_id, now()),
        )
    elif row["removed_at"] is not None:
        conn.execute(
            "UPDATE task_participants SET role = ?, removed_at = NULL, notified = 0 "
            "WHERE task_id = ? AND user_id = ?",
            (role, task_id, int(user_id)),
        )
    else:
        raise BadInput("человек уже в списке участников")
    _touch(conn, task_id)
    _event(conn, task_id, actor_id, "participant", f"{role} {display_name(conn, user_id)}")
    return get_task(conn, task_id)


def remove_participant(conn: sqlite3.Connection, task_id: int, actor_id: int, user_id: int) -> dict[str, Any]:
    """Снять участника: человек уходит сам, или его снимает тот, кто может править задачу."""
    task = get_task(conn, task_id)
    if int(actor_id) != int(user_id):
        _guard_edit(conn, task_id, actor_id)
    row = conn.execute(
        "SELECT removed_at FROM task_participants WHERE task_id = ? AND user_id = ?",
        (task_id, int(user_id)),
    ).fetchone()
    if row is None or row["removed_at"] is not None:
        raise NotFound("этого человека нет в списке участников")
    conn.execute(
        "UPDATE task_participants SET removed_at = ? WHERE task_id = ? AND user_id = ?",
        (now(), task_id, int(user_id)),
    )
    _touch(conn, task_id)
    _event(conn, task_id, actor_id, "participant", "− " + display_name(conn, user_id))
    return task


def link_tasks(conn: sqlite3.Connection, task_id: int, other_id: int, actor_id: int, direction: str) -> None:
    """direction = 'blocks': задача блокирует other_id; 'blocked_by': задача ждёт other_id."""
    if int(task_id) == int(other_id):
        raise BadInput("задача не может ждать саму себя")
    task = _guard_edit(conn, task_id, actor_id)
    _guard_edit(conn, other_id, actor_id)
    left, right = (int(other_id), int(task_id)) if direction == "blocks" else (int(task_id), int(other_id))
    try:
        conn.execute("INSERT INTO links (task_id, depends_on) VALUES (?, ?)", (left, right))
    except sqlite3.IntegrityError as exc:
        raise BadInput("такая связь уже есть") from exc
    _undo(conn, actor_id, task, "link")
    _touch(conn, task_id)
    _event(conn, task_id, actor_id, "link", f"{direction} #{other_id}")


def create_from_template(
    conn: sqlite3.Connection,
    *,
    board_id: int,
    actor_id: int,
    title: str,
    description: str | None = None,
    notes: str | None = None,
    priority: int = 1,
    assignee_id: int | None = None,
    due_at: int | None = None,
    result_channel: str | None = None,
    theme_id: int | None = None,
    helpers: tuple[int, ...] = (),
    blocks: tuple[int, ...] = (),
    blocked_by: tuple[int, ...] = (),
    column_ref: str | None = None,
) -> dict[str, Any]:
    """Шаблон: название, описание, ответственный, срок, канал результата, тема, помощники, связи."""
    task = create_task(
        conn,
        board_id=board_id,
        actor_id=actor_id,
        title=title,
        notes=notes,
        priority=priority,
        assignee_id=assignee_id,
        due_at=due_at,
        column_ref=column_ref,
    )
    task_id = int(task["id"])
    if description:
        task = set_description(conn, task_id, actor_id, description)
    if result_channel:
        task = set_result_channel(conn, task_id, actor_id, result_channel)
    if theme_id is not None:
        task = set_task_theme(conn, task_id, actor_id, theme_id)
    for user_id in helpers:
        task = add_helper(conn, task_id, actor_id, int(user_id))
    for other in blocks:
        link_tasks(conn, task_id, int(other), actor_id, "blocks")
    for other in blocked_by:
        link_tasks(conn, task_id, int(other), actor_id, "blocked_by")
    return task


# --- выборки: очередь, поиск, просрочка, дайджест ---------------------


def column_tasks(
    conn: sqlite3.Connection,
    column_id: int,
    *,
    only_open: bool = True,
    include_archived: bool = False,
    include_subtasks: bool = False,
) -> list[dict[str, Any]]:
    alive = " AND archived_at IS NULL" if not include_archived else ""
    top = "" if include_subtasks else " AND parent_id IS NULL"
    if only_open:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE column_id = ? AND closed_at IS NULL"
            + alive
            + top
            + " ORDER BY position, id",
            (column_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE column_id = ?" + alive + top + " ORDER BY position, id",
            (column_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def board_tasks(
    conn: sqlite3.Connection,
    board_id: int,
    *,
    only_open: bool = True,
    include_archived: bool = False,
    include_subtasks: bool = False,
) -> list[dict[str, Any]]:
    alive = " AND archived_at IS NULL" if not include_archived else ""
    top = "" if include_subtasks else " AND parent_id IS NULL"
    if only_open:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE board_id = ? AND closed_at IS NULL"
            + alive
            + top
            + " ORDER BY id",
            (board_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE board_id = ?" + alive + top + " ORDER BY id",
            (board_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def next_task(conn: sqlite3.Connection, board_id: int, user_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT t.* FROM tasks t JOIN columns c ON c.id = t.column_id "
        "WHERE t.board_id = ? AND t.closed_at IS NULL AND t.archived_at IS NULL AND t.parent_id IS NULL "
        "AND c.kind IN ('backlog','queue') "
        "AND (t.assignee_id IS NULL OR t.assignee_id = ?) "
        "ORDER BY (t.assignee_id IS NOT NULL) DESC, t.priority DESC, "
        "(t.due_at IS NULL), t.due_at, t.position LIMIT 1",
        (board_id, user_id),
    ).fetchone()
    return dict(row) if row else None


def mine(conn: sqlite3.Connection, user_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT t.*, c.name AS column_name, c.kind AS column_kind "
        "FROM tasks t JOIN columns c ON c.id = t.column_id "
        "WHERE t.assignee_id = ? AND t.closed_at IS NULL AND t.archived_at IS NULL AND t.parent_id IS NULL "
        "ORDER BY t.priority DESC, (t.due_at IS NULL), t.due_at",
        (user_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def open_assignees(conn: sqlite3.Connection, area_id: int) -> list[int]:
    """Люди с открытыми задачами в области — для запроса статуса по всем."""
    rows = conn.execute(
        "SELECT DISTINCT t.assignee_id FROM tasks t JOIN boards b ON b.id = t.board_id "
        "WHERE b.area_id = ? AND t.assignee_id IS NOT NULL AND t.closed_at IS NULL "
        "AND t.archived_at IS NULL",
        (int(area_id),),
    ).fetchall()
    return [int(r[0]) for r in rows]


def open_tasks_by(conn: sqlite3.Connection, area_id: int, user_id: int) -> list[dict[str, Any]]:
    """Открытые задачи человека в области — для запроса статуса у исполнителя."""
    rows = conn.execute(
        "SELECT t.id, t.title, t.priority, t.due_at, c.name AS column_name FROM tasks t "
        "JOIN columns c ON c.id = t.column_id JOIN boards b ON b.id = t.board_id "
        "WHERE b.area_id = ? AND t.assignee_id = ? AND t.closed_at IS NULL AND t.archived_at IS NULL "
        "AND t.parent_id IS NULL "
        "ORDER BY t.priority DESC, (t.due_at IS NULL), t.due_at",
        (int(area_id), int(user_id)),
    ).fetchall()
    return [dict(r) for r in rows]


def search(conn: sqlite3.Connection, board_id: int, text: str) -> list[dict[str, Any]]:
    like = f"%{text.strip().lower()}%"
    rows = conn.execute(
        "SELECT DISTINCT t.*, c.name AS column_name FROM tasks t JOIN columns c ON c.id = t.column_id "
        "LEFT JOIN comments m ON m.task_id = t.id LEFT JOIN labels l ON l.id IN "
        "(SELECT label_id FROM task_labels WHERE task_id = t.id) "
        "WHERE t.board_id = ? AND t.archived_at IS NULL "
        "AND (lower(t.title) LIKE ? OR lower(COALESCE(t.notes,'')) LIKE ? "
        "OR lower(m.body) LIKE ? OR lower(l.name) LIKE ?) ORDER BY t.id DESC LIMIT 30",
        (board_id, like, like, like, like),
    ).fetchall()
    return [dict(r) for r in rows]


def stale_tasks(
    conn: sqlite3.Connection, board_id: int, days: float, ts: int | None = None
) -> list[dict[str, Any]]:
    ts = ts or now()
    rows = conn.execute(
        "SELECT t.*, c.name AS column_name, c.wip_limit FROM tasks t JOIN columns c ON c.id = t.column_id "
        "WHERE t.board_id = ? AND t.closed_at IS NULL AND t.archived_at IS NULL AND t.parent_id IS NULL "
        "AND c.kind != 'done'",
        (board_id,),
    ).fetchall()
    out = []
    for r in rows:
        age = (ts - int(r["updated_at"])) / 86400.0
        if age >= days:
            d = dict(r)
            d["age_days"] = round(age, 1)
            out.append(d)
    return sorted(out, key=lambda d: -d["age_days"])


STALE_DAYS = 5.0


def stale_alerts(
    conn: sqlite3.Connection, days: float = STALE_DAYS, ts: int | None = None
) -> list[dict[str, Any]]:
    """Задачи, лежащие без движения days в «В работе»/«Ревью»: ещё не сообщали о них."""
    ts = ts or now()
    rows = conn.execute(
        "SELECT t.*, c.name AS column_name, b.name AS board_name, b.area_id "
        "FROM tasks t JOIN columns c ON c.id = t.column_id JOIN boards b ON b.id = t.board_id "
        "WHERE c.kind IN ('doing','review') AND t.closed_at IS NULL AND t.archived_at IS NULL "
        "AND t.parent_id IS NULL AND b.archived_at IS NULL AND t.updated_at < ? "
        "AND NOT EXISTS (SELECT 1 FROM reminders r WHERE r.task_id = t.id AND r.kind = 'stale') "
        "ORDER BY t.updated_at",
        (ts - int(days * 86400),),
    )
    out = []
    for r in rows:
        d = dict(r)
        d["age_days"] = round((ts - int(r["updated_at"])) / 86400.0, 1)
        out.append(d)
    return out


def long_blocked(
    conn: sqlite3.Connection, days: float = STALE_DAYS, ts: int | None = None
) -> list[dict[str, Any]]:
    """Задачи на блоке дольше days, у которых не спрашивали «причина ещё актуальна?»."""
    ts = ts or now()
    rows = conn.execute(
        "SELECT t.*, b.name AS board_name "
        "FROM tasks t JOIN columns c ON c.id = t.column_id JOIN boards b ON b.id = t.board_id "
        "WHERE c.kind = 'blocked' AND t.closed_at IS NULL AND t.archived_at IS NULL "
        "AND t.parent_id IS NULL AND b.archived_at IS NULL AND t.updated_at < ? "
        "AND NOT EXISTS (SELECT 1 FROM reminders r WHERE r.task_id = t.id AND r.kind = 'blockedask') "
        "ORDER BY t.updated_at",
        (ts - int(days * 86400),),
    )
    out = []
    for r in rows:
        d = dict(r)
        d["age_days"] = round((ts - int(r["updated_at"])) / 86400.0, 1)
        out.append(d)
    return out


def export_rows(conn: sqlite3.Connection, board_id: int) -> list[dict[str, Any]]:
    out = []
    for t in board_tasks(conn, board_id, only_open=False, include_archived=True, include_subtasks=True):
        d = dict(t)
        d["column"] = column(conn, int(t["column_id"]))["name"]
        d["assignee"] = display_name(conn, t["assignee_id"])
        d["labels"] = ",".join(labels_of(conn, int(t["id"])))
        d["priority"] = PRIO_LABEL[int(t["priority"])]
        d["parent"] = t["parent_id"] or ""
        out.append(d)
    return out


def export_xlsx(conn: sqlite3.Connection, board_id: int, tz: str) -> bytes:
    """Борд листом Excel: лист «Задачи» и лист «Сводка» (колонки, люди, план/факт)."""
    from datetime import datetime

    from openpyxl import Workbook
    from openpyxl.styles import Font

    zone = ZoneInfo(tz)

    def dt(ts: object) -> str:
        return datetime.fromtimestamp(int(ts), zone).strftime("%d.%m.%Y %H:%M") if ts else ""

    wb = Workbook()
    sheet = wb.active
    sheet.title = "Задачи"
    header = [
        "№", "Задача", "Колонка", "Приоритет", "Исполнитель", "Тип", "Тема",
        "Ярлыки", "Срок", "Оценка, мин", "Потрачено, мин", "Создана", "Закрыта", "Архив", "Родитель",
    ]
    sheet.append(header)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for t in board_tasks(conn, board_id, only_open=False, include_archived=True, include_subtasks=True):
        theme_row = (
            conn.execute("SELECT title FROM themes WHERE id = ?", (t["theme_id"],)).fetchone()
            if t["theme_id"] is not None
            else None
        )
        sheet.append([
            int(t["id"]),
            str(t["title"]),
            column(conn, int(t["column_id"]))["name"],
            PRIO_LABEL[int(t["priority"] or 1)],
            display_name(conn, t["assignee_id"]),
            type_of(conn, int(t["id"])) or "",
            str(theme_row["title"]) if theme_row else "",
            ", ".join(labels_of(conn, int(t["id"]))),
            dt(t["due_at"]),
            int(t["planned_min"] or 0),
            int(t["spent_min"] or 0),
            dt(t["created_at"]),
            dt(t["closed_at"]),
            "да" if t["archived_at"] is not None else "",
            int(t["parent_id"]) if t["parent_id"] is not None else "",
        ])
    widths = (5, 46, 12, 10, 16, 10, 16, 18, 17, 12, 14, 17, 17, 7, 10)
    for col, width in zip("ABCDEFGHIJKLMNO", widths, strict=True):
        sheet.column_dimensions[col].width = width

    open_tasks = board_tasks(conn, board_id)
    summary = wb.create_sheet("Сводка")
    bold = Font(bold=True)

    def section(title: str) -> None:
        summary.append([])
        summary.cell(row=summary.max_row + 1, column=1, value=title).font = bold

    board_row = conn.execute("SELECT name FROM boards WHERE id = ?", (board_id,)).fetchone()
    summary.cell(row=1, column=1, value=f"Сводка борда: {board_row['name'] if board_row else ''}").font = bold
    section("По колонкам")
    for c in columns_of(conn, board_id):
        summary.append([c["name"], active_count(conn, int(c["id"]))])
    section("По людям (открытые)")
    per_person: dict[str, int] = {}
    for t in open_tasks:
        if t["assignee_id"] is not None:
            person = display_name(conn, t["assignee_id"])
            per_person[person] = per_person.get(person, 0) + 1
    for person, n in sorted(per_person.items(), key=lambda kv: -kv[1]):
        summary.append([person, n])
    ts = now()
    late = [t for t in open_tasks if t["due_at"] is not None and int(t["due_at"]) < ts]
    blocked = [t for t in open_tasks if column(conn, int(t["column_id"]))["kind"] == "blocked"]
    all_tasks = board_tasks(conn, board_id, only_open=False)
    planned = sum(int(t["planned_min"] or 0) for t in all_tasks)
    spent = sum(int(t["spent_min"] or 0) for t in all_tasks)
    closed = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE board_id = ? AND closed_at IS NOT NULL", (board_id,)
    ).fetchone()[0]
    section("Итоги")
    summary.append(["открытых", len(open_tasks)])
    summary.append(["просроченных", len(late)])
    summary.append(["в блоке", len(blocked)])
    summary.append(["закрыто всего", closed])
    summary.append(["оценка, мин", planned])
    summary.append(["потрачено, мин", spent])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def ics_export(conn: sqlite3.Connection, board_id: int, tz: str) -> bytes:
    """Календарь .ics: сроки открытых задач (VTODO) и вехи тем области (VEVENT)."""
    from datetime import UTC, datetime, timedelta

    def esc(text: str) -> str:
        return re.sub(r"([,;\\])", r"\\\1", str(text)).replace("\n", "\\n")

    def fold(line: str) -> list[str]:
        # RFC 5545: строка не длиннее 75 октетов, перенос — продолжением с пробела
        if len(line.encode("utf-8")) <= 73:
            return [line]
        parts, cur = [], ""
        for ch in line:
            if len((cur + ch).encode("utf-8")) > 73:
                parts.append(cur)
                cur = " " + ch
            else:
                cur += ch
        parts.append(cur)
        return parts

    board_row = conn.execute("SELECT name FROM boards WHERE id = ?", (board_id,)).fetchone()
    name = str(board_row["name"]) if board_row else "board"
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//tgkanban//RU",
        "CALSCALE:GREGORIAN",
        f"X-WR-CALNAME:{esc(name)}",
    ]
    for t in board_tasks(conn, board_id, include_subtasks=True):
        if t["due_at"] is None:
            continue
        due = datetime.fromtimestamp(int(t["due_at"]), UTC)
        summary = esc(f"#{int(t['id'])} {t['title']}")
        lines += [
            "BEGIN:VTODO",
            f"UID:tgkanban-task-{int(t['id'])}@tgkanban",
            f"DTSTAMP:{stamp}",
            f"DUE:{due.strftime('%Y%m%dT%H%M%SZ')}",
            f"SUMMARY:{summary}",
            "STATUS:NEEDS-ACTION",
            "END:VTODO",
        ]
    area_id = area_for_board(conn, board_id)
    for th in conn.execute(
        "SELECT id, title, due_at FROM themes WHERE area_id = ? AND due_at IS NOT NULL "
        "AND closed_at IS NULL ORDER BY due_at",
        (area_id,),
    ):
        day = datetime.fromtimestamp(int(th["due_at"]), ZoneInfo(tz)).date()
        milestone = esc(f"веха: {th['title']}")
        lines += [
            "BEGIN:VEVENT",
            f"UID:tgkanban-theme-{int(th['id'])}@tgkanban",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{day.strftime('%Y%m%d')}",
            f"DTEND;VALUE=DATE:{(day + timedelta(days=1)).strftime('%Y%m%d')}",
            f"SUMMARY:{milestone}",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    folded: list[str] = []
    for line in lines:
        folded.extend(fold(line))
    return ("\r\n".join(folded) + "\r\n").encode("utf-8")


def history(conn: sqlite3.Connection, task_id: int, limit: int = 20) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT e.*, u.username FROM events e JOIN users u ON u.tg_user_id = e.actor_id "
        "WHERE e.task_id = ? ORDER BY e.id DESC LIMIT ?",
        (task_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def blockers_of(conn: sqlite3.Connection, task_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT t.id, t.title, t.closed_at, c.name AS column_name, l.lag_days FROM links l "
        "JOIN tasks t ON t.id = l.depends_on JOIN columns c ON c.id = t.column_id WHERE l.task_id = ?",
        (task_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def dependents_of(conn: sqlite3.Connection, task_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT t.id, t.title, l.lag_days FROM links l JOIN tasks t ON t.id = l.task_id "
        "WHERE l.depends_on = ?",
        (task_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def digest(conn: sqlite3.Connection, board_id: int, ts: int | None = None) -> dict[str, Any]:
    ts = ts or now()
    counts: dict[str, int] = {}
    per_person: dict[int, int] = {}
    for c in columns_of(conn, board_id):
        counts[c["name"]] = active_count(conn, int(c["id"]))
    for t in board_tasks(conn, board_id):
        if t["assignee_id"] is not None:
            per_person[int(t["assignee_id"])] = per_person.get(int(t["assignee_id"]), 0) + 1
    late = [t for t in board_tasks(conn, board_id) if t["due_at"] is not None and int(t["due_at"]) < ts]
    closed_today = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE board_id = ? AND closed_at IS NOT NULL AND closed_at >= ?",
        (board_id, ts - 86400),
    ).fetchone()[0]
    return {
        "counts": counts,
        "per_person": {
            display_name(conn, k): v for k, v in sorted(per_person.items(), key=lambda kv: -kv[1])
        },
        "late": late,
        "closed_yesterday": int(closed_today),
        "stale": stale_tasks(conn, board_id, 5.0, ts)[:5],
    }


# --- отчёты руководителю ------------------------------------------------


def bosses_of(conn: sqlite3.Connection, area_id: int) -> list[int]:
    """Руководители области: те, кому интересен итог борда, а не своя строка."""
    rows = conn.execute(
        "SELECT user_id FROM area_members WHERE area_id = ? AND role IN ('manager','admin','owner')",
        (area_id,),
    ).fetchall()
    return [int(r["user_id"]) for r in rows]


def tasks_done_on(
    conn: sqlite3.Connection, board_id: int, day_start: int, day_end: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT t.* FROM tasks t "
        "WHERE t.board_id = ? AND t.closed_at IS NOT NULL "
        "AND t.closed_at >= ? AND t.closed_at < ? AND t.archived_at IS NULL AND t.parent_id IS NULL "
        "ORDER BY t.closed_at",
        (board_id, day_start, day_end),
    ).fetchall()
    return [dict(r) for r in rows]


def area_boards(conn: sqlite3.Connection, area_id: int) -> list[dict[str, Any]]:
    """Живые доски области: обзор смотрит на все, архив — нет."""
    rows = conn.execute(
        "SELECT * FROM boards WHERE area_id = ? AND archived_at IS NULL ORDER BY id", (area_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def area_digest(conn: sqlite3.Connection, area_id: int, ts: int | None = None) -> dict[str, Any]:
    """Взгляд на область целиком: открытые, просрочки, блок, закрыто за сутки — по всем доскам."""
    ts = ts or now()
    total = {"open": 0, "late": 0, "blocked": 0, "closed24": 0}
    boards: list[dict[str, Any]] = []
    per_person: dict[int, int] = {}
    for b in area_boards(conn, area_id):
        bid = int(b["id"])
        row = conn.execute(
            "SELECT "
            "SUM(CASE WHEN t.closed_at IS NULL THEN 1 ELSE 0 END) AS open, "
            "SUM(CASE WHEN t.closed_at IS NULL AND t.due_at IS NOT NULL AND t.due_at < ? "
            "THEN 1 ELSE 0 END) AS late, "
            "SUM(CASE WHEN t.closed_at IS NULL AND c.kind = 'blocked' THEN 1 ELSE 0 END) AS blocked, "
            "SUM(CASE WHEN t.closed_at IS NOT NULL AND t.closed_at >= ? THEN 1 ELSE 0 END) AS closed24 "
            "FROM tasks t JOIN columns c ON c.id = t.column_id "
            "WHERE t.board_id = ? AND t.archived_at IS NULL",
            (ts, ts - 86400, bid),
        ).fetchone()
        item = {"name": str(b["name"]), **{k: int(row[k] or 0) for k in total}}
        boards.append(item)
        for k in total:
            total[k] += item[k]
        for r in conn.execute(
            "SELECT t.assignee_id, COUNT(*) AS n FROM tasks t JOIN columns c ON c.id = t.column_id "
            "WHERE t.board_id = ? AND t.closed_at IS NULL AND t.archived_at IS NULL "
            "AND c.kind IN ('doing','blocked','review') AND t.assignee_id IS NOT NULL "
            "GROUP BY t.assignee_id",
            (bid,),
        ):
            per_person[int(r["assignee_id"])] = per_person.get(int(r["assignee_id"]), 0) + int(r["n"])
    return {
        "boards": boards,
        "total": total,
        "per_person": {
            display_name(conn, k): v for k, v in sorted(per_person.items(), key=lambda kv: -kv[1])
        },
    }


def weekly_stats(conn: sqlite3.Connection, area_id: int, start: int, end: int) -> dict[str, Any]:
    """Неделя области цифрами: закрыто, просрочено сейчас, оценка vs факт по типам, век задачи."""
    closed = conn.execute(
        "SELECT t.* FROM tasks t JOIN boards b ON b.id = t.board_id "
        "WHERE b.area_id = ? AND t.closed_at IS NOT NULL AND t.closed_at >= ? AND t.closed_at < ? "
        "AND t.archived_at IS NULL",
        (area_id, start, end),
    ).fetchall()
    late_now = conn.execute(
        "SELECT COUNT(*) FROM tasks t JOIN boards b ON b.id = t.board_id "
        "WHERE b.area_id = ? AND t.closed_at IS NULL AND t.archived_at IS NULL "
        "AND t.due_at IS NOT NULL AND t.due_at < ?",
        (area_id, now()),
    ).fetchone()[0]
    by_type = conn.execute(
        "SELECT COALESCE(tt.name, 'без типа') AS name, COUNT(*) AS n, "
        "SUM(t.planned_min) AS est, SUM(t.spent_min) AS sp "
        "FROM tasks t JOIN boards b ON b.id = t.board_id "
        "LEFT JOIN task_types tt ON tt.id = t.type_id "
        "WHERE b.area_id = ? AND t.closed_at IS NOT NULL AND t.closed_at >= ? AND t.closed_at < ? "
        "AND t.archived_at IS NULL GROUP BY tt.name ORDER BY COUNT(*) DESC",
        (area_id, start, end),
    ).fetchall()
    spans = sorted(int(r["closed_at"]) - int(r["created_at"]) for r in closed if r["created_at"])
    return {
        "closed": len(closed),
        "late": late_now,
        "by_type": [dict(r) for r in by_type],
        "median_span": spans[len(spans) // 2] if spans else None,
    }


def tasks_in_progress(conn: sqlite3.Connection, board_id: int) -> list[dict[str, Any]]:
    """Открытые задачи в рабочих колонках: «в работе», «блок», «ревью»."""
    rows = conn.execute(
        "SELECT t.*, c.name AS column_name, u.full_name AS assignee_name, u.username AS assignee_nick "
        "FROM tasks t JOIN columns c ON c.id = t.column_id "
        "LEFT JOIN users u ON u.tg_user_id = t.assignee_id "
        "WHERE t.board_id = ? AND t.closed_at IS NULL AND t.archived_at IS NULL "
        "AND c.kind IN ('doing','blocked','review') "
        "ORDER BY c.position, t.position",
        (board_id,),
    ).fetchall()
    return [dict(r) for r in rows]


# --- импорт борда из CSV ------------------------------------------------


IMPORT_ALIASES = {
    "задача": "title",
    "title": "title",
    "описание": "description",
    "description": "description",
    "исполнитель": "assignee",
    "assignee": "assignee",
    "ярлыки": "labels",
    "labels": "labels",
    "приоритет": "priority",
    "priority": "priority",
    "срок": "due",
    "due": "due",
    "due_at": "due",
    "колонка": "column",
    "column": "column",
    "тип": "type",
    "type": "type",
    "тема": "theme",
    "theme": "theme",
    "чек-лист": "checklist",
    "чеклист": "checklist",
    "checklist": "checklist",
    "подзадачи": "subtasks",
    "subtasks": "subtasks",
    "оценка": "estimate",
    "оценка, ч": "estimate",
    "estimate": "estimate",
    "старт": "start",
    "start": "start",
    "start_at": "start",
    "длительность": "duration",
    "длительность, раб.дн": "duration",
    "duration": "duration",
    "веха": "milestone",
    "milestone": "milestone",
    "предшественники": "preds",
    "predecessors": "preds",
    "лаг": "lag",
    "lag": "lag",
    "id": "id",
    "№": "no",
    "номер": "no",
    "no": "no",
}
IMPORT_ORDER = ("title", "assignee", "labels", "priority", "due", "column")


def similar_open_task(
    conn: sqlite3.Connection, board_id: int, title: str, threshold: float = 0.8
) -> tuple[dict[str, Any], float] | None:
    """Похожая открытая задача — защита от дублей при добавлении."""
    low = (title or "").strip().lower()
    if len(low) < 4:
        return None
    best: tuple[dict[str, Any], float] | None = None
    for t in board_tasks(conn, board_id):
        other = str(t["title"]).strip().lower()
        if not other:
            continue
        ratio = difflib.SequenceMatcher(None, low, other).ratio()
        if ratio >= threshold and (best is None or ratio > best[1]):
            best = (t, ratio)
    return best


def parse_import(text: str) -> list[dict[str, str]]:
    """CSV (или табулированный) текст в строки импорта: разделители «;» и «,».

    Шапка бывает русская, английская (как у /export csv) или отсутствует —
    тогда колонки идут в порядке «задача;исполнитель;ярлыки;приоритет;срок;колонка».
    """
    text = (text or "").lstrip("\ufeff").strip()
    if not text:
        return []
    first = text.splitlines()[0]
    delim = ";" if ";" in first else ("," if "," in first else "\t")
    out: list[dict[str, str]] = []
    header: list[str] | None = None
    for raw in csv.reader(io.StringIO(text), delimiter=delim):
        cells = [c.strip() for c in raw]
        if not any(cells):
            continue
        mapped = [IMPORT_ALIASES.get(c.lower()) for c in cells]
        if header is None and any(mapped):
            header = [m or "" for m in mapped]
            continue
        if header is not None:
            out.append({k: v for k, v in zip(header, cells, strict=False) if k and v})
        else:
            out.append({k: v for k, v in zip(IMPORT_ORDER, cells, strict=False) if v})
    return out


def import_tasks(
    conn: sqlite3.Connection,
    board_id: int,
    actor_id: int,
    rows: list[dict[str, str]],
    tz: ZoneInfo,
) -> tuple[int, int, list[str]]:
    """Строки импорта (/import, заполненная форма) становятся задачами.

    Строка с `ID` обновляет существующую задачу (пустая клетка — не трогать),
    без ID — создаёт новую. Чек-листы и подзадачи — списки через «;».
    Связи — второй проход: «предшественники» это номера строк `№` из листа,
    а если такого номера нет — номер задачи. Возвращает (создано, обновлено,
    пропущено); плохие строки отщёлкиваются, не роняя остальные.
    """
    area_id = area_for_board(conn, board_id)
    require(conn, actor_id, area_id, "task.create")
    created = 0
    updated = 0
    skipped: list[str] = []
    prio_inv = {label.lower(): prio for prio, label in PRIO_LABEL.items()}

    def cell_date(spec: str, what: str, i: int) -> tuple[int | None, str | None]:
        if spec.isdigit() and len(spec) >= 9:  # как в /export csv: epoch
            return int(spec), None
        full = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})(?: (\d{1,2}):(\d{2}))?", spec)
        if full:  # явный год из Excel: без сдвига на следующий год, как у «12.12»
            d, mth, y = (int(full.group(k)) for k in (1, 2, 3))
            hh, mm = (int(full.group(k) or 0) for k in (4, 5))
            if not full.group(4):
                hh, mm = DAY_END.hour, DAY_END.minute  # дата без времени — конец раб. дня
            try:
                when = datetime(y, mth, d, hh, mm, tzinfo=tz)
            except ValueError:
                return None, f"строка {i}: непонятная {what} «{spec}»"
            return int(when.timestamp()), None
        try:
            return parse_due(spec, tz), None
        except ValueError:
            return None, f"строка {i}: непонятный {what} «{spec}»"

    row_task: dict[int, int] = {}
    link_reqs: list[tuple[int, int, str, str]] = []
    for i, row in enumerate(rows, start=1):
        title = (row.get("title") or "").strip()
        if not title:
            skipped.append(f"строка {i}: пусто")
            continue
        col_ref = (row.get("column") or "").strip()
        if col_ref:
            try:
                pick_column(conn, board_id, col_ref)
            except NotFound:
                skipped.append(f"строка {i}: нет колонки «{col_ref}»")
                continue
        priority = 1
        pspec = (row.get("priority") or "").strip().lower()
        if pspec:
            if pspec.isdigit() and 0 <= int(pspec) <= 3:
                priority = int(pspec)
            elif pspec in prio_inv:
                priority = prio_inv[pspec]
            else:
                skipped.append(f"строка {i}: непонятный приоритет «{pspec}»")
                continue
        assignee: int | None = None
        aspec = (row.get("assignee") or "").strip().lstrip("@")
        if aspec:
            person = conn.execute(
                "SELECT u.tg_user_id FROM users u "
                "JOIN area_members am ON am.user_id = u.tg_user_id AND am.area_id = ? "
                "WHERE lower(u.username) = lower(?) OR u.full_name = ?",
                (area_id, aspec, aspec),
            ).fetchone()
            if person is None:
                skipped.append(f"строка {i}: в области нет человека «{aspec}»")
                continue
            assignee = int(person["tg_user_id"])
        labels = tuple(
            s
            for s in (
                x.strip().lstrip("#")
                for x in re.split(r"[;,]", row.get("labels") or "")
            )
            if s
        )
        due_spec = (row.get("due") or "").strip()
        due_at: int | None = None
        if due_spec:
            due_at, err = cell_date(due_spec, "срок", i)
            if err:
                skipped.append(err)
                continue
        start_spec = (row.get("start") or "").strip()
        start_at: int | None = None
        if start_spec:
            start_at, err = cell_date(start_spec, "старт", i)
            if err:
                skipped.append(err)
                continue
        duration: int | None = None
        dspec = (row.get("duration") or "").strip()
        if dspec:
            if not dspec.isdigit():
                skipped.append(f"строка {i}: длительность «{dspec}» — не число")
                continue
            duration = int(dspec)
        if (row.get("milestone") or "").strip().lower() in ("да", "yes", "1", "x"):
            duration = 0
        estimate: int | None = None
        espec = (row.get("estimate") or "").strip().replace(",", ".")
        if espec:
            try:
                estimate = max(0, int(float(espec) * 60))
            except ValueError:
                skipped.append(f"строка {i}: оценка «{espec}» — не число часов")
                continue
        theme_id: int | None = None
        tspec = (row.get("theme") or "").strip()
        if tspec:
            ref = conn.execute(
                "SELECT id FROM themes WHERE area_id = ? AND lower(title) = lower(?)",
                (area_id, tspec),
            ).fetchone()
            if ref is None:
                skipped.append(f"строка {i}: нет темы «{tspec}» — создайте в борде")
                continue
            theme_id = int(ref["id"])
        type_id: int | None = None
        cspec = (row.get("type") or "").strip()
        if cspec:
            ref = conn.execute(
                "SELECT id FROM task_types WHERE area_id = ? AND lower(name) = lower(?) "
                "AND archived_at IS NULL",
                (area_id, cspec),
            ).fetchone()
            if ref is None:
                skipped.append(f"строка {i}: нет типа «{cspec}» — создайте в борде")
                continue
            type_id = int(ref["id"])

        existing_id = (row.get("id") or "").strip()
        try:
            if existing_id and existing_id.isdigit() and int(existing_id) > 0:
                task = get_task(conn, int(existing_id))
                if int(task["board_id"]) != int(board_id):
                    skipped.append(f"строка {i}: задача {existing_id} не с этой доски")
                    continue
                tid = int(task["id"])
                if title and title != str(task["title"]):
                    set_title(conn, tid, actor_id, title)
                desc = (row.get("description") or "").strip()
                if desc and desc != (task["description"] or ""):
                    set_description(conn, tid, actor_id, desc)
                if assignee is not None and assignee != task["assignee_id"]:
                    assign(conn, tid, actor_id, assignee)
                if pspec and priority != int(task["priority"] or 1):
                    set_priority(conn, tid, actor_id, priority)
                if due_at is not None and due_at != task["due_at"]:
                    set_due(conn, tid, actor_id, due_at)
                if col_ref and pick_column(conn, board_id, col_ref)["id"] != task["column_id"]:
                    move_task(conn, tid, actor_id, to=col_ref)
                conn.execute(
                    "UPDATE tasks SET start_at = COALESCE(?, start_at), "
                    "duration_days = COALESCE(?, duration_days), theme_id = COALESCE(?, theme_id), "
                    "type_id = COALESCE(?, type_id), planned_min = COALESCE(?, planned_min), "
                    "updated_at = ? WHERE id = ?",
                    (start_at, duration, theme_id, type_id, estimate, now(), tid),
                )
                for name in labels:
                    add_label(conn, tid, name, actor_id)
                is_update = True
                updated += 1
            else:
                t = create_task(
                    conn,
                    board_id=board_id,
                    actor_id=actor_id,
                    title=title,
                    priority=priority,
                    assignee_id=assignee,
                    due_at=due_at,
                    labels=labels,
                    column_ref=col_ref or None,
                )
                tid = int(t["id"])
                desc = (row.get("description") or "").strip()
                if desc:
                    set_description(conn, tid, actor_id, desc)
                conn.execute(
                    "UPDATE tasks SET start_at = ?, duration_days = ?, theme_id = ?, "
                    "type_id = ?, planned_min = ? WHERE id = ?",
                    (start_at, duration, theme_id, type_id, estimate, tid),
                )
                is_update = False
                created += 1
            chk = (row.get("checklist") or "").strip()
            if is_update and chk:  # клетка чек-листа заполнена — список целиком заменяется
                conn.execute("DELETE FROM checks WHERE task_id = ?", (tid,))
            for item in (x.strip() for x in chk.split(";")):
                if item:
                    add_check(conn, tid, item, actor_id)
            have = {str(s["title"]).strip().lower() for s in children_of(conn, tid)}
            for item in (x.strip() for x in (row.get("subtasks") or "").split(";")):
                if item and item.lower() not in have:  # существующие подзадачи не дублируем
                    create_task(
                        conn,
                        board_id=board_id,
                        actor_id=actor_id,
                        title=item,
                        parent_id=tid,
                    )
                    have.add(item.lower())
            spec_no = (row.get("no") or "").strip()
            row_no = int(spec_no) if spec_no.isdigit() else i
            row_task[row_no] = tid
            preds = (row.get("preds") or "").strip()
            if preds:
                link_reqs.append((row_no, tid, preds, (row.get("lag") or "").strip()))
        except (BoardError, ValueError) as exc:
            skipped.append(f"строка {i}: {exc}")

    for row_no, tid, preds, lagspec in link_reqs:
        lag: int | None = None
        if lagspec:
            if not lagspec.lstrip("-").isdigit():
                skipped.append(f"связь строки {row_no}: лаг «{lagspec}» — не число")
                continue
            lag = max(0, int(lagspec))
        for num in re.split(r"[;,\s]+", preds):
            if not num:
                continue
            if not num.isdigit():
                skipped.append(f"связь строки {row_no}: предшественник «{num}» — не номер")
                continue
            n = int(num)
            blocker = row_task.get(n)
            if blocker is None:
                try:
                    get_task(conn, n)
                except NotFound:
                    skipped.append(f"связь строки {row_no}: нет строки/задачи №{n}")
                    continue
                blocker = n
            if blocker == tid:
                continue
            try:
                depend(conn, tid, blocker, actor_id, lag_days=lag)
            except BoardError as exc:
                skipped.append(f"связь строки {row_no}: {exc}")
    return created, updated, skipped


# --- сохранённые фильтры (view) ---------------------------------------

VIEW_FILTER_KEYS = ("board_id", "column", "assignee_id", "label", "priority", "q", "only_open", "archived")
VIEW_SORTS = ("position", "priority", "due", "updated", "id")
VIEW_SHARE_ROLES = ("view", "edit")


def list_views(
    conn: sqlite3.Connection,
    area_id: int,
    actor_id: int,
    *,
    include_archived: bool = False,
) -> list[dict[str, Any]]:
    """Фильтры этого человека: свои и те, что ему поделили; архивные — по просьбе."""
    sql = (
        "SELECT v.*, COALESCE(s.role, 'owner') AS share_role FROM task_views v "
        "LEFT JOIN view_shares s ON s.view_id = v.id AND s.user_id = ? "
        "WHERE v.area_id = ? AND (v.owner_id = ? OR s.user_id = ?)"
    )
    params: list[Any] = [int(actor_id), int(area_id), int(actor_id), int(actor_id)]
    if not include_archived:
        sql += " AND v.archived_at IS NULL"
    rows = conn.execute(sql + " ORDER BY v.name", params).fetchall()
    return [dict(r) for r in rows]


def _view_filters(raw: Any) -> dict[str, Any]:
    """Фильтры view: только известные ключи, значения как есть."""
    filters = _setting_dict(raw if isinstance(raw, str) else json.dumps(raw))
    unknown = [key for key in filters if key not in VIEW_FILTER_KEYS]
    if unknown:
        raise BadInput("фильтры: " + ", ".join(VIEW_FILTER_KEYS))
    return filters


def view(conn: sqlite3.Connection, view_id: int, actor_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM task_views WHERE id = ?", (int(view_id),)).fetchone()
    if row is None:
        raise NotFound("фильтр не найден")
    view_row = dict(row)
    if int(row["owner_id"]) == int(actor_id):
        view_row["share_role"] = "owner"
        return view_row
    share = conn.execute(
        "SELECT role FROM view_shares WHERE view_id = ? AND user_id = ?",
        (int(view_id), int(actor_id)),
    ).fetchone()
    if share is None:
        raise Forbidden("этот фильтр не твой")
    view_row["share_role"] = str(share["role"])
    return view_row


def _can_manage_view(conn: sqlite3.Connection, view_row: dict[str, Any], actor_id: int) -> bool:
    return view_row.get("share_role") == "owner" or allowed(
        role_of(conn, int(actor_id), int(view_row["area_id"])), "view.manage"
    )


def _view_audit(
    conn: sqlite3.Connection,
    view_row: dict[str, Any],
    actor_id: int,
    action: str,
    before: Any = None,
    after: Any = None,
) -> None:
    """Строка журнала про сохранённый фильтр."""
    _audit(
        conn,
        int(view_row["area_id"]),
        int(actor_id),
        action,
        "view",
        int(view_row["id"]),
        before,
        after,
    )


def create_view(
    conn: sqlite3.Connection,
    area_id: int,
    actor_id: int,
    name: str,
    filters: dict[str, Any],
    *,
    scope: str = "personal",
    board_id: int | None = None,
    sort: str = "position",
    row_limit: int = 50,
) -> dict[str, Any]:
    """Сохранённый фильтр: закреплённая лента — это view, поэтому объект тот же."""
    require(conn, actor_id, int(area_id), "view.create")
    name = (name or "").strip().lower()
    if not name:
        raise BadInput("нужно название фильтра")
    if scope not in ("personal", "board", "team"):
        raise BadInput("область фильтра: личный, борд, команда")
    if sort not in VIEW_SORTS:
        raise BadInput("сортировка: " + ", ".join(VIEW_SORTS))
    filters = _view_filters(filters)
    try:
        cur = conn.execute(
            "INSERT INTO task_views (area_id, board_id, name, owner_id, scope, filters, sort, "
            "row_limit, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                int(area_id),
                int(board_id) if board_id is not None else None,
                name,
                int(actor_id),
                scope,
                json.dumps(filters, ensure_ascii=False),
                sort,
                min(int(row_limit), 200),
                now(),
            ),
        )
    except sqlite3.IntegrityError as exc:
        raise BadInput("такое имя фильтра в этой области уже есть") from exc
    view_id = _last_id(cur)
    row = dict(conn.execute("SELECT * FROM task_views WHERE id = ?", (view_id,)).fetchone())
    _view_audit(conn, row, int(actor_id), "create", None, {"name": name, "filters": filters})
    return row


def share_view(
    conn: sqlite3.Connection, view_id: int, actor_id: int, user_id: int, role: str = "view"
) -> dict[str, Any]:
    """Поделиться фильтром: сам владелец, или тот, кто управляет фильтрами области."""
    view_row = view(conn, view_id, actor_id)
    if not _can_manage_view(conn, view_row, actor_id):
        raise Forbidden("делиться может владелец фильтра")
    if role not in VIEW_SHARE_ROLES:
        raise BadInput("доступ к фильтру: просмотр или правка")
    if role_of(conn, int(user_id), int(view_row["area_id"])) is None:
        raise BadInput("человека нет в составе области")
    conn.execute(
        "INSERT OR REPLACE INTO view_shares (view_id, user_id, role, shared_at) VALUES (?, ?, ?, ?)",
        (int(view_id), int(user_id), role, now()),
    )
    _view_audit(conn, view_row, int(actor_id), "share", None, {"user": int(user_id), "role": role})
    return dict(conn.execute("SELECT * FROM task_views WHERE id = ?", (int(view_id),)).fetchone())


def unshare_view(conn: sqlite3.Connection, view_id: int, actor_id: int, user_id: int) -> None:
    view_row = view(conn, view_id, actor_id)
    conn.execute("DELETE FROM view_shares WHERE view_id = ? AND user_id = ?", (int(view_id), int(user_id)))
    _view_audit(conn, view_row, int(actor_id), "unshare", {"user": int(user_id)}, None)


def archive_view(conn: sqlite3.Connection, view_id: int, actor_id: int) -> dict[str, Any]:
    """Убрать фильтр из списка: строка остаётся, её можно восстановить."""
    view_row = view(conn, view_id, actor_id)
    if not _can_manage_view(conn, view_row, actor_id):
        raise Forbidden("архивировать может владелец фильтра")
    if view_row.get("archived_at") is not None:
        raise BadInput("фильтр уже в архиве")
    ts = now()
    conn.execute("UPDATE task_views SET archived_at = ? WHERE id = ?", (ts, int(view_id)))
    _view_audit(conn, view_row, int(actor_id), "archive", None, {"archived_at": ts})
    return dict(conn.execute("SELECT * FROM task_views WHERE id = ?", (int(view_id),)).fetchone())


def delete_view(conn: sqlite3.Connection, view_id: int, actor_id: int) -> dict[str, Any]:
    """Фильтр удаляется: владелец или тот, кто управляет фильтрами области."""
    view_row = view(conn, view_id, actor_id)
    if not _can_manage_view(conn, view_row, actor_id):
        raise Forbidden("удалить может владелец фильтра")
    _view_audit(conn, view_row, int(actor_id), "delete", {"name": view_row["name"]}, None)
    conn.execute("DELETE FROM task_views WHERE id = ?", (int(view_id),))
    return view_row


def run_view(
    conn: sqlite3.Connection, view_id: int, actor_id: int, *, limit: int | None = None
) -> list[dict[str, Any]]:
    """Запустить фильтр: только read; фильтр автора — это его задачи."""
    view_row = view(conn, view_id, actor_id)
    filters = _view_filters(view_row["filters"])
    sql = (
        "SELECT t.*, c.name AS column_name, c.kind AS column_kind FROM tasks t "
        "JOIN columns c ON c.id = t.column_id WHERE t.board_id IN "
        "(SELECT id FROM boards WHERE area_id = ?)"
    )
    params: list[Any] = [int(view_row["area_id"])]
    if filters.get("board_id") is not None:
        sql += " AND t.board_id = ?"
        params.append(int(filters["board_id"]))
    if filters.get("column"):
        name = str(filters["column"]).strip().lower()
        sql += " AND (c.kind = ? OR lower(c.name) = ?)"
        params.extend([name, name])
    if filters.get("assignee_id") is not None:
        sql += " AND t.assignee_id = ?"
        params.append(int(filters["assignee_id"]))
    elif str(view_row["scope"]) == "personal":
        sql += " AND t.assignee_id = ?"
        params.append(int(actor_id))
    if filters.get("label"):
        sql += (
            " AND EXISTS (SELECT 1 FROM task_labels tl JOIN labels l ON l.id = tl.label_id "
            "WHERE tl.task_id = t.id AND lower(l.name) = ?)"
        )
        params.append(str(filters["label"]).strip().lower().lstrip("#"))
    if filters.get("priority") is not None:
        sql += " AND t.priority = ?"
        params.append(int(filters["priority"]))
    if filters.get("q"):
        like = f"%{str(filters['q']).strip().lower()}%"
        sql += " AND (lower(t.title) LIKE ? OR lower(COALESCE(t.notes, '')) LIKE ?)"
        params.extend([like, like])
    if filters.get("only_open", True):
        sql += " AND t.closed_at IS NULL"
    if filters.get("archived"):
        sql += " AND t.archived_at IS NOT NULL"
    else:
        sql += " AND t.archived_at IS NULL"
    order = {
        "position": "t.position, t.id",
        "priority": "t.priority DESC, t.position",
        "due": "(t.due_at IS NULL), t.due_at",
        "updated": "t.updated_at DESC",
        "id": "t.id DESC",
    }[str(view_row["sort"]) or "position"]
    cap = min(int(limit or view_row["row_limit"] or 50), 200)
    rows = conn.execute(sql + f" ORDER BY {order} LIMIT ?", [*params, cap]).fetchall()
    conn.execute("UPDATE task_views SET last_used_at = ? WHERE id = ?", (now(), int(view_id)))
    return [dict(r) for r in rows]


def record_usage(
    conn: sqlite3.Connection,
    action: str,
    target_type: str,
    target_id: int | None,
    actor_id: int,
    *,
    area_id: int | None = None,
    board_id: int | None = None,
) -> None:
    """Первое использование объекта — строка журнала; отдельной таблицы usage нет."""
    audit(
        conn,
        "usage",
        target_type,
        target_id,
        actor_id=actor_id,
        area_id=area_id,
        board_id=board_id,
        after={"command": action},
    )


# --- напоминания ------------------------------------------------------

DAY_SECONDS = 86400


def due_reminders(
    conn: sqlite3.Connection, ts: int, horizon: int = DAY_SECONDS
) -> list[tuple[dict[str, Any], str]]:
    rows = conn.execute(
        "SELECT t.*, c.name AS column_name FROM tasks t JOIN columns c ON c.id = t.column_id "
        "WHERE t.closed_at IS NULL AND t.archived_at IS NULL AND t.due_at IS NOT NULL AND t.due_at <= ? "
        "ORDER BY t.due_at",
        (ts + horizon,),
    ).fetchall()
    out: list[tuple[dict[str, Any], str]] = []
    for r in rows:
        d = dict(r)
        if int(d["due_at"]) < ts:
            kind = "late"
            prev = conn.execute(
                "SELECT sent_at FROM reminders WHERE task_id = ? AND kind = 'late'", (d["id"],)
            ).fetchone()
            if prev and ts - int(prev["sent_at"]) < DAY_SECONDS:
                continue
        else:
            kind = "due24"
            if conn.execute(
                "SELECT 1 FROM reminders WHERE task_id = ? AND kind = 'due24'", (d["id"],)
            ).fetchone():
                continue
        out.append((d, kind))
    return out


def mark_reminder(conn: sqlite3.Connection, task_id: int, kind: str, ts: int) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO reminders (task_id, kind, sent_at) VALUES (?, ?, ?)", (task_id, kind, ts)
    )
