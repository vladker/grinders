# Лаин-правило этого репозитория: в докстрингах и строковых литералах не смешивать
# кириллицу и латиницу — линтер считает такие символы «похожими на латиницу».
# Русские пояснения пишем в обычных комментариях со знаком решётки.
"""Слой базы данных: соединение, включённый журнал и миграции с версиями.

Штампы времени — секунды эпохи по всемирному времени. Пояс времени появляется
только в слое отображения, чтобы напоминания не плыли при смене пояса.
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB = "data/kanban.sqlite3"


def now() -> int:
    return int(time.time())


# Таблицы: users, areas, teams, area_members, team_members, invites, boards,
# chat_board, columns, tasks, labels, task_labels, comments, attachments, checks,
# links, events, cards, feeds, undo, board_settings, reminders.
#
# users: о ком мы вообще знаем из Telegram.
# areas: верхний контейнер (борд, команды, роли, ярлыки).
# teams: группа людей внутри области со своей ролью.
# chat_board: один чат = один борд (подход очереди: группа команды и есть доска).
# cards/feeds: сообщения, которые бот должен редактировать при изменениях.
# undo: снимок «до» на каждую мутацию, чтобы работать кнопкой «отменить».
# reminders: одна строка на пару (задача, тип), чтобы не слать напоминание дважды.
_V1 = """
CREATE TABLE users (
    tg_user_id INTEGER PRIMARY KEY,
    username   TEXT,
    full_name  TEXT,
    first_seen INTEGER NOT NULL,
    last_seen  INTEGER NOT NULL
);

CREATE TABLE areas (
    id          INTEGER PRIMARY KEY,
    slug        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    description TEXT,
    owner_id    INTEGER NOT NULL REFERENCES users(tg_user_id),
    archived    INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL
);

CREATE TABLE teams (
    id      INTEGER PRIMARY KEY,
    area_id INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    name    TEXT NOT NULL,
    UNIQUE (area_id, name)
);

CREATE TABLE area_members (
    area_id   INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    user_id   INTEGER NOT NULL REFERENCES users(tg_user_id),
    role      TEXT NOT NULL CHECK (role IN ('owner','admin','manager','member','viewer')),
    joined_at INTEGER NOT NULL,
    PRIMARY KEY (area_id, user_id)
);

CREATE TABLE team_members (
    team_id   INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    user_id   INTEGER NOT NULL REFERENCES users(tg_user_id),
    role      TEXT NOT NULL CHECK (role IN ('admin','manager','member','viewer')),
    joined_at INTEGER NOT NULL,
    PRIMARY KEY (team_id, user_id)
);

CREATE TABLE invites (
    id          INTEGER PRIMARY KEY,
    area_id     INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    team_id     INTEGER REFERENCES teams(id) ON DELETE CASCADE,
    role        TEXT NOT NULL,
    inviter_id  INTEGER NOT NULL REFERENCES users(tg_user_id),
    invitee_id  INTEGER NOT NULL REFERENCES users(tg_user_id),
    status      TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','accepted','declined')),
    created_at  INTEGER NOT NULL,
    answered_at INTEGER,
    UNIQUE (area_id, invitee_id)
);

CREATE TABLE boards (
    id      INTEGER PRIMARY KEY,
    area_id INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    name    TEXT NOT NULL,
    UNIQUE (area_id, name)
);

CREATE TABLE chat_board (
    chat_id  INTEGER PRIMARY KEY,
    board_id INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE
);

CREATE TABLE columns (
    id        INTEGER PRIMARY KEY,
    board_id  INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    name      TEXT NOT NULL,
    slug      TEXT NOT NULL,
    position  INTEGER NOT NULL,
    kind      TEXT NOT NULL CHECK (kind IN ('backlog','queue','doing','blocked','review','done')),
    wip_limit INTEGER,
    is_done   INTEGER NOT NULL DEFAULT 0,
    UNIQUE (board_id, slug)
);

CREATE TABLE tasks (
    id             INTEGER PRIMARY KEY,
    board_id       INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    column_id      INTEGER NOT NULL REFERENCES columns(id),
    title          TEXT NOT NULL,
    notes          TEXT,
    priority       INTEGER NOT NULL DEFAULT 1 CHECK (priority BETWEEN 0 AND 3),
    assignee_id    INTEGER REFERENCES users(tg_user_id),
    created_by     INTEGER NOT NULL REFERENCES users(tg_user_id),
    due_at         INTEGER,
    blocked_reason TEXT,
    position       REAL NOT NULL,
    created_at     INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL,
    closed_at      INTEGER
);
CREATE INDEX idx_tasks_column ON tasks (column_id, position);
CREATE INDEX idx_tasks_open ON tasks (board_id, closed_at);

CREATE TABLE labels (
    id      INTEGER PRIMARY KEY,
    area_id INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    name    TEXT NOT NULL,
    color   TEXT NOT NULL DEFAULT '⚪',
    UNIQUE (area_id, name)
);

CREATE TABLE task_labels (
    task_id  INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    label_id INTEGER NOT NULL REFERENCES labels(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, label_id)
);

CREATE TABLE comments (
    id         INTEGER PRIMARY KEY,
    task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    author_id  INTEGER NOT NULL REFERENCES users(tg_user_id),
    body       TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE attachments (
    id         INTEGER PRIMARY KEY,
    task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    file_id    TEXT NOT NULL,
    kind       TEXT NOT NULL,
    caption    TEXT,
    created_by INTEGER NOT NULL REFERENCES users(tg_user_id),
    created_at INTEGER NOT NULL
);

CREATE TABLE checks (
    id       INTEGER PRIMARY KEY,
    task_id  INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    text     TEXT NOT NULL,
    done     INTEGER NOT NULL DEFAULT 0,
    position INTEGER NOT NULL
);

CREATE TABLE links (
    id         INTEGER PRIMARY KEY,
    task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    depends_on INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    UNIQUE (task_id, depends_on)
);

CREATE TABLE events (
    id         INTEGER PRIMARY KEY,
    task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    actor_id   INTEGER NOT NULL REFERENCES users(tg_user_id),
    action     TEXT NOT NULL,
    detail     TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX idx_events_task ON events (task_id, id);

-- Сообщения-карточки задачи, чтобы редактировать их при любом изменении.
CREATE TABLE cards (
    task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    PRIMARY KEY (task_id, chat_id, message_id)
);

-- Закреплённые ленты колонок (живая доска в чате).
CREATE TABLE feeds (
    id         INTEGER PRIMARY KEY,
    board_id   INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    column_id  INTEGER NOT NULL REFERENCES columns(id) ON DELETE CASCADE,
    UNIQUE (chat_id, message_id)
);

CREATE TABLE undo (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    before     TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    undone     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE board_settings (
    board_id INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    key      TEXT NOT NULL,
    value    TEXT NOT NULL,
    PRIMARY KEY (board_id, key)
);

CREATE TABLE reminders (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    kind    TEXT NOT NULL,
    sent_at INTEGER NOT NULL,
    PRIMARY KEY (task_id, kind)
);
"""

# v2: приглашение по @username (человек мог ещё не писать боту),
# ссылка на задачу вместо сырого номера и состояние «меню ждёт ввод».
_V2 = """
CREATE TABLE invites_new (
    id               INTEGER PRIMARY KEY,
    area_id          INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    team_id          INTEGER REFERENCES teams(id) ON DELETE CASCADE,
    role             TEXT NOT NULL,
    inviter_id       INTEGER NOT NULL REFERENCES users(tg_user_id),
    invitee_id       INTEGER REFERENCES users(tg_user_id),
    invitee_username TEXT,
    status           TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','accepted','declined')),
    created_at       INTEGER NOT NULL,
    answered_at      INTEGER,
    UNIQUE (area_id, invitee_id),
    UNIQUE (area_id, invitee_username)
);
INSERT INTO invites_new (id, area_id, team_id, role, inviter_id, invitee_id, status, created_at, answered_at)
    SELECT id, area_id, team_id, role, inviter_id, invitee_id, status, created_at, answered_at FROM invites;
DROP TABLE invites;
ALTER TABLE invites_new RENAME TO invites;

-- На какой вопрос меню отвечает человек текстом; живёт между сообщениями.
CREATE TABLE flows (
    chat_id    INTEGER PRIMARY KEY,
    action     TEXT NOT NULL,
    arg        TEXT,
    updated_at INTEGER NOT NULL
);
"""

# v3: лента умеет показывать не только колонку (мои задачи по сроку/статусам),
# плюс настройки уровня бота (автобэкап).
_V3 = """
ALTER TABLE feeds ADD COLUMN mode TEXT NOT NULL DEFAULT 'column';
ALTER TABLE feeds ADD COLUMN owner_id INTEGER REFERENCES users(tg_user_id);

CREATE TABLE settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
"""

# v4: тема как сущность (её выбирают в шаблоне задачи), описание задачи,
# канал, куда сдаётся результат, и помощники исполнителя.
_V4 = """
CREATE TABLE themes (
    id         INTEGER PRIMARY KEY,
    area_id    INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    title      TEXT NOT NULL,
    notes      TEXT,
    status     TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
    creator_id INTEGER REFERENCES users(tg_user_id),
    created_at INTEGER NOT NULL,
    closed_at  INTEGER,
    asked_at   INTEGER,
    UNIQUE (area_id, title)
);

CREATE TABLE task_helpers (
    task_id  INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    user_id  INTEGER NOT NULL REFERENCES users(tg_user_id) ON DELETE CASCADE,
    added_by INTEGER REFERENCES users(tg_user_id),
    added_at INTEGER NOT NULL,
    PRIMARY KEY (task_id, user_id)
);

ALTER TABLE tasks ADD COLUMN theme_id INTEGER REFERENCES themes(id) ON DELETE SET NULL;
ALTER TABLE tasks ADD COLUMN description TEXT;
ALTER TABLE tasks ADD COLUMN result_channel TEXT;

CREATE INDEX idx_tasks_theme ON tasks(theme_id);
CREATE INDEX idx_themes_area ON themes(area_id, status);
"""

MIGRATIONS: tuple[tuple[int, str], ...] = ((1, _V1), (2, _V2), (3, _V3), (4, _V4))


def connect(path: str | os.PathLike[str] = DEFAULT_DB) -> sqlite3.Connection:
    p = Path(path)
    if str(p) != ":memory:":
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), isolation_level=None)  # транзакции вручную через tx()
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ).fetchone()
    if row is None:
        return 0
    return int(conn.execute("SELECT MAX(v) FROM schema_version").fetchone()[0] or 0)


def migrate(conn: sqlite3.Connection) -> int:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version (v INTEGER PRIMARY KEY, applied_at INTEGER NOT NULL)"
    )
    done = {int(r[0]) for r in conn.execute("SELECT v FROM schema_version")}
    for version, sql in MIGRATIONS:
        if version in done:
            continue
        conn.executescript(sql)
        conn.execute("INSERT INTO schema_version (v, applied_at) VALUES (?, ?)", (version, now()))
    return schema_version(conn)


@contextmanager
def tx(conn: sqlite3.Connection) -> Generator[None, None, None]:
    """Операция атомарна: либо все записи борда, либо ничего."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
