"""HTTP-API: JSON для внешних систем и данные для Telegram Mini App.

Сервер поднимается в процессе бота, если задан TGKANBAN_API_PORT.
Внешние системы — Bearer-ключ (права read, команда /apikey).
Mini App — initData Telegram: подпись проверяется токеном бота, борд виден
в рамках областей пользователя.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any

import aiohttp
from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web

from . import board

log = logging.getLogger("tgkanban.api")

WEB_DIR = Path(__file__).parent / "web"


def port_from_env() -> int | None:
    raw = os.environ.get("TGKANBAN_API_PORT", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def web_url_from_env() -> str:
    """Публичный HTTPS-адрес из `.env` (Telegram открывает Mini App только по HTTPS)."""
    return os.environ.get("TGKANBAN_WEB_URL", "").strip().rstrip("/")


# cloudflared сам поднимает metrics-сервер на localhost и отдаёт там адрес туннеля
TUNNEL_METRICS_PORTS = tuple(range(20241, 20246))


def tunnel_host_from_env() -> str:
    """Где искать metrics cloudflared: по умолчанию localhost, а если быстрый
    туннель крутится на другой машине — её адрес (например, tailnet-IP).
    """
    return os.environ.get("TGKANBAN_TUNNEL_HOST", "").strip() or "127.0.0.1"


async def tunnel_url() -> str:
    """Адрес быстрого туннеля cloudflared («», если туннеля нет).

    Быстрый туннель (`cloudflared tunnel --url http://localhost:8787`) выдаёт
    случайный `*.trycloudflare.com` и может смениться при перезапуске — поэтому
    адрес читаем у самого cloudflared, а не храним в конфиге. Старые версии
    отдавали его в `/quick-tunnel`, новые — только как лейбл `userHostname`
    в `/metrics`.
    """
    timeout = aiohttp.ClientTimeout(total=1)
    host = tunnel_host_from_env()
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for port in TUNNEL_METRICS_PORTS:
                try:
                    async with session.get(f"http://{host}:{port}/quick-tunnel") as resp:
                        if resp.status == 200:
                            text = (await resp.text()).strip().rstrip("/")
                            if text.startswith("https://"):
                                return text
                    async with session.get(f"http://{host}:{port}/metrics") as resp:
                        if resp.status != 200:
                            continue
                        found = re.search(
                            r'userHostname="(https://[^"]+\.trycloudflare\.com)"', await resp.text()
                        )
                        if found:
                            return found.group(1).rstrip("/")
                except (aiohttp.ClientError, OSError):
                    continue
    except Exception:  # localhost-проба не должна ронять фон
        log.debug("проба метрик cloudflared не удалась", exc_info=True)
    return ""


async def public_url() -> str:
    """Публичный адрес борда: явный TGKANBAN_WEB_URL, иначе — адрес туннеля."""
    return web_url_from_env() or await tunnel_url()


async def _auth(request: web.Request) -> dict[str, Any] | None:
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    return board.check_api_key(request.app["state"].conn, header[7:].strip())


async def handle_areas(request: web.Request) -> web.Response:
    key = await _auth(request)
    if key is None:
        return web.json_response({"error": "нужен Bearer-ключ"}, status=401)
    state = request.app["state"]
    areas = board.list_areas(state.conn, int(key["created_by"]))
    return web.json_response(
        [{"id": int(a["id"]), "name": str(a["name"])} for a in areas]
    )


async def handle_board(request: web.Request) -> web.Response:
    key = await _auth(request)
    if key is None:
        return web.json_response({"error": "нужен Bearer-ключ"}, status=401)
    state = request.app["state"]
    ref = request.query.get("board", "")
    try:
        area_id = int(key["area_id"])
        picked = board.pick_board(state.conn, area_id, ref) if ref else (
            board.list_boards(state.conn, area_id) or [None]
        )[0]
        if picked is None:
            return web.json_response({"error": "бордов нет"}, status=404)
        columns = board.columns_of(state.conn, int(picked["id"]))
        data = {
            "board": {"id": int(picked["id"]), "name": str(picked["name"])},
            "columns": [
                {
                    "id": int(c["id"]),
                    "name": str(c["name"]),
                    "slug": str(c["slug"]),
                    "tasks": [
                        {
                            "id": int(t["id"]),
                            "title": str(t["title"]),
                            "priority": int(t["priority"] or 1),
                            "assignee": board.display_name(state.conn, t["assignee_id"]),
                            "due_at": t["due_at"],
                            "labels": board.labels_of(state.conn, int(t["id"])),
                        }
                        for t in board.column_tasks(state.conn, int(c["id"]))
                    ],
                }
                for c in columns
            ],
        }
    except board.BoardError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response(data)


# --- Telegram Mini App ---------------------------------------------------


def _web_user(request: web.Request) -> int | None:
    """Кто открыл Mini App: проверяем подпись initData токеном бота."""
    raw = request.query.get("tma", "")
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    if not raw or not token:
        return None
    try:
        data = safe_parse_webapp_init_data(token, raw)
    except (ValueError, TypeError):
        return None
    return int(data.user.id) if data.user is not None else None


def _web_scope(conn: Any, user_id: int, board_ref: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Доступные человеку борды (по его областям) и выбранный из них."""
    options: list[dict[str, Any]] = []
    for area in board.list_areas(conn, user_id):
        for b in board.list_boards(conn, int(area["id"])):
            options.append({"id": int(b["id"]), "name": str(b["name"]), "area": str(area["name"])})
    if not options:
        return None, []
    if board_ref.isdigit():
        picked = next((o for o in options if o["id"] == int(board_ref)), options[0])
    else:
        picked = options[0]
    return picked, options


async def handle_index(request: web.Request) -> web.Response:
    # no-store: TMA/браузеры агрессивно кэшируют HTML — борд обязан обновляться сразу
    return web.Response(
        text=(WEB_DIR / "index.html").read_text(encoding="utf-8"),
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


async def handle_web_data(request: web.Request) -> web.Response:
    user_id = _web_user(request)
    if user_id is None:
        return web.json_response({"error": "откройте через бота: нет подписи Telegram"}, status=401)
    conn = request.app["state"].conn
    picked, options = _web_scope(conn, user_id, request.query.get("board", ""))
    if picked is None:
        return web.json_response({"error": "вы не состоите ни в одной области"}, status=403)
    ts = board.now()
    columns = []
    for c in board.columns_of(conn, int(picked["id"])):
        tasks = []
        for t in board.column_tasks(conn, int(c["id"])):
            roll = board.subtask_rollup(conn, int(t["id"]))
            checks = board.checks_of(conn, int(t["id"]))
            tasks.append({
                "id": int(t["id"]),
                "title": str(t["title"]),
                "priority": int(t["priority"] or 1),
                "assignee": board.display_name(conn, t["assignee_id"]),
                "due_at": t["due_at"],
                "late": t["due_at"] is not None and int(t["due_at"]) < ts,
                "blocked": t["blocked_reason"],
                "labels": board.labels_of(conn, int(t["id"])),
                "sub": roll,
                "checks": {"total": len(checks), "done": sum(1 for x in checks if x["done"])},
                "helpers": len(board.helpers_of(conn, int(t["id"]))),
                "notes": len(board.notes_of(conn, int(t["id"]))),
            })
        columns.append({
            "id": int(c["id"]), "name": str(c["name"]), "slug": str(c["slug"]),
            "kind": str(c["kind"]), "wip": c["wip_limit"], "count": board.active_count(conn, int(c["id"])),
            "tasks": tasks,
        })
    return web.json_response({
        "me": board.display_name(conn, user_id),
        "boards": options, "board": picked, "columns": columns, "ts": ts,
    })


async def handle_web_task(request: web.Request) -> web.Response:
    user_id = _web_user(request)
    if user_id is None:
        return web.json_response({"error": "нет подписи Telegram"}, status=401)
    ref = request.query.get("id", "")
    if not ref.isdigit():
        return web.json_response({"error": "нужен id задачи"}, status=400)
    conn = request.app["state"].conn
    try:
        t = board.get_task(conn, int(ref))
    except board.BoardError as exc:
        return web.json_response({"error": str(exc)}, status=404)
    area_id = board.area_for_board(conn, int(t["board_id"]))
    if board.role_of(conn, user_id, area_id) is None:
        return web.json_response({"error": "нет доступа к этой доске"}, status=403)
    theme_row = (
        conn.execute("SELECT title FROM themes WHERE id = ?", (t["theme_id"],)).fetchone()
        if t["theme_id"] is not None else None
    )
    return web.json_response(_web_task_json(conn, t, theme_row))


def _web_task_json(conn: Any, t: dict[str, Any], theme_row: Any = None) -> dict[str, Any]:
    """Карточка задачи для модалки: GET и ответ 409 (конфликт) используют одно тело."""
    if t.get("theme_id") is not None and theme_row is None:
        theme_row = conn.execute(
            "SELECT title FROM themes WHERE id = ?", (t["theme_id"],)
        ).fetchone()
    notes = [
        {"body": str(n["body"]), "author": board.display_name(conn, n["author_id"]), "at": n["created_at"]}
        for n in board.notes_of(conn, int(t["id"]))[-8:]
    ]
    return {
        "id": int(t["id"]), "title": str(t["title"]), "description": t["description"],
        "column": board.column(conn, int(t["column_id"]))["name"],
        "priority": int(t["priority"] or 1), "prio_label": board.PRIO_LABEL[int(t["priority"] or 1)],
        "assignee": board.display_name(conn, t["assignee_id"]),
        "creator": board.display_name(conn, t["created_by"]),
        "due_at": t["due_at"], "late": t["due_at"] is not None and int(t["due_at"]) < board.now(),
        "blocked": t["blocked_reason"],
        "labels": board.labels_of(conn, int(t["id"])),
        "theme": None if theme_row is None else str(theme_row["title"]),
        "type": board.type_of(conn, int(t["id"])),
        "checks": [
            {"text": str(c["text"]), "done": bool(c["done"])} for c in board.checks_of(conn, int(t["id"]))
        ],
        "helpers": [board.display_name(conn, h["tg_user_id"]) for h in board.helpers_of(conn, int(t["id"]))],
        "subtasks": [
            {"id": int(s["id"]), "title": str(s["title"]), "done": s["closed_at"] is not None}
            for s in board.children_of(conn, int(t["id"]))
        ],
        "notes": notes,
        "updated_at": t["updated_at"],
    }


async def handle_web_task_post(request: web.Request) -> web.Response:
    """Мутации борда из Mini App: create / move / archive / undo.

    Права не дублируем — create_task/move_task/arch… сами вызывают require().
    """
    user_id = _web_user(request)
    if user_id is None:
        return web.json_response({"error": "нет подписи Telegram"}, status=401)
    try:
        payload = await request.json()
    except (ValueError, UnicodeDecodeError):
        return web.json_response({"error": "нужен JSON"}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"error": "нужен JSON-объект"}, status=400)
    conn = request.app["state"].conn
    action = str(payload.get("action", ""))
    try:
        if action == "create":
            board_id = int(payload.get("board", 0))
            column_id = payload.get("column")
            t = board.create_task(
                conn,
                board_id=board_id,
                actor_id=user_id,
                title=str(payload.get("title", "")),
                column_id=None if column_id is None else int(column_id),
            )
            return web.json_response({"ok": True, "id": int(t["id"])})
        if action == "move":
            t, _freed = board.move_task(
                conn,
                int(payload.get("id", 0)),
                user_id,
                to=str(payload.get("to", "")),
                reason=(str(payload["reason"]).strip() or None) if payload.get("reason") else None,
            )
            return web.json_response({"ok": True, "column": int(t["column_id"])})
        if action == "archive":
            if bool(payload.get("on", True)):
                board.archive_task(conn, int(payload.get("id", 0)), user_id)
            else:
                board.unarchive_task(conn, int(payload.get("id", 0)), user_id)
            return web.json_response({"ok": True})
        if action == "undo":
            return web.json_response({"ok": True, "message": board.undo_last(conn, user_id)})
        if action in ("set_title", "set_desc", "set_priority", "set_due"):
            task_id = int(payload.get("id", 0))
            stamp = payload.get("if_updated_at")
            if stamp is not None:  # optimistic lock: карточку успели изменить из другого окна
                cur = board.get_task(conn, task_id)
                if cur["updated_at"] is None or int(stamp) != int(cur["updated_at"]):
                    return web.json_response(
                        {"error": "задача изменилась — показываю свежую", "conflict": True,
                         "task": _web_task_json(conn, cur)},
                        status=409,
                    )
            if action == "set_title":
                t = board.set_title(conn, task_id, user_id, str(payload.get("text", "")))
            elif action == "set_desc":
                raw = payload.get("text")
                clean = None if raw is None or str(raw).strip() == "" else str(raw)
                t = board.set_description(conn, task_id, user_id, clean)
            elif action == "set_priority":
                pr = int(payload.get("value", 1))
                if pr not in board.PRIO_LABEL:
                    return web.json_response({"error": "приоритет: 0..3"}, status=400)
                t = board.set_priority(conn, task_id, user_id, pr)
            else:
                raw = payload.get("value")
                t = board.set_due(conn, task_id, user_id, None if raw is None else int(raw))
            return web.json_response({"ok": True, "updated_at": t["updated_at"]})
    except board.NotFound as exc:
        return web.json_response({"error": str(exc)}, status=404)
    except board.Forbidden as exc:
        return web.json_response({"error": str(exc)}, status=403)
    except board.BoardError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"error": f"неизвестное действие «{action}»"}, status=400)


def create_app(state: Any) -> web.Application:
    app = web.Application()
    app["state"] = state
    app.router.add_get("/api/areas", handle_areas)
    app.router.add_get("/api/board", handle_board)
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/web/data", handle_web_data)
    app.router.add_get("/api/web/task", handle_web_task)
    app.router.add_post("/api/web/task", handle_web_task_post)
    return app


def host_from_env() -> str:
    """Хост HTTP-API: по умолчанию только localhost; 0.0.0.0 — чтобы открыть борд
    по tailnet/LAN-адресу (данные всё равно за подписью initData или Bearer-ключом).
    """
    return os.environ.get("TGKANBAN_API_HOST", "127.0.0.1").strip() or "127.0.0.1"


async def start_if_configured(state: Any) -> web.AppRunner | None:
    port = port_from_env()
    if port is None:
        return None
    runner = web.AppRunner(create_app(state), access_log=log)
    await runner.setup()
    host = host_from_env()
    site = web.TCPSite(runner, host, port)
    await site.start()
    log.info("HTTP-API слушает %s:%s", host, port)
    return runner
