"""Точка входа: настройки из окружения и команды init / run."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager

from dotenv import load_dotenv

from . import backup, board, boardpic, db, tgnet
from . import bot as bot_layer
from .times import get_tz

DEFAULT_TZ = "Europe/Moscow"


@contextmanager
def database(path: str) -> Iterator[sqlite3.Connection]:
    conn = db.connect(path)
    db.migrate(conn)
    try:
        yield conn
    finally:
        conn.close()


def command_init(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    names = [str(column[1]) for column in board.DEFAULT_COLUMNS]
    print(f"база: {args.database}")
    print("колонки новой доски: " + " → ".join(names))
    print("дальше: /start в чате, затем /add задача")
    return 0


def command_run(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    if not token:
        print("нет TG_BOT_TOKEN в окружении или .env", file=sys.stderr)
        return 2
    state = bot_layer.configure(conn, args.tz)
    try:
        return int(asyncio.run(bot_layer.run_bot(token, state, ticker=not args.once)))
    except KeyboardInterrupt:
        return 0


def command_check(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    """Что видно с этого компьютера: схема, данные, шрифт и путь до Telegram."""
    import socket

    print(f"база: {args.database} · схема v{db.schema_version(conn)}")
    areas = conn.execute("SELECT COUNT(*) FROM areas").fetchone()[0]
    boards = conn.execute("SELECT COUNT(*) FROM boards").fetchone()[0]
    tasks = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    people = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    chats = conn.execute("SELECT COUNT(*) FROM chat_board").fetchone()[0]
    print(
        f"  области: {areas} · доски: {boards} · задачи: {tasks} · люди: {people} · чатов с доской: {chats}"
    )
    print(f"шрифт для картинки борда: {boardpic.font_path() or 'не найден - подписи будут транслитом'}")
    try:
        answers = ", ".join(socket.gethostbyname_ex(tgnet.HOST)[2])
    except OSError as exc:
        answers = f"днс не отвечает: {exc}"
    print(f"днс {tgnet.HOST}: {answers}")
    print(f"прокси: {os.environ.get('TGKANBAN_PROXY') or 'нет'}")
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    if not token:
        print("TG_BOT_TOKEN нет - запускать будет нельзя", file=sys.stderr)
        return 2
    ok, detail = asyncio.run(tgnet.api_check(token))
    print(f"путь до telegram: {'есть' if ok else 'нет'} - {detail}")
    if not os.environ.get("TGKANBAN_PROXY", "").strip():
        for ip, result in asyncio.run(tgnet.probe()):
            print(f"  {ip}: {result}")
    return 0 if ok else 2


def command_backup(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    made = backup.dump(conn, args.dir or backup.BACKUP_DIR, tz=get_tz(args.tz), why="из консоли")
    print(f"копия: {made['path']}")
    for name, count in sorted(made["counts"].items()):
        print(f"  {name}: {count}")
    if made.get("removed"):
        print(f"удалено старых копий: {len(made['removed'])}")
    return 0


def command_restore(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    try:
        made = backup.restore(conn, args.dir)
    except (OSError, ValueError) as exc:
        print(f"не удалось восстановить: {exc}", file=sys.stderr)
        return 2
    print("восстановлено: " + ", ".join(f"{name}: {count}" for name, count in sorted(made.items())))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tgkanban", description="канбан команды в telegram")
    parser.add_argument("--database", default=os.environ.get("TGKANBAN_DB", "tgkanban.db"))
    parser.add_argument("--tz", default=os.environ.get("TGKANBAN_TZ", DEFAULT_TZ))
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="поднять схему").set_defaults(fn=command_init)
    run = sub.add_parser("run", help="слушать чаты")
    run.add_argument("--once", action="store_true", help="один фоновый проход и выход")
    run.set_defaults(fn=command_run)
    sub.add_parser(
        "check", help="что видно с этого ПК: данные, шрифт картинок, путь до Telegram"
    ).set_defaults(fn=command_check)
    bk = sub.add_parser("backup", help="копия досок и задач в файлы")
    bk.add_argument("dir", nargs="?", default="", help="куда класть, по умолчанию TGKANBAN_BACKUP_DIR")
    bk.set_defaults(fn=command_backup)
    rs = sub.add_parser("restore", help="заменить данные из копии (папка снимка или dump.json)")
    rs.add_argument("dir")
    rs.set_defaults(fn=command_restore)
    return parser


def force_utf8() -> None:
    """Windows-консоль иначе падает на стрелках и эмодзи."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    force_utf8()
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if get_tz(args.tz) is None:
        print(f"неизвестный часовой пояс {args.tz}", file=sys.stderr)
        return 2
    with database(args.database) as conn:
        result = args.fn(conn, args)
        return result if isinstance(result, int) else 0
