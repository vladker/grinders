"""Web-слой: Mini App авторизация по подписи initData и данные для борда."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from tgkanban import api, board
from tgkanban import bot as tgbot
from tgkanban.board import (
    add_check,
    add_default_columns,
    create_area,
    create_subtask,
    create_task,
    ensure_user,
    set_due,
)
from tgkanban.db import connect, migrate, tx

TOKEN = "42:TESTTOKEN"  # noqa: S105 — тестовый токен, не секрет
ROOT, ANNA = 1, 2


def initdata(user_id: int, token: str = TOKEN) -> str:
    """Честная подпись WebApp initData — как делает Telegram."""
    payload = {
        "auth_date": str(int(time.time())),
        "query_id": "AAF-test",
        "user": json.dumps({"id": user_id, "first_name": "Test", "username": "test"}),
    }
    check = "\n".join(f"{k}={payload[k]}" for k in sorted(payload))
    secret = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    digest = hmac.new(secret, check.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode({**payload, "hash": digest})


@pytest.fixture
def conn():
    c = connect(":memory:")
    migrate(c)
    for uid, name in ((ROOT, "root"), (ANNA, "anna")):
        ensure_user(c, uid, name, name.title())
    with tx(c):
        area = create_area(c, "Разработка", ROOT)
        c.execute("INSERT INTO boards (area_id, name) VALUES (?, 'Основной')", (area["id"],))
        board_id = c.execute("SELECT id FROM boards WHERE area_id = ?", (area["id"],)).fetchone()["id"]
        add_default_columns(c, board_id)
        c.execute("INSERT INTO chat_board (chat_id, board_id) VALUES (?, ?)", (-100123, board_id))
        task = create_task(c, board_id=board_id, actor_id=ROOT, title="собрать борд", assignee_id=ANNA)
        set_due(c, int(task["id"]), ROOT, int(time.time()) - 100)
        add_check(c, int(task["id"]), "найти колонки")
        create_subtask(c, int(task["id"]), ROOT, "выбрать цвета")
    return c


@pytest.fixture
async def client(conn, monkeypatch):
    monkeypatch.setenv("TG_BOT_TOKEN", TOKEN)
    app = api.create_app(SimpleNamespace(conn=conn))
    async with TestClient(TestServer(app)) as c:
        yield c


async def test_index_serves_the_board(client):
    resp = await client.get("/")
    assert resp.status == 200
    assert "text/html" in resp.headers["Content-Type"]
    assert "tgkanban" in await resp.text()


async def test_data_requires_valid_signature(client):
    assert (await client.get("/api/web/data")).status == 401
    broken = initdata(ROOT).replace("&hash=", "&hush=")
    resp = await client.get("/api/web/data", params={"tma": broken})
    assert resp.status == 401


async def test_web_data_shows_columns_and_rollups(client):
    resp = await client.get("/api/web/data", params={"tma": initdata(ROOT)})
    assert resp.status == 200
    data = await resp.json()
    assert data["me"] == "@root"
    assert data["board"]["name"] == "Основной"
    by_name = {c["name"]: c for c in data["columns"]}
    task = by_name["Очередь"]["tasks"][0]
    assert task["title"] == "собрать борд"
    assert task["late"] is True
    assert task["sub"] == {"total": 1, "done": 0, "planned_min": 0, "spent_min": 0}
    assert task["checks"] == {"total": 1, "done": 0}


async def test_web_task_detail_and_outsider(client):
    task_id = next(
        int(t["id"]) for t in board.board_tasks(conn_of(client), BOARD_REF) if t["title"] == "собрать борд"
    )
    resp = await client.get("/api/web/task", params={"tma": initdata(ROOT), "id": task_id})
    assert resp.status == 200
    d = await resp.json()
    assert d["assignee"] == "@anna"
    assert d["checks"][0]["text"] == "найти колонки"
    assert d["subtasks"][0]["title"] == "выбрать цвета"
    out = await client.get("/api/web/task", params={"tma": initdata(999), "id": task_id})
    assert out.status == 403


async def test_web_task_move_and_archive_via_post(client):
    """P2: перенос между колонками и архив — через POST с той же подписью."""
    task_id = next(
        int(t["id"]) for t in board.board_tasks(conn_of(client), BOARD_REF) if t["title"] == "собрать борд"
    )
    resp = await client.post(
        "/api/web/task", params={"tma": initdata(ROOT)}, json={"action": "move", "id": task_id, "to": "doing"}
    )
    assert resp.status == 200
    assert (await resp.json())["ok"] is True
    t = board.get_task(conn_of(client), task_id)
    assert board.column(conn_of(client), int(t["column_id"]))["slug"] == "doing"

    resp = await client.post(
        "/api/web/task", params={"tma": initdata(ROOT)}, json={"action": "archive", "id": task_id}
    )
    assert resp.status == 200
    assert board.get_task(conn_of(client), task_id)["archived_at"] is not None
    resp = await client.post(
        "/api/web/task",
        params={"tma": initdata(ROOT)},
        json={"action": "archive", "id": task_id, "on": False},
    )
    assert resp.status == 200
    assert board.get_task(conn_of(client), task_id)["archived_at"] is None


async def test_web_task_create_via_post(client):
    conn = conn_of(client)
    board_id = int(board.list_boards(conn, 1)[0]["id"])
    queue = board.pick_column(conn, board_id, "queue")
    resp = await client.post(
        "/api/web/task",
        params={"tma": initdata(ROOT)},
        json={"action": "create", "board": board_id, "column": int(queue["id"]), "title": "через борд"},
    )
    assert resp.status == 200
    new_id = (await resp.json())["id"]
    t = board.get_task(conn, new_id)
    assert int(t["column_id"]) == int(queue["id"])
    assert t["title"] == "через борд"

    bad = await client.post(
        "/api/web/task",
        params={"tma": initdata(ROOT)},
        json={"action": "create", "board": board_id, "title": " "},
    )
    assert bad.status == 400  # пустой заголовок


async def test_web_post_guards(client):
    """Подпись обязательна, чужая область — нет, WIP-лимит не пропускает переполнение."""
    assert (await client.post("/api/web/task", json={"action": "undo"})).status == 401
    task_id = next(
        int(t["id"]) for t in board.board_tasks(conn_of(client), BOARD_REF) if t["title"] == "собрать борд"
    )
    out = await client.post(
        "/api/web/task",
        params={"tma": initdata(999)},
        json={"action": "archive", "id": task_id},
    )
    assert out.status == 403
    conn = conn_of(client)
    board.set_wip(conn, BOARD_REF, "doing", 0, ROOT)
    resp = await client.post(
        "/api/web/task", params={"tma": initdata(ROOT)}, json={"action": "move", "id": task_id, "to": "doing"}
    )
    assert resp.status == 400
    assert "лимит" in (await resp.json())["error"]


async def test_web_edit_actions_via_post(client):
    """P3a: заголовок, описание, приоритет, срок — через POST; конфликт по updated_at."""
    conn = conn_of(client)
    task_id = next(
        int(t["id"]) for t in board.board_tasks(conn, BOARD_REF) if t["title"] == "собрать борд"
    )

    async def edit(**body):
        body.setdefault("id", task_id)
        return await client.post("/api/web/task", params={"tma": initdata(ROOT)}, json=body)

    assert (await edit(action="set_title", text="собрать борд v2")).status == 200
    assert board.get_task(conn, task_id)["title"] == "собрать борд v2"
    assert (await edit(action="set_desc", text="подробности")).status == 200
    assert board.get_task(conn, task_id)["description"] == "подробности"
    assert (await edit(action="set_priority", value=3)).status == 200
    assert int(board.get_task(conn, task_id)["priority"]) == 3
    future = int(time.time()) + 86400
    assert (await edit(action="set_due", value=future)).status == 200
    assert int(board.get_task(conn, task_id)["due_at"]) == future

    # устаревшая метка времени -> 409 и свежее тело карточки
    # (все правки могли уложиться в ту же секунду — берём заведомо неверную метку)
    stale = int(board.get_task(conn, task_id)["updated_at"]) + 7
    resp = await edit(action="set_title", text="устарело", if_updated_at=stale)
    assert resp.status == 409
    fresh = await resp.json()
    assert fresh["conflict"] is True
    assert fresh["task"]["title"] == "собрать борд v2"

    assert (await edit(action="set_title", text=" ")).status == 400
    assert (await edit(action="set_priority", value=9)).status == 400


async def test_public_url_prefers_env_then_tunnel(monkeypatch):
    """Без TGKANBAN_WEB_URL берём адрес, который отдаёт сам cloudflared."""

    async def quick(request: web.Request) -> web.Response:
        return web.Response(text="https://joyful-rain-42.trycloudflare.com/")

    app = web.Application()
    app.router.add_get("/quick-tunnel", quick)
    async with TestServer(app) as server:
        monkeypatch.delenv("TGKANBAN_WEB_URL", raising=False)
        monkeypatch.setattr(api, "TUNNEL_METRICS_PORTS", (server.port,))
        assert await api.public_url() == "https://joyful-rain-42.trycloudflare.com"
        monkeypatch.setenv("TGKANBAN_WEB_URL", "https://msi.tail8f857b.ts.net")
        assert await api.public_url() == "https://msi.tail8f857b.ts.net"


async def test_tunnel_url_reads_metrics_labels(monkeypatch):
    """cloudflared 2026.12 не отдаёт /quick-tunnel — адрес в лейблах /metrics."""

    async def metrics(request: web.Request) -> web.Response:
        return web.Response(
            text='cloudflared_tunnel_user_hostnames_counts'
            '{userHostname="https://flowers-burke-ross.trycloudflare.com"} 1\n'
        )

    app = web.Application()
    app.router.add_get("/metrics", metrics)
    async with TestServer(app) as server:
        monkeypatch.delenv("TGKANBAN_WEB_URL", raising=False)
        monkeypatch.setattr(api, "TUNNEL_METRICS_PORTS", (server.port,))
        assert await api.public_url() == "https://flowers-burke-ross.trycloudflare.com"


async def test_public_url_empty_without_tunnel(monkeypatch):
    monkeypatch.delenv("TGKANBAN_WEB_URL", raising=False)
    monkeypatch.setattr(api, "TUNNEL_METRICS_PORTS", (59999,))
    assert await api.public_url() == ""


async def test_api_host_defaults_to_localhost(monkeypatch):
    """Наружу борд не торчит, пока хост не задан явно."""
    monkeypatch.delenv("TGKANBAN_API_HOST", raising=False)
    assert api.host_from_env() == "127.0.0.1"
    monkeypatch.setenv("TGKANBAN_API_HOST", ANY_HOST)
    assert api.host_from_env() == ANY_HOST


async def test_tunnel_host_env_override(monkeypatch):
    """metrics cloudflared можно искать на другой машине."""
    monkeypatch.delenv("TGKANBAN_TUNNEL_HOST", raising=False)
    assert api.tunnel_host_from_env() == "127.0.0.1"
    monkeypatch.setenv("TGKANBAN_TUNNEL_HOST", "100.76.145.114")
    assert api.tunnel_host_from_env() == "100.76.145.114"


def conn_of(client) -> object:
    return client.app["state"].conn


class _MenuBot:
    """Подставка вместо Bot: ловим, на какой адрес навешивают кнопку борда."""

    def __init__(self) -> None:
        self.targets: list[str] = []

    async def set_chat_menu_button(self, menu_button: object = None) -> None:
        assert menu_button is not None
        self.targets.append(str(menu_button.web_app.url))  # type: ignore[attr-defined]


async def test_menu_button_follows_web_url(conn, monkeypatch):
    """Кнопка «🖥 борд» ставится сама, один раз, и перевешивается при смене адреса."""
    fake = _MenuBot()
    state = SimpleNamespace(conn=conn)
    monkeypatch.delenv("TGKANBAN_WEB_URL", raising=False)
    monkeypatch.setattr(api, "TUNNEL_METRICS_PORTS", (59999,))  # не ловить живой туннель
    await tgbot.ensure_web_menu(fake, state)  # type: ignore[arg-type]
    assert fake.targets == []

    monkeypatch.setenv("TGKANBAN_WEB_URL", "https://msi.tail8f857b.ts.net/")
    await tgbot.ensure_web_menu(fake, state)  # type: ignore[arg-type]
    await tgbot.ensure_web_menu(fake, state)  # type: ignore[arg-type]
    assert fake.targets == ["https://msi.tail8f857b.ts.net"]

    monkeypatch.setenv("TGKANBAN_WEB_URL", "https://joyful-rain-123.trycloudflare.com")
    await tgbot.ensure_web_menu(fake, state)  # type: ignore[arg-type]
    assert fake.targets == ["https://msi.tail8f857b.ts.net", "https://joyful-rain-123.trycloudflare.com"]


BOARD_REF = 1
ANY_HOST = "0.0.0.0"  # noqa: S104 — тут важно, что env читается, а не реальный bind
