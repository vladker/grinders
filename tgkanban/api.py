"""HTTP-API для внешних систем: только чтение борда по api-ключу.

Сервер поднимается в процессе бота, если задан TGKANBAN_API_PORT.
Ключ — Bearer-заголовок; права (read) выдаются командой /apikey.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from aiohttp import web

from . import board

log = logging.getLogger("tgkanban.api")


def port_from_env() -> int | None:
    raw = os.environ.get("TGKANBAN_API_PORT", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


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


def create_app(state: Any) -> web.Application:
    app = web.Application()
    app["state"] = state
    app.router.add_get("/api/areas", handle_areas)
    app.router.add_get("/api/board", handle_board)
    return app


async def start_if_configured(state: Any) -> web.AppRunner | None:
    port = port_from_env()
    if port is None:
        return None
    runner = web.AppRunner(create_app(state), access_log=log)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    log.info("HTTP-API слушает 127.0.0.1:%s", port)
    return runner
