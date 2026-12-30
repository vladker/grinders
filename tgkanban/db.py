# Лаин-правило этого репозитория: в докстрингах и строковых литералах не смешивать
# кириллицу и латиницу — линтер считает такие символы «похожими на латиницу».
# Русские пояснения пишем в обычных комментариях со знаком решётки.
"""Слой базы данных: соединение, включённый журнал и миграции с версиями.

Штампы времени — секунды эпохи по всемирному времени. Пояс времени появляется
только в слое отображения, чтобы напоминания не плыли при смене пояса.
"""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB = "data/kanban.sqlite3"


def att_dir() -> Path:
    # Папка сохранённых вложений; тесты переопределяют её через окружение.
    return Path(os.environ.get("TGKANBAN_ATT_DIR", "data/att"))


def save_file(data: bytes, name: str) -> Path:
    """Сохраняет байты вложений рядом с базой — чтобы их можно было перечитать."""
    d = att_dir()
    d.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]", "", str(name))[:120] or "file"
    path = d / f"{secrets.token_hex(4)}_{safe}"
    path.write_bytes(data)
    return path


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
    -- без ссылки на tasks: снимок должен переживать удаление задачи
    task_id    INTEGER NOT NULL,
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

# v5: жизненный цикл сущностей. Полное описание — docs/LIFECYCLE.md.
#
# task_types: чем является запись (работа, баг, исследование…), тип по умолчанию.
# task_links: типизированные связи между задачами (blocks, relates, duplicates…).
# task_participants: участники задачи с ролью; создаются при создании задачи.
# task_events/flow_transitions: события задачи и разрешённые переходы статуса.
# task_views: сохранённые фильтры (сообщение-лента — это view).
# templates: форма создания задачи и структура доски по умолчанию.
# notifications: очередь доставки, отдельная от события; retry/dead-letter.
# webhooks/webhook_deliveries: внешняя доставка событий.
# audit_log: системный журнал — что изменилось, кем и когда.
# api_keys: доступ для внешних систем, права, срок, отзыв.
# bot_commands: публичные команды меню и права на них.
# settings_scoped: настройки пользователя, чата, области и борда.
# retention_policies: срок жизни данных и что происходит по истечении.
_V5 = """
CREATE TABLE task_types (
    id          INTEGER PRIMARY KEY,
    area_id     INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    slug        TEXT NOT NULL CHECK (slug = lower(slug)),
    name        TEXT NOT NULL,
    is_default  INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL,
    archived_at INTEGER,
    UNIQUE (area_id, slug)
);

CREATE TABLE task_links (
    id          INTEGER PRIMARY KEY,
    from_task   INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    to_task     INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL CHECK (kind IN ('blocks','relates','duplicates','parent','follows')),
    from_role   TEXT NOT NULL DEFAULT 'source',
    to_role     TEXT NOT NULL DEFAULT 'target',
    note        TEXT,
    created_by  INTEGER NOT NULL REFERENCES users(tg_user_id),
    created_at  INTEGER NOT NULL,
    closed_at   INTEGER,
    UNIQUE (from_task, to_task, kind)
);

CREATE TABLE task_participants (
    task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    user_id    INTEGER NOT NULL REFERENCES users(tg_user_id) ON DELETE CASCADE,
    role       TEXT NOT NULL CHECK (role IN ('owner','executor','helper','watcher','requester')),
    added_by   INTEGER REFERENCES users(tg_user_id),
    added_at   INTEGER NOT NULL,
    removed_at INTEGER,
    notified   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (task_id, user_id)
);

CREATE TABLE flow_transitions (
    id         INTEGER PRIMARY KEY,
    board_id   INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    from_column INTEGER NOT NULL REFERENCES columns(id) ON DELETE CASCADE,
    to_column  INTEGER NOT NULL REFERENCES columns(id) ON DELETE CASCADE,
    role       TEXT NOT NULL CHECK (role IN ('owner','executor','helper','watcher','requester')),
    action     TEXT NOT NULL CHECK (action IN ('create','move','close','archive')),
    created_at INTEGER NOT NULL,
    UNIQUE (board_id, from_column, to_column, role, action)
);

CREATE TABLE task_views (
    id          INTEGER PRIMARY KEY,
    area_id     INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    board_id    INTEGER REFERENCES boards(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    owner_id    INTEGER NOT NULL REFERENCES users(tg_user_id),
    scope       TEXT NOT NULL DEFAULT 'personal' CHECK (scope IN ('personal','board','team')),
    filters     TEXT NOT NULL,
    sort        TEXT NOT NULL DEFAULT 'position',
    row_limit   INTEGER NOT NULL DEFAULT 50,
    is_default  INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL,
    last_used_at INTEGER,
    archived_at INTEGER,
    UNIQUE (area_id, name)
);

CREATE TABLE view_shares (
    view_id   INTEGER NOT NULL REFERENCES task_views(id) ON DELETE CASCADE,
    user_id   INTEGER NOT NULL REFERENCES users(tg_user_id) ON DELETE CASCADE,
    role      TEXT NOT NULL DEFAULT 'view' CHECK (role IN ('view','edit')),
    shared_at INTEGER NOT NULL,
    PRIMARY KEY (view_id, user_id)
);

CREATE TABLE templates (
    id         INTEGER PRIMARY KEY,
    area_id    INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    type_id    INTEGER REFERENCES task_types(id) ON DELETE SET NULL,
    name       TEXT NOT NULL,
    fields     TEXT NOT NULL,
    structure  TEXT,
    is_default INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER NOT NULL REFERENCES users(tg_user_id),
    created_at INTEGER NOT NULL,
    archived_at INTEGER,
    UNIQUE (area_id, name)
);

CREATE TABLE notifications (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(tg_user_id) ON DELETE CASCADE,
    chat_id    INTEGER,
    task_id    INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    payload    TEXT NOT NULL,
    channel    TEXT NOT NULL DEFAULT 'telegram' CHECK (channel IN ('telegram','email','webhook')),
    status     TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','sent','skipped','failed')),
    created_at INTEGER NOT NULL,
    sent_at    INTEGER,
    attempts   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_notifications_pending ON notifications (status, created_at);

CREATE TABLE webhooks (
    id         INTEGER PRIMARY KEY,
    area_id    INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    board_id   INTEGER REFERENCES boards(id) ON DELETE CASCADE,
    url        TEXT NOT NULL,
    secret     TEXT,
    events     TEXT NOT NULL DEFAULT '*',
    mode       TEXT NOT NULL DEFAULT 'tasks' CHECK (mode IN ('tasks','boards')),
    created_by INTEGER NOT NULL REFERENCES users(tg_user_id),
    created_at INTEGER NOT NULL,
    disabled_at INTEGER
);

CREATE TABLE webhook_deliveries (
    id             INTEGER PRIMARY KEY,
    webhook_id     INTEGER NOT NULL REFERENCES webhooks(id) ON DELETE CASCADE,
    task_id        INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
    event          TEXT NOT NULL,
    payload        TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','sent','failed','dead_letter')),
    attempts       INTEGER NOT NULL DEFAULT 0,
    last_error     TEXT,
    created_at     INTEGER NOT NULL,
    sent_at        INTEGER,
    next_attempt_at INTEGER
);
CREATE INDEX idx_webhook_deliveries ON webhook_deliveries (status, next_attempt_at);

CREATE TABLE audit_log (
    id           INTEGER PRIMARY KEY,
    area_id      INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    board_id     INTEGER REFERENCES boards(id) ON DELETE CASCADE,
    user_id      INTEGER REFERENCES users(tg_user_id),
    action       TEXT NOT NULL,
    target_type  TEXT NOT NULL,
    target_id    INTEGER,
    before       TEXT,
    after        TEXT,
    created_at   INTEGER NOT NULL
);
CREATE INDEX idx_audit_area ON audit_log (area_id, created_at);

CREATE TABLE api_keys (
    id           INTEGER PRIMARY KEY,
    area_id      INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    key_hash     TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    scopes       TEXT NOT NULL DEFAULT 'read',
    created_by   INTEGER NOT NULL REFERENCES users(tg_user_id),
    created_at   INTEGER NOT NULL,
    expires_at   INTEGER,
    last_used_at INTEGER,
    revoked_at   INTEGER
);

CREATE TABLE bot_commands (
    id          INTEGER PRIMARY KEY,
    scope       TEXT NOT NULL CHECK (scope IN ('global','area','board')),
    scope_id    INTEGER,
    command     TEXT NOT NULL,
    description TEXT NOT NULL,
    role        TEXT,
    is_active   INTEGER NOT NULL DEFAULT 1,
    created_at  INTEGER NOT NULL,
    UNIQUE (scope, scope_id, command)
);

CREATE TABLE settings_scoped (
    scope      TEXT NOT NULL CHECK (scope IN ('global','user','group','area','board')),
    scope_id   INTEGER NOT NULL,
    key        TEXT NOT NULL,
    value      TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (scope, scope_id, key)
);

CREATE TABLE retention_policies (
    id         INTEGER PRIMARY KEY,
    scope      TEXT NOT NULL CHECK (scope IN ('global','area','board')),
    scope_id   INTEGER NOT NULL,
    target     TEXT NOT NULL,
    days       INTEGER NOT NULL,
    on_expire  TEXT NOT NULL CHECK (on_expire IN ('delete','archive','keep')),
    created_at INTEGER NOT NULL,
    UNIQUE (scope, scope_id, target)
);

CREATE TABLE teams_full (
    id          INTEGER PRIMARY KEY,
    area_id     INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    slug        TEXT NOT NULL CHECK (slug = lower(slug)),
    name        TEXT NOT NULL,
    purpose     TEXT,
    parent_id   INTEGER REFERENCES teams(id) ON DELETE SET NULL,
    visibility  TEXT NOT NULL DEFAULT 'team' CHECK (visibility IN ('private','team','area','public')),
    created_by  INTEGER NOT NULL REFERENCES users(tg_user_id),
    created_at  INTEGER NOT NULL,
    archived_at INTEGER,
    UNIQUE (area_id, slug)
);
INSERT INTO teams_full (id, area_id, slug, name, visibility, created_by, created_at)
    SELECT id, area_id, lower(replace(name, ' ', '-')), name, 'team',
           (SELECT owner_id FROM areas WHERE areas.id = teams.area_id), strftime('%s','now')
    FROM teams;
DROP TABLE teams;
ALTER TABLE teams_full RENAME TO teams;

-- Участник и член команды: строка остаётся как история, выход отмечает left_at.
ALTER TABLE area_members ADD COLUMN left_at INTEGER;
ALTER TABLE team_members ADD COLUMN left_at INTEGER;

-- Ярлык: различаем тот, что появился сам (#tag), и тот, что создали явно.
ALTER TABLE labels ADD COLUMN explicit INTEGER NOT NULL DEFAULT 0;

-- Пункт чек-листа принадлежит тому, кто его добавил (§10, delete own).
ALTER TABLE checks ADD COLUMN created_by INTEGER REFERENCES users(tg_user_id);

-- Карточка: время появления сообщения — смотритель по политикe чистит старые.
ALTER TABLE cards ADD COLUMN created_at INTEGER;
UPDATE cards SET created_at = strftime('%s','now') WHERE created_at IS NULL;

-- Задача: тип и archived; доска: дефолтное представление; область: видимость.
ALTER TABLE tasks ADD COLUMN type_id INTEGER REFERENCES task_types(id) ON DELETE SET NULL;
ALTER TABLE tasks ADD COLUMN archived_at INTEGER;
ALTER TABLE boards ADD COLUMN default_view INTEGER REFERENCES task_views(id) ON DELETE SET NULL;
ALTER TABLE areas ADD COLUMN visibility TEXT NOT NULL DEFAULT 'private'
    CHECK (visibility IN ('private','members','public'));
ALTER TABLE boards ADD COLUMN visibility TEXT NOT NULL DEFAULT 'area'
    CHECK (visibility IN ('private','team','area','public'));
ALTER TABLE boards ADD COLUMN archived_at INTEGER;

CREATE INDEX idx_tasks_type ON tasks (board_id, type_id);
CREATE INDEX idx_tasks_archived ON tasks (board_id, archived_at);
CREATE INDEX idx_links_to ON task_links (to_task, kind);
CREATE INDEX idx_participants_user ON task_participants (user_id, role);
CREATE INDEX idx_events_area ON events (task_id, created_at);

-- Участник создаётся вместе с задачей: автор — owner, исполнитель — executor,
-- помощники — helper. Существующие задачи заполняются тем, что уже есть.
INSERT OR IGNORE INTO task_participants (task_id, user_id, role, added_by, added_at)
    SELECT id, created_by, 'owner', created_by, created_at FROM tasks;
INSERT OR IGNORE INTO task_participants (task_id, user_id, role, added_by, added_at)
    SELECT t.id, t.assignee_id, 'executor', t.created_by, t.updated_at
    FROM tasks t WHERE t.assignee_id IS NOT NULL;
INSERT OR IGNORE INTO task_participants (task_id, user_id, role, added_by, added_at)
    SELECT h.task_id, h.user_id, 'helper', h.added_by, h.added_at FROM task_helpers h;

-- Тип по умолчанию для каждой области: «задача».
INSERT OR IGNORE INTO task_types (area_id, slug, name, is_default, created_at)
    SELECT id, 'task', 'задача', 1, created_at FROM areas;

-- Значения по умолчанию для политик хранения задаёт код (lifecycle.DEFAULTS),
-- миграция не должна ничего придумывать за пользователя.

-- Undo: снимок должен переживать удаление задачи, поэтому каскад снимаем
-- перестройкой таблицы.
CREATE TABLE undo_v5 (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    task_id    INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    before     TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    undone     INTEGER NOT NULL DEFAULT 0
);
INSERT INTO undo_v5 (id, user_id, task_id, kind, before, created_at, undone)
    SELECT id, user_id, task_id, kind, before, created_at, undone FROM undo;
DROP TABLE undo;
ALTER TABLE undo_v5 RENAME TO undo;
"""

# v6 собираем целиком: повторы, вехи тем, учёт времени и отпуск — одна перестройка.
_V6 = """
-- Повторяющиеся задачи: правило повтора и время следующего экземпляра.
ALTER TABLE tasks ADD COLUMN recurrence TEXT;
ALTER TABLE tasks ADD COLUMN recurrence_next INTEGER;

-- Веха: срок у темы — команды планируют именно датами.
ALTER TABLE themes ADD COLUMN due_at INTEGER;

-- Оценка и фактическое время на задаче.
ALTER TABLE tasks ADD COLUMN planned_min INTEGER;
ALTER TABLE tasks ADD COLUMN spent_min INTEGER;

-- Отпуск участника: в это время его не назначают напоминания и очередь.
ALTER TABLE area_members ADD COLUMN vacation INTEGER NOT NULL DEFAULT 0;
"""

# v7: заказчик приёмки — без него задача в done не пускает.
_V7 = """
ALTER TABLE tasks ADD COLUMN accept_by_id INTEGER REFERENCES users(tg_user_id) ON DELETE SET NULL;
"""

# v8: гостевая ссылка на борд — токен, по нему входят наблюдателем.
_V8 = """
ALTER TABLE boards ADD COLUMN guest_token TEXT;
"""

_V9 = """
CREATE TABLE IF NOT EXISTS watchers (
    task_id   INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    user_id   INTEGER NOT NULL REFERENCES users(tg_user_id) ON DELETE CASCADE,
    added_at  INTEGER NOT NULL,
    PRIMARY KEY (task_id, user_id)
);
"""

# v10: подзадачи — мелкая работа под родительской задачей. На доске, в сводках
# и загрузке считается только родитель: труд и статусы детей сворачиваются в него.
_V10 = """
ALTER TABLE tasks ADD COLUMN parent_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_id);
"""

# v11: роль «проситель» — заказчик работы: заводит задачи и назначает исполнителей,
# но не двигает чужие дела. Пересоздаём area_members из-за CHECK на список ролей.
_V11 = """
CREATE TABLE area_members_new (
    area_id   INTEGER NOT NULL REFERENCES areas(id) ON DELETE CASCADE,
    user_id   INTEGER NOT NULL REFERENCES users(tg_user_id) ON DELETE CASCADE,
    role      TEXT NOT NULL
        CHECK (role IN ('owner','admin','manager','member','requester','viewer')),
    joined_at INTEGER NOT NULL,
    left_at   INTEGER,
    vacation  INTEGER NOT NULL DEFAULT 0
);
INSERT INTO area_members_new (area_id, user_id, role, joined_at, left_at, vacation)
    SELECT area_id, user_id, role, joined_at, left_at, vacation FROM area_members;
DROP TABLE area_members;
ALTER TABLE area_members_new RENAME TO area_members;
"""

# v12: поля проектного плана (гантт): старт, длительность в рабочих днях,
# лаг у связи «ждёт». calc_start/calc_finish появятся вместе с планировщиком.
_V12 = """
ALTER TABLE tasks ADD COLUMN start_at INTEGER;
ALTER TABLE tasks ADD COLUMN duration_days INTEGER;
ALTER TABLE links ADD COLUMN lag_days INTEGER NOT NULL DEFAULT 0;
"""

# v13: вложения сохраняются файлами в data/att, текст с распознавания хранится
# рядом — «распознать» делает текст, а вставка в описание — отдельное действие.
_V13 = """
ALTER TABLE attachments ADD COLUMN local_path TEXT;
ALTER TABLE attachments ADD COLUMN ocr_text TEXT;
"""

# v14: расчёт планировщика (G1). Ручные поля v12 остаются как заданные человеком:
# старт — ограничение «не ранее», длительность — рабочие дни. Calc — результат
# расстановки по связям, его показывает борд; пустые поля значат «плана нет».
_V14 = """
ALTER TABLE tasks ADD COLUMN calc_start INTEGER;
ALTER TABLE tasks ADD COLUMN calc_finish INTEGER;
CREATE INDEX IF NOT EXISTS idx_tasks_calc ON tasks(board_id, calc_start);
"""

# v15: бейзлайн (G3) — снимок расчёта на момент фиксации; отклонение считается
# как разница между текущим расчётом и снимком.
_V15 = """
ALTER TABLE tasks ADD COLUMN baseline_start INTEGER;
ALTER TABLE tasks ADD COLUMN baseline_finish INTEGER;
"""

MIGRATIONS: tuple[tuple[int, str], ...] = (
    (1, _V1), (2, _V2), (3, _V3), (4, _V4), (5, _V5), (6, _V6), (7, _V7), (8, _V8), (9, _V9),
    (10, _V10), (11, _V11), (12, _V12), (13, _V13), (14, _V14), (15, _V15),
)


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
