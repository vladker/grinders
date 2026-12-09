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

from . import board, db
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
        return int(args.fn(conn, args))
