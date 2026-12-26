"""Резервные копии досок и задач: горячая копия базы, читаемый дамп, восстановление.

Бэкап кладёт в одну папку:
  tgkanban.sqlite  — целая база, её можно просто открыть;
  dump.json        — все таблицыborдами, чтобы восстановить в другую базу;
  board-<id>-<имя>.csv / .json — борд человеческим языком, без бота;
  manifest.json    — счётчики и sha256 файлов.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import board
from .db import now, tx

# Куда класть копии и сколько их держать.
BACKUP_DIR = os.environ.get("TGKANBAN_BACKUP_DIR", "backups")
KEEP = int(os.environ.get("TGKANBAN_KEEP", "14"))
BACKUP_AT = "backup_at"
BACKUP_LAST = "backup_last"

# Удаляем от детей к родителям; вставляем в обратном порядке.
TABLES: tuple[str, ...] = (
    "reminders",
    "undo",
    "feeds",
    "cards",
    "events",
    "links",
    "checks",
    "attachments",
    "comments",
    "task_labels",
    "labels",
    "tasks",
    "chat_board",
    "columns",
    "boards",
    "invites",
    "team_members",
    "area_members",
    "teams",
    "areas",
    "flows",
)
CSV_FIELDS = ("id", "title", "column", "priority", "assignee", "labels", "due_at", "created_at", "closed_at")
HOWTO = (
    "Как восстановить:\n"
    "  1) останови бота;\n"
    "  2) сделай копию текущей базы на всякий случай;\n"
    "  3) uv run python -m tgkanban restore <эта папка>\n"
    "     (нужен тот же TGKANBAN_DB, что в .env);\n"
    "  4) запусти бота заново.\n\n"
    "Можно просто открыть tgkanban.sqlite любым sqlite-клиентом.\n"
)


def table_rows(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    out = {t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]) for t in TABLES}
    out["users"] = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
    return out


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, value, now()),
    )


def _slug(name: str) -> str:
    keep = [ch if ch.isalnum() else "-" for ch in name.lower()]
    return ("".join(keep).strip("-") or "board")[:40]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def board_structure(conn: sqlite3.Connection, board_id: int) -> dict[str, Any]:
    info = board.board_info(conn, board_id)
    columns = []
    for column in board.columns_of(conn, board_id):
        tasks = board.column_tasks(conn, int(column["id"]), only_open=False, include_archived=True)
        for task in tasks:
            task["labels"] = board.labels_of(conn, int(task["id"]))
            task["assignee"] = board.display_name(conn, task["assignee_id"])
            task["checks"] = board.checks_of(conn, int(task["id"]))
            task["notes"] = board.notes_of(conn, int(task["id"]))
        columns.append(
            {"name": column["name"], "slug": column["slug"], "wip_limit": column["wip_limit"], "tasks": tasks}
        )
    info["columns"] = columns
    return info


def dump(
    conn: sqlite3.Connection,
    out_dir: str | Path,
    *,
    tz: ZoneInfo | None = None,
    keep: int = 14,
    why: str = "вручную",
) -> dict[str, Any]:
    """Одна папка = один снимок. Старые снимки за пределами keep удаляются."""
    moment = datetime.now(tz) if tz else datetime.now()
    target = Path(out_dir) / moment.strftime("%Y-%m-%d-%H%M%S")
    target.mkdir(parents=True, exist_ok=True)

    dst = sqlite3.connect(str(target / "tgkanban.sqlite"))
    try:
        conn.backup(dst)
    finally:
        dst.close()

    data = {table: table_rows(conn, table) for table in TABLES}
    data["users"] = table_rows(conn, "users")
    (target / "dump.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8"
    )

    for row in conn.execute("SELECT id, name FROM boards ORDER BY id"):
        board_id, name = int(row["id"]), str(row["name"])
        stem = f"board-{board_id}-{_slug(name)}"
        with (target / f"{stem}.csv").open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(CSV_FIELDS), delimiter=";", lineterminator="\r\n")
            writer.writeheader()
            for task in board.export_rows(conn, board_id):
                writer.writerow({key: task.get(key) for key in CSV_FIELDS})
        (target / f"{stem}.json").write_text(
            json.dumps(board_structure(conn, board_id), ensure_ascii=False, indent=1, default=str),
            encoding="utf-8",
        )

    files = {p.name: _sha256(p) for p in sorted(target.iterdir()) if p.is_file()}
    manifest = {
        "created_at": int(moment.timestamp()),
        "created": moment.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "why": why,
        "counts": counts(conn),
        "files": files,
    }
    (target / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    (target / "ВОССТАНОВЛЕНИЕ.txt").write_text(HOWTO, encoding="utf-8")
    manifest["path"] = str(target)
    manifest["removed"] = prune(target.parent, keep)
    return manifest


def prune(root: Path, keep: int) -> list[str]:
    """Держим только последние keep папок; старые удаляем целиком."""
    dirs = sorted([p for p in root.iterdir() if p.is_dir()], key=lambda p: p.name)
    removed: list[str] = []
    while len(dirs) > keep:
        old = dirs.pop(0)
        shutil.rmtree(old, ignore_errors=True)
        removed.append(old.name)
    return removed


def list_backups(root: str | Path) -> list[dict[str, Any]]:
    found = []
    base = Path(root)
    if not base.exists():
        return found
    for item in sorted(base.iterdir(), reverse=True):
        manifest = item / "manifest.json"
        if manifest.exists():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            data["dir"] = item.name
            data["tasks"] = data.get("counts", {}).get("tasks", 0)
            found.append(data)
    return found


def restore(conn: sqlite3.Connection, path: str | Path) -> dict[str, int]:
    """Из папки бэкапа (или dump.json) — в текущую базу, одной транзакцией."""
    source = Path(path)
    if source.is_dir():
        source = source / "dump.json"
    data = json.loads(source.read_text(encoding="utf-8"))
    done: dict[str, int] = {}
    with tx(conn):
        for table in TABLES:
            conn.execute(f"DELETE FROM {table}")
        for table in ["users", *reversed(TABLES)]:
            rows = data.get(table, [])
            for row in rows:
                columns = list(row)
                marks = ", ".join("?" * len(columns))
                conn.execute(
                    f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) VALUES ({marks})",
                    [row[name] for name in columns],
                )
            done[table] = len(rows)
    return done


def wipe(conn: sqlite3.Connection, *, keep_users: bool = True) -> dict[str, int]:
    """«Потоп»: всё с нуля, люди остаются, чтобы не звать их заново."""
    out: dict[str, int] = {}
    with tx(conn):
        for table in TABLES:
            out[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            conn.execute(f"DELETE FROM {table}")
        if not keep_users:
            out["users"] = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
            conn.execute("DELETE FROM users")
    return out
