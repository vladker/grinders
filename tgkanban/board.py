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

import json
import re
import sqlite3
from typing import Any

from .db import now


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


ROLE_ORDER = ("viewer", "member", "manager", "admin", "owner")
ROLE_RANK = {role: i for i, role in enumerate(ROLE_ORDER)}
ROLE_LABEL = {
    "guest": "гость",
    "owner": "владелец",
    "admin": "админ",
    "manager": "руководитель",
    "member": "участник",
    "viewer": "наблюдатель",
}

_NEW: dict[str, frozenset[str]] = {
    "viewer": frozenset(),
    "member": frozenset(
        {
            "task.create",
            "task.comment",
            "task.attach",
            "task.update.free",
            "task.update.self",
            "task.delete.own",
        }
    ),
    "manager": frozenset({"task.update.any", "task.delete.any", "wip.set", "member.manage", "team.manage"}),
    "admin": frozenset({"column.manage", "role.assign", "area.archive", "board.create"}),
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


def list_areas(conn: sqlite3.Connection, user_id: int | None = None) -> list[dict[str, Any]]:
    if user_id is not None:
        rows = conn.execute(
            "SELECT DISTINCT a.* FROM areas a "
            "LEFT JOIN area_members am ON am.area_id = a.id AND am.user_id = ? "
            "LEFT JOIN teams t ON t.area_id = a.id "
            "LEFT JOIN team_members tm ON tm.team_id = t.id AND tm.user_id = ? "
            "WHERE a.archived = 0 AND (am.user_id IS NOT NULL OR tm.user_id IS NOT NULL) ORDER BY a.id",
            (user_id, user_id),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM areas WHERE archived = 0 ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def create_team(conn: sqlite3.Connection, area_id: int, name: str, actor_id: int) -> dict[str, Any]:
    require(conn, actor_id, area_id, "team.manage")
    cur = conn.execute("INSERT INTO teams (area_id, name) VALUES (?, ?)", (area_id, name.strip()))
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


def role_of(conn: sqlite3.Connection, user_id: int, area_id: int) -> str | None:
    """Лучшая роль человека в области: личная роль в области или роль в её команде."""
    roles = [
        r["role"]
        for r in conn.execute(
            "SELECT role FROM area_members WHERE area_id = ? AND user_id = ?", (area_id, user_id)
        )
    ]
    roles += [
        r["role"]
        for r in conn.execute(
            "SELECT tm.role FROM team_members tm JOIN teams t ON t.id = tm.team_id "
            "WHERE t.area_id = ? AND tm.user_id = ?",
            (area_id, user_id),
        )
    ]
    if not roles:
        return None
    return max(roles, key=lambda r: ROLE_RANK[r])


def require(conn: sqlite3.Connection, user_id: int, area_id: int, action: str) -> str:
    role = role_of(conn, user_id, area_id)
    if allowed(role, action):
        return role or "guest"
    have = ROLE_LABEL.get(role or "guest", ROLE_LABEL["guest"])
    raise Forbidden(f"роль «{have}» не позволяет это делать")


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
        raise BadInput("роли: наблюдатель, участник, руководитель, админ")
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
        raise BadInput("роли: наблюдатель, участник, руководитель, админ")
    mine = require(conn, actor_id, area_id, "role.assign")
    current = role_of(conn, target_id, area_id)
    if current == "owner":
        raise Forbidden("роль владельца меняется только вместе с самой областью")
    if current is not None and ROLE_RANK[current] >= ROLE_RANK[mine] and mine != "owner":
        raise Forbidden("нельзя менять роль человеку не ниже себя")
    conn.execute(
        "INSERT OR REPLACE INTO area_members (area_id, user_id, role, joined_at) VALUES (?, ?, ?, ?)",
        (area_id, target_id, role, now()),
    )
    return role


def members(conn: sqlite3.Connection, area_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT am.user_id, am.role, u.username, u.full_name FROM area_members am "
        "JOIN users u ON u.tg_user_id = am.user_id WHERE am.area_id = ? ORDER BY am.role DESC, u.username",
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
            "SELECT COUNT(*) FROM tasks WHERE board_id = ? AND closed_at IS NULL", (board_id,)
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


def list_boards(conn: sqlite3.Connection, area_id: int) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT id FROM boards WHERE area_id = ? ORDER BY id", (area_id,)).fetchall()
    return [board_info(conn, int(r["id"])) for r in rows]


def pick_board(conn: sqlite3.Connection, area_id: int, ref: str) -> dict[str, Any]:
    needle = ref.strip().lower()
    found = list_boards(conn, area_id)
    for item in found:
        if needle in (str(item["id"]), str(item["name"]).lower()):
            return item
    for item in found:
        if str(item["name"]).lower().startswith(needle):
            return item
    raise NotFound("нет такой доски; есть: " + ", ".join(str(i["name"]) for i in found))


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
            "SELECT COUNT(*) FROM tasks WHERE column_id = ? AND closed_at IS NULL", (column_id,)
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


def _snapshot(t: dict[str, Any]) -> str:
    keys = (
        "column_id",
        "position",
        "priority",
        "assignee_id",
        "due_at",
        "blocked_reason",
        "closed_at",
        "title",
        "notes",
    )
    return json.dumps({k: t[k] for k in keys}, ensure_ascii=False)


def _undo(conn: sqlite3.Connection, user_id: int, t: dict[str, Any], kind: str) -> None:
    conn.execute(
        "INSERT INTO undo (user_id, task_id, kind, before, created_at) VALUES (?, ?, ?, ?, ?)",
        (user_id, t["id"], kind, _snapshot(t), now()),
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
) -> dict[str, Any]:
    area_id = area_for_board(conn, board_id)
    require(conn, actor_id, area_id, "task.create")
    title = (title or "").strip()
    if not title:
        raise BadInput("нужен текст задачи")
    target = pick_column(conn, board_id, column_ref) if column_ref else pick_column(conn, board_id, "queue")
    if assignee_id is not None:
        _check_wip(conn, target, incoming=1)
    cur = conn.execute(
        "INSERT INTO tasks (board_id, column_id, title, notes, priority, assignee_id, created_by, due_at, "
        "position, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
        ),
    )
    task_id = _last_id(cur)
    for name in labels:
        add_label(conn, task_id, name, actor_id)
    conn.execute(
        "INSERT INTO undo (user_id, task_id, kind, before, created_at) VALUES (?, ?, 'create', '', ?)",
        (actor_id, task_id, now()),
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
    current = column(conn, int(t["column_id"]))
    target = pick_column(conn, board_id, to) if to else shift_column(conn, current, int(step or 0))
    if target["id"] == current["id"]:
        raise BadMove(f"задача и так в «{current['name']}»")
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
    _check_wip(conn, target)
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
    freed: list[dict[str, Any]] = []
    if target["is_done"]:
        freed = _release_dependents(conn, task_id, actor_id)
    return get_task(conn, task_id), freed


def close_task(
    conn: sqlite3.Connection, task_id: int, actor_id: int
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    return move_task(conn, task_id, actor_id, to="done")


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


def depend(conn: sqlite3.Connection, task_id: int, blocker_id: int, actor_id: int) -> None:
    t, b = get_task(conn, task_id), get_task(conn, blocker_id)
    require(
        conn,
        actor_id,
        area_for_board(conn, int(t["board_id"])),
        "task.update.any" if t["assignee_id"] not in (None, actor_id) else "task.update.self",
    )
    if task_id == blocker_id:
        raise BadInput("задача не может ждать сама себя")
    conn.execute("INSERT OR IGNORE INTO links (task_id, depends_on) VALUES (?, ?)", (task_id, blocker_id))
    _event(conn, task_id, actor_id, "depends", f"ждёт {blocker_id}")
    if b["closed_at"] is None and t["closed_at"] is None:
        reason = f"ждёт {blocker_id}: {b['title']}"
        move_to_blocked_reason(conn, task_id, actor_id, reason)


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


def _guard_edit(conn: sqlite3.Connection, task_id: int, actor_id: int) -> dict[str, Any]:
    t = get_task(conn, task_id)
    if t["assignee_id"] == actor_id:
        action = "task.update.self"
    elif t["assignee_id"] is None:
        action = "task.update.free"
    else:
        action = "task.update.any"
    require(conn, actor_id, area_for_board(conn, int(t["board_id"])), action)
    return t


def assign(conn: sqlite3.Connection, task_id: int, actor_id: int, user_id: int | None) -> dict[str, Any]:
    t = _guard_edit(conn, task_id, actor_id)
    if user_id is not None and user_id != actor_id:
        require(conn, actor_id, area_for_board(conn, int(t["board_id"])), "task.update.any")
    _undo(conn, actor_id, t, "assign")
    conn.execute("UPDATE tasks SET assignee_id = ?, updated_at = ? WHERE id = ?", (user_id, now(), task_id))
    _event(conn, task_id, actor_id, "assign", display_name(conn, user_id))
    return get_task(conn, task_id)


def set_due(conn: sqlite3.Connection, task_id: int, actor_id: int, due_at: int | None) -> dict[str, Any]:
    t = _guard_edit(conn, task_id, actor_id)
    _undo(conn, actor_id, t, "due")
    conn.execute("UPDATE tasks SET due_at = ?, updated_at = ? WHERE id = ?", (due_at, now(), task_id))
    _event(conn, task_id, actor_id, "due", str(due_at))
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
    t = get_task(conn, task_id)
    area_id = area_for_board(conn, int(t["board_id"]))
    if t["created_by"] == actor_id:
        require(conn, actor_id, area_id, "task.delete.own")
    else:
        require(conn, actor_id, area_id, "task.delete.any")
    conn.execute(
        "INSERT INTO undo (user_id, task_id, kind, before, created_at) VALUES (?, ?, 'delete', ?, ?)",
        (actor_id, task_id, _snapshot(t), now()),
    )
    conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    return t["title"]


def undo_last(conn: sqlite3.Connection, user_id: int) -> str:
    row = conn.execute(
        "SELECT * FROM undo WHERE user_id = ? AND undone = 0 ORDER BY id DESC LIMIT 1", (user_id,)
    ).fetchone()
    if row is None:
        raise NotFound("нечего отменять")
    t = conn.execute("SELECT * FROM tasks WHERE id = ?", (row["task_id"],)).fetchone()
    if row["kind"] == "create":
        if t is not None:
            conn.execute("DELETE FROM tasks WHERE id = ?", (row["task_id"],))
        conn.execute("UPDATE undo SET undone = 1 WHERE id = ?", (row["id"],))
        return f"задача {row['task_id']} удалена"
    if t is None:
        before = json.loads(row["before"])
        cur = conn.execute(
            "INSERT INTO tasks (board_id, column_id, title, notes, priority, assignee_id, "
            "created_by, due_at, blocked_reason, position, created_at, updated_at, closed_at) "
            "VALUES ((SELECT board_id FROM columns WHERE id = ?), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                before["column_id"],
                before["column_id"],
                "восстановленная задача",
                None,
                before["priority"],
                before["assignee_id"],
                user_id,
                before["due_at"],
                before["blocked_reason"],
                before["position"],
                now(),
                now(),
                before["closed_at"],
            ),
        )
        conn.execute("UPDATE undo SET undone = 1 WHERE id = ?", (row["id"],))
        return f"задача восстановлена как {_last_id(cur)}"
    before = json.loads(row["before"])
    conn.execute(
        "UPDATE tasks SET column_id = ?, position = ?, priority = ?, assignee_id = ?, due_at = ?, "
        "blocked_reason = ?, closed_at = ?, title = ?, notes = ?, updated_at = ? WHERE id = ?",
        (
            before["column_id"],
            before["position"],
            before["priority"],
            before["assignee_id"],
            before["due_at"],
            before["blocked_reason"],
            before["closed_at"],
            before["title"],
            before["notes"],
            now(),
            row["task_id"],
        ),
    )
    conn.execute("UPDATE undo SET undone = 1 WHERE id = ?", (row["id"],))
    _event(conn, int(row["task_id"]), user_id, "undo", row["kind"])
    return f"задача {row['task_id']}: отменено {row['kind']}"


# --- ярлыки, заметки, чек-листы, вложения -----------------------------


def add_label(conn: sqlite3.Connection, task_id: int, name: str, actor_id: int) -> None:
    name = name.lstrip("#").strip().lower()
    if not name:
        return
    area_id = area_for_board(conn, get_task(conn, task_id)["board_id"])
    row = conn.execute("SELECT id FROM labels WHERE area_id = ? AND name = ?", (area_id, name)).fetchone()
    if row:
        label_id = int(row["id"])
    else:
        label_id = _last_id(conn.execute("INSERT INTO labels (area_id, name) VALUES (?, ?)", (area_id, name)))
    conn.execute("INSERT OR IGNORE INTO task_labels (task_id, label_id) VALUES (?, ?)", (task_id, label_id))
    _event(conn, task_id, actor_id, "label", name)


def remove_label(conn: sqlite3.Connection, task_id: int, name: str) -> None:
    conn.execute(
        "DELETE FROM task_labels WHERE task_id = ? AND label_id IN (SELECT id FROM labels WHERE name = ?)",
        (task_id, name.lstrip("#").lower()),
    )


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
    body = (body or "").strip()
    if not body:
        raise BadInput("пустая заметка")
    cur = conn.execute(
        "INSERT INTO comments (task_id, author_id, body, created_at) VALUES (?, ?, ?, ?)",
        (task_id, actor_id, body, now()),
    )
    _touch(conn, task_id)
    _event(conn, task_id, actor_id, "note", body[:80])
    return dict(conn.execute("SELECT * FROM comments WHERE id = ?", (_last_id(cur),)).fetchone())


def notes_of(conn: sqlite3.Connection, task_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT c.*, u.username FROM comments c JOIN users u ON u.tg_user_id = c.author_id "
        "WHERE c.task_id = ? ORDER BY c.id",
        (task_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def add_attachment(
    conn: sqlite3.Connection, task_id: int, actor_id: int, file_id: str, kind: str, caption: str | None = None
) -> None:
    conn.execute(
        "INSERT INTO attachments (task_id, file_id, kind, caption, created_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (task_id, file_id, kind, caption, actor_id, now()),
    )
    _event(conn, task_id, actor_id, "attach", kind)


def attachments_of(conn: sqlite3.Connection, task_id: int) -> list[dict[str, Any]]:
    return [
        dict(r) for r in conn.execute("SELECT * FROM attachments WHERE task_id = ? ORDER BY id", (task_id,))
    ]


def add_check(conn: sqlite3.Connection, task_id: int, text: str) -> dict[str, Any]:
    last = conn.execute("SELECT MAX(position) FROM checks WHERE task_id = ?", (task_id,)).fetchone()[0]
    cur = conn.execute(
        "INSERT INTO checks (task_id, text, position) VALUES (?, ?, ?)",
        (task_id, text.strip(), int(last or 0) + 1),
    )
    _touch(conn, task_id)
    return dict(conn.execute("SELECT * FROM checks WHERE id = ?", (_last_id(cur),)).fetchone())


def toggle_check(conn: sqlite3.Connection, task_id: int, index: int) -> dict[str, Any]:
    rows = conn.execute("SELECT * FROM checks WHERE task_id = ? ORDER BY position", (task_id,)).fetchall()
    if not 1 <= index <= len(rows):
        raise NotFound(f"в чек-листе {len(rows)} пунктов")
    row = rows[index - 1]
    conn.execute("UPDATE checks SET done = ? WHERE id = ?", (0 if row["done"] else 1, row["id"]))
    _touch(conn, task_id)
    return dict(conn.execute("SELECT * FROM checks WHERE id = ?", (row["id"],)).fetchone())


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
        "SELECT SUM(closed_at IS NULL), SUM(closed_at IS NOT NULL) FROM tasks WHERE theme_id = ?",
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


def themes_finished(conn: sqlite3.Connection, cooldown: int = 7 * 86400) -> list[dict[str, Any]]:
    """Открытые темы, где все задачи закрыты: бот должен спросить, что с ними делать.

    Спрошенную тему вспоминаем не раньше, чем через неделю после вопроса.
    """
    rows = conn.execute(
        "SELECT * FROM themes WHERE status = 'open' "
        "AND (asked_at IS NULL OR asked_at <= ?) "
        "AND EXISTS (SELECT 1 FROM tasks WHERE theme_id = themes.id) "
        "AND NOT EXISTS (SELECT 1 FROM tasks WHERE theme_id = themes.id AND closed_at IS NULL) "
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


def column_tasks(conn: sqlite3.Connection, column_id: int, *, only_open: bool = True) -> list[dict[str, Any]]:
    if only_open:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE column_id = ? AND closed_at IS NULL ORDER BY position, id",
            (column_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE column_id = ? ORDER BY position, id",
            (column_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def board_tasks(conn: sqlite3.Connection, board_id: int, *, only_open: bool = True) -> list[dict[str, Any]]:
    if only_open:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE board_id = ? AND closed_at IS NULL ORDER BY id",
            (board_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE board_id = ? ORDER BY id",
            (board_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def next_task(conn: sqlite3.Connection, board_id: int, user_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT t.* FROM tasks t JOIN columns c ON c.id = t.column_id "
        "WHERE t.board_id = ? AND t.closed_at IS NULL AND c.kind IN ('backlog','queue') "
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
        "WHERE t.assignee_id = ? AND t.closed_at IS NULL "
        "ORDER BY t.priority DESC, (t.due_at IS NULL), t.due_at",
        (user_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def search(conn: sqlite3.Connection, board_id: int, text: str) -> list[dict[str, Any]]:
    like = f"%{text.strip().lower()}%"
    rows = conn.execute(
        "SELECT DISTINCT t.*, c.name AS column_name FROM tasks t JOIN columns c ON c.id = t.column_id "
        "LEFT JOIN comments m ON m.task_id = t.id LEFT JOIN labels l ON l.id IN "
        "(SELECT label_id FROM task_labels WHERE task_id = t.id) "
        "WHERE t.board_id = ? AND (lower(t.title) LIKE ? OR lower(COALESCE(t.notes,'')) LIKE ? "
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
        "WHERE t.board_id = ? AND t.closed_at IS NULL AND c.kind != 'done'",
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


def export_rows(conn: sqlite3.Connection, board_id: int) -> list[dict[str, Any]]:
    out = []
    for t in board_tasks(conn, board_id, only_open=False):
        d = dict(t)
        d["column"] = column(conn, int(t["column_id"]))["name"]
        d["assignee"] = display_name(conn, t["assignee_id"])
        d["labels"] = ",".join(labels_of(conn, int(t["id"])))
        d["priority"] = PRIO_LABEL[int(t["priority"])]
        out.append(d)
    return out


def history(conn: sqlite3.Connection, task_id: int, limit: int = 20) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT e.*, u.username FROM events e JOIN users u ON u.tg_user_id = e.actor_id "
        "WHERE e.task_id = ? ORDER BY e.id DESC LIMIT ?",
        (task_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def blockers_of(conn: sqlite3.Connection, task_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT t.id, t.title, t.closed_at, c.name AS column_name FROM links l "
        "JOIN tasks t ON t.id = l.depends_on JOIN columns c ON c.id = t.column_id WHERE l.task_id = ?",
        (task_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def dependents_of(conn: sqlite3.Connection, task_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT t.id, t.title FROM links l JOIN tasks t ON t.id = l.task_id WHERE l.depends_on = ?",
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


# --- напоминания ------------------------------------------------------

DAY_SECONDS = 86400


def due_reminders(
    conn: sqlite3.Connection, ts: int, horizon: int = DAY_SECONDS
) -> list[tuple[dict[str, Any], str]]:
    rows = conn.execute(
        "SELECT t.*, c.name AS column_name FROM tasks t JOIN columns c ON c.id = t.column_id "
        "WHERE t.closed_at IS NULL AND t.due_at IS NOT NULL AND t.due_at <= ? ORDER BY t.due_at",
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
