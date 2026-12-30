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

from tgkanban import api, board, ocr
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
BOARD_REF = 1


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
        c.execute(
            "INSERT INTO area_members (area_id, user_id, role, joined_at) VALUES (?, ?, 'member', ?)",
            (area["id"], ANNA, int(time.time())),
        )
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
    resp = await client.get("/api/web/data", params={"tma": initdata(ROOT), "board": BOARD_REF})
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


async def test_web_data_carries_pickers(client):
    """Справочники области для пикеров модалки: люди, роли, словари."""
    resp = await client.get("/api/web/data", params={"tma": initdata(ROOT), "board": BOARD_REF})
    data = await resp.json()
    assert data["me_id"] == ROOT
    assert data["role"] == "owner"
    assert {m["name"] for m in data["members"]} == {"@root", "@anna"}
    for key in ("labels", "types", "themes"):
        assert isinstance(data[key], list)
    assert data["can"]["attach"] is True


async def test_personal_board_is_first_in_the_picker(client):
    """Личная доска есть априори и открывается первой; общая остаётся по id."""
    resp = await client.get("/api/web/data", params={"tma": initdata(ROOT)})
    assert resp.status == 200
    data = await resp.json()
    assert data["board"]["name"] == "Личная"
    assert data["board"].get("personal") is True
    assert data["role"] == "owner"
    assert next(b["id"] for b in data["boards"]) == data["board"]["id"]
    # общий борд никуда не делся: он по-прежнему открывается по id
    shared = await (
        await client.get("/api/web/data", params={"tma": initdata(ROOT), "board": BOARD_REF})
    ).json()
    assert shared["board"]["name"] == "Основной"
    assert shared["board"].get("personal") is None
    assert any(b["id"] == BOARD_REF for b in shared["boards"])


async def test_web_people_and_roles_are_the_creators_right(client):
    """Приглашает и роли назначает только создатель области; роли видны в справочнике."""
    conn = conn_of(client)
    area_id = board.area_for_board(conn, BOARD_REF)

    async def post(user_id: int, **body):
        return await client.post("/api/web/task", params={"tma": initdata(user_id)}, json=body)

    data = await (
        await client.get("/api/web/data", params={"tma": initdata(ROOT), "board": BOARD_REF})
    ).json()
    assert data["can"]["members"] is True
    assert data["can"]["roles"] is True
    assert {m["role"] for m in data["members"]} == {"owner", "member"}
    assert next(m for m in data["members"] if m["id"] == ANNA)["role_label"] == "участник"

    resp = await post(ROOT, action="invite", area=area_id, username="petrov", role="member")
    assert resp.status == 200
    assert (await resp.json())["invite"]["role"] == "member"
    # участник ни зовёт, ни назначает
    assert (await post(ANNA, action="invite", area=area_id, username="petrov", role="member")).status == 403
    assert (await post(ANNA, action="role_set", area=area_id, user=ROOT, role="member")).status == 403

    resp = await post(ROOT, action="role_set", area=area_id, user=ANNA, role="admin")
    assert resp.status == 200
    assert (await resp.json())["role_label"] == "админ"
    assert board.role_of(conn, ANNA, area_id) == "admin"
    resp = await post(ROOT, action="kick", area=area_id, user=ANNA)
    assert resp.status == 200
    assert (await resp.json())["was"] == "admin"
    assert board.role_of(conn, ANNA, area_id) is None


async def test_web_parity_actions_via_post(client):
    """Все карточные действия бота доступны из борда: люди, чек-листы, метки,
    заметки, подзадачи, зависимости, оценки, повтор, блок, копирование, удаление."""
    conn = conn_of(client)
    task_id = next(
        int(t["id"]) for t in board.board_tasks(conn, BOARD_REF) if t["title"] == "собрать борд"
    )

    async def post(**body):
        body.setdefault("id", task_id)
        return await client.post("/api/web/task", params={"tma": initdata(ROOT)}, json=body)

    # чек-лист: add / toggle / delete — ответ содержит свежее тело карточки
    resp = await post(action="check_add", text="проверить борд")
    assert resp.status == 200
    assert len((await resp.json())["task"]["checks"]) == 2
    resp = await post(action="check_toggle", index=2)
    assert (await resp.json())["task"]["checks"][1]["done"] is True
    resp = await post(action="check_del", index=2)
    assert len((await resp.json())["task"]["checks"]) == 1

    # заметки
    resp = await post(action="note", text="комментарий с бора")
    note = (await resp.json())["task"]["notes"][-1]
    assert note["body"] == "комментарий с бора"
    assert note["author_id"] == ROOT
    resp = await post(action="note_del", note=note["id"])
    assert (await resp.json())["task"]["notes"] == []

    # ярлыки: неявный рождается и исчезает
    resp = await post(action="label_add", name="#Срочно")
    assert (await resp.json())["task"]["labels"] == ["срочно"]
    resp = await post(action="label_del", name="срочно")
    assert (await resp.json())["task"]["labels"] == []

    # люди: исполнитель, помощник, приёмка, наблюдение
    assert (await post(action="assign", user=ROOT)).status == 200
    assert int(board.get_task(conn, task_id)["assignee_id"]) == ROOT
    assert (await post(action="helper_add", user=ANNA)).status == 200
    assert (await post(action="helper_del", user=ANNA)).status == 200
    resp = await post(action="review", user=ANNA)
    assert (await resp.json())["task"]["accept"] == "@anna"
    resp = await post(action="watch")
    assert (await resp.json())["watch"] is False  # автор следит автоматически — первый тап снимает
    resp = await post(action="watch")
    assert (await resp.json())["watch"] is True

    # время и повтор
    resp = await post(action="est", minutes=90)
    assert (await resp.json())["task"]["estimate"] == 90
    resp = await post(action="spent", minutes=30)
    assert (await resp.json())["task"]["spent"] == 30
    resp = await post(action="repeat", spec="каждый пн")
    assert (await resp.json())["task"]["repeat"] == "каждый пн"
    resp = await post(action="repeat", spec="нет")
    assert (await resp.json())["task"]["repeat"] == ""

    # подзадачи: создание, закрытие, возврат к жизни
    resp = await post(action="sub_add", text="пункт работ")
    sub_id = (await resp.json())["id"]
    resp = await post(action="sub_close", sub=sub_id)
    assert next(s for s in (await resp.json())["task"]["subtasks"] if s["id"] == sub_id)["done"] is True
    resp = await post(action="sub_reopen", sub=sub_id)
    assert next(s for s in (await resp.json())["task"]["subtasks"] if s["id"] == sub_id)["done"] is False

    # зависимости
    queue = board.pick_column(conn, BOARD_REF, "queue")
    with tx(conn):
        other = create_task(conn, board_id=BOARD_REF, actor_id=ROOT, title="ждать меня",
                            column_id=int(queue["id"]))
    resp = await post(action="dep_add", blocker=int(other["id"]))
    assert (await resp.json())["task"]["blockers"][0]["id"] == int(other["id"])
    resp = await post(action="dep_del", blocker=int(other["id"]))
    assert (await resp.json())["task"]["blockers"] == []

    # блок и разблок
    resp = await post(action="block", reason="ждём доступ")
    assert (await resp.json())["task"]["blocked"] == "ждём доступ"
    resp = await post(action="unblock")
    assert (await resp.json())["task"]["blocked"] is None

    # дубль и удаление с отменой
    resp = await post(action="dup")
    copy_id = (await resp.json())["id"]
    assert board.get_task(conn, copy_id)["title"] == "собрать борд"
    resp = await post(action="del", id=copy_id)
    assert (await resp.json())["title"] == "собрать борд"
    undo = await post(action="undo")
    assert (await undo.json())["ok"] is True

    # back — вернуть выдавшему (ROOT создатель, у задачи другой исполнитель)
    assert (await post(action="assign", user=ANNA)).status == 200
    resp = await post(action="back", reason="нужны детали")
    t = (await resp.json())["task"]
    assert t["assignee"] == "@root"
    assert t["notes"]  # причина осталась заметкой

    # ошибка прав: не-участник не может ничего из этого
    out = await client.post(
        "/api/web/task", params={"tma": initdata(999)},
        json={"action": "note", "id": task_id, "text": "грязь"},
    )
    assert out.status == 403


async def test_web_archived_and_search(client):
    """Панели архива и поиска: GET с той же подписью, чужой — 403."""
    conn = conn_of(client)
    task_id = next(
        int(t["id"]) for t in board.board_tasks(conn, BOARD_REF) if t["title"] == "собрать борд"
    )
    await client.post(
        "/api/web/task", params={"tma": initdata(ROOT)}, json={"action": "archive", "id": task_id}
    )
    resp = await client.get("/api/web/archived", params={"tma": initdata(ROOT), "board": BOARD_REF})
    rows = await resp.json()
    assert rows
    assert rows[0]["id"] == task_id
    assert rows[0]["column"]
    # вернуть из архива прямо из панели
    resp = await client.post(
        "/api/web/task", params={"tma": initdata(ROOT)},
        json={"action": "archive", "id": task_id, "on": False},
    )
    assert resp.status == 200

    resp = await client.get(
        "/api/web/search", params={"tma": initdata(ROOT), "board": BOARD_REF, "q": "собрать"}
    )
    assert [r["id"] for r in await resp.json()] == [task_id]
    outsider = await client.get(
        "/api/web/search", params={"tma": initdata(999), "board": BOARD_REF, "q": "собрать"}
    )
    assert outsider.status == 403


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


async def test_web_board_actions(client):
    """Меню «⋯ борд»: создать, переименовать, лимит WIP, архив/возврат доски."""
    async def post(**body):
        return await client.post("/api/web/task", params={"tma": initdata(ROOT)}, json=body)

    resp = await post(action="board_create", area=1, name="Вторая")
    assert resp.status == 200
    bid = (await resp.json())["board"]["id"]
    resp = await client.get("/api/web/data", params={"tma": initdata(ROOT), "board": BOARD_REF})
    data = await resp.json()
    assert data["board"]["area_id"] == 1
    # area можно не слать — берётся из текущей доски
    resp = await post(action="board_create", board=1, name="Третья")
    assert resp.status == 200
    resp = await post(action="board_rename", board=bid, name="Переименована")
    assert resp.status == 200
    assert (await resp.json())["name"] == "Переименована"
    resp = await post(action="board_wip", board=bid, column="queue", limit=3)
    assert resp.status == 200
    assert (await resp.json())["wip"] == 3
    resp = await post(action="board_wip", board=bid, column="queue", limit=None)
    assert (await resp.json())["wip"] is None
    resp = await post(action="board_rename", board=bid, name="  ")
    assert resp.status == 400

    resp = await post(action="board_archive", board=bid)
    assert resp.status == 200
    resp = await client.get("/api/web/data", params={"tma": initdata(ROOT), "board": BOARD_REF})
    data = await resp.json()
    assert [b["id"] for b in data["archived_boards"]] == [bid]
    assert bid not in [b["id"] for b in data["boards"]]
    resp = await post(action="board_unarchive", board=bid)
    assert resp.status == 200
    resp = await client.get("/api/web/data", params={"tma": initdata(ROOT), "board": BOARD_REF})
    data = await resp.json()
    assert data["archived_boards"] == []
    assert bid in [b["id"] for b in data["boards"]]


async def test_web_plan_actions_and_template(client):
    """Плановые действия (старт/длительность/лаг связи) и скачивание Excel-формы."""
    conn = conn_of(client)
    task_id = next(
        int(t["id"]) for t in board.board_tasks(conn, BOARD_REF) if t["title"] == "собрать борд"
    )
    other = int(board.create_task(conn, board_id=BOARD_REF, actor_id=ROOT, title="ждаль")["id"])

    async def post(**body):
        body.setdefault("id", task_id)
        return await client.post("/api/web/task", params={"tma": initdata(ROOT)}, json=body)

    resp = await post(action="set_start", value=1767571200)
    assert resp.status == 200
    assert (await resp.json())["task"]["start_at"] == 1767571200
    resp = await post(action="set_duration", value=0)
    assert (await resp.json())["task"]["duration_days"] == 0

    resp = await post(action="dep_add", blocker=other, lag=2)
    assert resp.status == 200
    blockers = (await resp.json())["task"]["blockers"]
    assert next(b for b in blockers if b["id"] == other)["lag"] == 2
    resp = await post(action="dep_lag", blocker=other, lag=5)
    blockers = (await resp.json())["task"]["blockers"]
    assert next(b for b in blockers if b["id"] == other)["lag"] == 5
    resp = await post(action="dep_lag", blocker=other, lag=-1)
    assert resp.status == 400

    cur = board.get_task(conn, task_id)
    resp = await post(action="set_start", value=1767600000, if_updated_at=int(cur["updated_at"]) + 7)
    assert resp.status == 409

    resp = await client.get("/api/web/template", params={"board": BOARD_REF})
    assert resp.status == 401
    resp = await client.get(
        "/api/web/template", params={"board": BOARD_REF, "mode": "tasks", "tma": initdata(ROOT)}
    )
    assert resp.status == 200
    assert "spreadsheetml" in resp.headers["Content-Type"]
    assert resp.headers["Content-Disposition"].endswith('board-plan.xlsx"')
    assert (await resp.read())[:2] == b"PK"


async def test_web_gantt_reads_saved_plan_and_reschedule_needs_plan_run(client):
    """Гантт: читает сохранённый расчёт, пересчёт — право manager, чтение — любой доступ к доске."""
    conn = conn_of(client)
    assert (await client.get("/api/web/gantt", params={"board": BOARD_REF})).status == 401
    ensure_user(conn, 3, "eve", "Eve")
    assert (await client.get(
        "/api/web/gantt", params={"board": BOARD_REF, "tma": initdata(3)}
    )).status == 403

    html = await (await client.get("/")).text()
    assert 'data-view="gantt"' in html
    assert "g-state" in html
    assert "пересчёт" in html

    resp = await client.get("/api/web/gantt", params={"board": BOARD_REF, "tma": initdata(ROOT)})
    assert resp.status == 200
    data = await resp.json()
    keys = {"tz", "today", "week_start", "weekdays", "holidays", "range", "rows", "links", "planned"}
    assert keys <= set(data)
    assert data["planned"] == 0
    assert all(r["start"] is None for r in data["rows"])

    data = await (await client.get(
        "/api/web/data", params={"tma": initdata(ROOT), "board": BOARD_REF}
    )).json()
    assert data["can"]["plan"] is True
    data = await (await client.get(
        "/api/web/data", params={"tma": initdata(ANNA), "board": BOARD_REF}
    )).json()
    assert data["can"]["plan"] is False

    task_id = next(
        int(t["id"]) for t in board.board_tasks(conn, BOARD_REF) if t["title"] == "собрать борд"
    )

    async def post(user_id: int, **body):
        return await client.post("/api/web/task", params={"tma": initdata(user_id)}, json=body)

    assert (await post(ANNA, action="reschedule", board=BOARD_REF)).status == 403

    assert (await post(ROOT, action="set_start", id=task_id, value=1767571200)).status == 200
    assert (await post(ROOT, action="set_duration", id=task_id, value=3)).status == 200
    resp = await post(ROOT, action="reschedule", board=BOARD_REF)
    assert resp.status == 200
    out = await resp.json()
    assert out["ok"]
    assert out["changed"] == 1
    row = next(r for r in out["gantt"]["rows"] if r["id"] == task_id)
    assert row["start"] == "2026-01-05"
    assert row["finish"] == "2026-01-07"
    assert row["planned"]
    assert row["manual"]

    data = await (await client.get(
        "/api/web/gantt", params={"board": BOARD_REF, "tma": initdata(ANNA)}
    )).json()
    assert data["planned"] == 1
    assert [r["start"] for r in data["rows"] if r["id"] == task_id] == ["2026-01-05"]

async def test_web_baseline_needs_plan_run(client):
    """Бейзлайн: фиксация — право manager, чтение через гантт — любой доступ к доске."""
    conn = conn_of(client)
    task_id = next(
        int(t["id"]) for t in board.board_tasks(conn, BOARD_REF) if t["title"] == "собрать борд"
    )

    async def post(user_id: int, **body):
        return await client.post("/api/web/task", params={"tma": initdata(user_id)}, json=body)

    assert (await post(ANNA, action="baseline", board=BOARD_REF)).status == 403
    assert (await post(ROOT, action="set_start", id=task_id, value=1767571200)).status == 200
    assert (await post(ROOT, action="set_duration", id=task_id, value=3)).status == 200
    assert (await post(ROOT, action="reschedule", board=BOARD_REF)).status == 200
    resp = await post(ROOT, action="baseline", board=BOARD_REF)
    assert resp.status == 200
    out = await resp.json()
    assert out["ok"]
    assert out["changed"] == 1
    row = next(r for r in out["gantt"]["rows"] if r["id"] == task_id)
    assert row["baseline_start"] == "2026-01-05"
    assert row["baseline_finish"] == "2026-01-07"
    assert row["start"] == "2026-01-05"

    data = await (await client.get(
        "/api/web/gantt", params={"board": BOARD_REF, "tma": initdata(ANNA)}
    )).json()
    row = next(r for r in data["rows"] if r["id"] == task_id)
    assert row["baseline_start"] == "2026-01-05"


ANY_HOST = "0.0.0.0"  # noqa: S104 — тут важно, что env читается, а не реальный bind


async def test_web_attach_file_and_ocr(client, monkeypatch, tmp_path):
    """Скриншот с борда: файл сохраняется, текст читается, вставка — отдельным шагом."""
    conn = conn_of(client)
    task_id = next(
        int(t["id"]) for t in board.board_tasks(conn, BOARD_REF) if t["title"] == "собрать борд"
    )
    monkeypatch.setenv("TGKANBAN_ATT_DIR", str(tmp_path))
    ocr.use_engine(lambda path: "текст с экрана")
    try:
        resp = await client.post(
            "/api/web/attach",
            params={"tma": initdata(ROOT), "task": task_id, "name": "screen.png"},
            data=b"png-bytes",
        )
        assert resp.status == 200
        att = (await resp.json())["attachment"]
        assert att["file"] is True
        assert att["url"] == f"/api/web/file/{att['id']}"
        saved = await client.get(att["url"], params={"tma": initdata(ROOT)})
        assert saved.status == 200
        assert await saved.read() == b"png-bytes"
        # файл открывает только тот, кто состоит в области
        assert (await client.get(att["url"], params={"tma": initdata(999)})).status == 403

        # вставка до распознавания — отказ
        resp = await client.post(
            "/api/web/task",
            params={"tma": initdata(ROOT)},
            json={"action": "ocr_apply", "attachment": att["id"], "mode": "append"},
        )
        assert resp.status == 400

        resp = await client.post(
            "/api/web/task",
            params={"tma": initdata(ROOT)},
            json={"action": "ocr", "attachment": att["id"]},
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["ocr"] == "текст с экрана"
        assert body["attachment"]["ocr"] == "текст с экрана"
        resp = await client.get("/api/web/task", params={"tma": initdata(ROOT), "id": task_id})
        detail = await resp.json()
        assert att["id"] in [a["id"] for a in detail["attachments"]]

        await client.post(
            "/api/web/task",
            params={"tma": initdata(ROOT)},
            json={"action": "set_desc", "id": task_id, "text": "было описание"},
        )
        resp = await client.post(
            "/api/web/task",
            params={"tma": initdata(ROOT)},
            json={"action": "ocr_apply", "attachment": att["id"], "mode": "append"},
        )
        assert resp.status == 200
        assert (await resp.json())["task"]["description"] == "было описание\n\nтекст с экрана"

        # наблюдатель не прикладывает и не читает
        area_id = board.area_for_board(conn, BOARD_REF)
        assert board.set_role(conn, area_id, ANNA, "viewer", ROOT) == "viewer"
        data = await (
            await client.get("/api/web/data", params={"tma": initdata(ANNA), "board": BOARD_REF})
        ).json()
        assert data["can"]["attach"] is False
        resp = await client.post(
            "/api/web/attach",
            params={"tma": initdata(ANNA), "task": task_id, "name": "x.png"},
            data=b"y",
        )
        assert resp.status == 403
        assert (await client.post(
            "/api/web/task",
            params={"tma": initdata(ANNA)},
            json={"action": "ocr", "attachment": att["id"]},
        )).status == 403
    finally:
        ocr.use_engine(None)
