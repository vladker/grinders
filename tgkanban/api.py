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

from . import board, ocr, plan, times, xlsxio
from .db import save_file, tx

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
    """Доступные человеку борды (по его областям) и выбранный из них.

    Личная доска — первая: она есть у каждого, кто написал боту в личку, и это
    его собственная область, где он владелец.
    """
    with tx(conn):
        board.ensure_user(conn, user_id)
        _, personal, _created = board.ensure_personal_board(conn, user_id, user_id)
    options: list[dict[str, Any]] = []
    for area in board.list_areas(conn, user_id):
        for b in board.list_boards(conn, int(area["id"])):
            options.append({
                "id": int(b["id"]), "name": str(b["name"]),
                "area": str(area["name"]), "area_id": int(area["id"]),
            })
    mine = next((o for o in options if o["id"] == personal), None)
    if mine is not None:
        mine["personal"] = True
        options.remove(mine)
        options.insert(0, mine)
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
    # справочники области — для пикеров модалки (исполнитель, метки, тип, тема)
    area_id = board.area_for_board(conn, int(picked["id"]))
    my_role = board.role_of(conn, user_id, area_id)
    members = [
        {
            "id": int(m["user_id"]),
            "name": board.display_name(conn, int(m["user_id"])),
            "username": str(m["username"] or ""),
            "role": str(m["role"]),
            "role_label": board.ROLE_LABEL.get(str(m["role"]), str(m["role"])),
        }
        for m in board.members(conn, area_id)
    ]
    return web.json_response({
        "me": board.display_name(conn, user_id),
        "me_id": user_id,
        "role": my_role,
        "can": {
            "members": board.allowed(my_role, "member.manage"),
            "roles": board.allowed(my_role, "role.assign"),
            "attach": board.allowed(my_role, "task.attach"),
            "plan": board.allowed(my_role, "plan.run"),
        },
        "boards": options, "board": picked, "columns": columns, "ts": ts,
        "members": members,
        "labels": [{"name": str(lb["name"]), "color": str(lb["color"] or "")}
                   for lb in board.list_labels(conn, area_id)],
        "types": [{"id": int(x["id"]), "name": str(x["name"])} for x in board.list_types(conn, area_id)],
        "archived_boards": [{"id": int(x["id"]), "name": str(x["name"])}
                            for x in board.list_boards(conn, area_id, include_archived=True)
                            if x.get("archived_at") is not None],
        "themes": [{"id": int(x["id"]), "title": str(x["title"])}
                   for x in board.list_themes(conn, area_id)],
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
    return web.json_response(_web_task_json(conn, t, theme_row, user_id=user_id))


def _web_attachment(conn: Any, a: dict[str, Any]) -> dict[str, Any]:
    saved = str(a.get("local_path") or "")
    return {
        "id": int(a["id"]),
        "kind": str(a["kind"]),
        "caption": a["caption"],
        "author": board.display_name(conn, int(a["created_by"])),
        "at": a["created_at"],
        "file": bool(saved),
        "url": f"/api/web/file/{int(a['id'])}" if saved else None,
        "ocr": a.get("ocr_text"),
    }


def _web_task_json(
    conn: Any, t: dict[str, Any], theme_row: Any = None, user_id: int | None = None
) -> dict[str, Any]:
    """Карточка задачи для модалки: GET, ответы мутаций и 409 используют одно тело."""
    if t.get("theme_id") is not None and theme_row is None:
        theme_row = conn.execute(
            "SELECT title FROM themes WHERE id = ?", (t["theme_id"],)
        ).fetchone()
    notes = [
        {"id": int(n["id"]), "body": str(n["body"]), "author": board.display_name(conn, n["author_id"]),
         "author_id": int(n["author_id"]), "at": n["created_at"]}
        for n in board.notes_of(conn, int(t["id"]))[-40:]
    ]
    checks = [
        {"index": i + 1, "text": str(c["text"]), "done": bool(c["done"])}
        for i, c in enumerate(board.checks_of(conn, int(t["id"])))
    ]
    helpers = [
        {"id": int(h["tg_user_id"]), "name": board.display_name(conn, h["tg_user_id"])}
        for h in board.helpers_of(conn, int(t["id"]))
    ]

    def link_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {"id": int(r["id"]), "title": str(r["title"]), "closed": r["closed_at"] is not None,
             "lag": int(r.get("lag_days") or 0)}
            for r in rows
        ]

    history = [
        {"who": board.display_name(conn, h["actor_id"]), "action": str(h["action"]),
         "detail": h["detail"], "at": h["created_at"]}
        for h in board.history(conn, int(t["id"]), 15)
    ]
    return {
        "id": int(t["id"]), "title": str(t["title"]), "description": t["description"],
        "column": board.column(conn, int(t["column_id"]))["name"],
        "priority": int(t["priority"] or 1), "prio_label": board.PRIO_LABEL[int(t["priority"] or 1)],
        "assignee": board.display_name(conn, t["assignee_id"]),
        "assignee_id": t["assignee_id"],
        "creator": board.display_name(conn, t["created_by"]),
        "due_at": t["due_at"], "late": t["due_at"] is not None and int(t["due_at"]) < board.now(),
        "start_at": t["start_at"], "duration_days": t["duration_days"],
        "calc_start": t.get("calc_start"), "calc_finish": t.get("calc_finish"),
        "blocked": t["blocked_reason"],
        "labels": board.labels_of(conn, int(t["id"])),
        "label_colors": {
            str(lb["name"]): str(lb["color"]) for lb in board.list_labels(
                conn, board.area_for_board(conn, int(t["board_id"]))) if lb["color"]
        },
        "theme": None if theme_row is None else str(theme_row["title"]),
        "theme_id": t["theme_id"],
        "type": board.type_of(conn, int(t["id"])),
        "type_id": t["type_id"],
        "checks": checks,
        "helpers": helpers,
        "watch": user_id is not None and user_id in board.watchers_of(conn, int(t["id"])),
        "accept": None if t["accept_by_id"] is None else board.display_name(conn, int(t["accept_by_id"])),
        "accept_id": t["accept_by_id"],
        "estimate": int(t["planned_min"] or 0),
        "spent": int(t["spent_min"] or 0),
        "repeat": times.recurrence_label(t["recurrence"]),
        "blockers": link_rows(board.blockers_of(conn, int(t["id"]))),
        "dependents": link_rows(board.dependents_of(conn, int(t["id"]))),
        "subtasks": [
            {"id": int(s["id"]), "title": str(s["title"]), "done": s["closed_at"] is not None}
            for s in board.children_of(conn, int(t["id"]))
        ],
        "notes": notes,
        "attachments": [_web_attachment(conn, a) for a in board.attachments_of(conn, int(t["id"]))],
        "history": history,
        "updated_at": t["updated_at"],
    }


async def handle_web_task_post(request: web.Request) -> web.Response:
    """Мутации борда из Mini App: полный набор действий бота.

    Права не дублируем — board.* сами вызывают require()/guard. Ответы,
    меняющие карточку, возвращают свежее тело task — UI перерисовывает модалку
    без перезагрузки борда.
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

    def _uid(raw: Any) -> int | None:
        return None if raw is None else int(raw)

    def ok_task(t: dict[str, Any]) -> web.Response:
        return web.json_response({"ok": True, "task": _web_task_json(conn, t, user_id=user_id)})

    def fresh(task_id: int) -> web.Response:
        return ok_task(board.get_task(conn, task_id))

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
        if action in ("board_create", "board_rename", "board_archive", "board_unarchive", "board_wip"):
            target = int(payload.get("board", 0))
            if action == "board_create":
                area_id = int(payload.get("area", 0))
                if not area_id:
                    area_id = board.area_for_board(conn, target)
                b = board.create_board(conn, area_id, str(payload.get("name", "")), user_id)
                return web.json_response({"ok": True, "board": {"id": int(b["id"]), "name": str(b["name"])}})
            if action == "board_rename":
                b = board.rename_board(conn, target, str(payload.get("name", "")), user_id)
                return web.json_response({"ok": True, "name": str(b["name"])})
            if action == "board_archive":
                board.archive_board(conn, target, user_id)
                return web.json_response({"ok": True})
            if action == "board_unarchive":
                board.unarchive_board(conn, target, user_id)
                return web.json_response({"ok": True})
            raw = payload.get("limit")
            col = board.set_wip(
                conn, target, str(payload.get("column", "")), None if raw is None else int(raw), user_id
            )
            return web.json_response({"ok": True, "wip": col["wip_limit"]})
        if action in (
            "set_title", "set_desc", "set_priority", "set_due", "set_start", "set_duration"
        ):
            task_id = int(payload.get("id", 0))
            stamp = payload.get("if_updated_at")
            if stamp is not None:  # optimistic lock: карточку успели изменить из другого окна
                cur = board.get_task(conn, task_id)
                if cur["updated_at"] is None or int(stamp) != int(cur["updated_at"]):
                    return web.json_response(
                        {"error": "задача изменилась — показываю свежую", "conflict": True,
                         "task": _web_task_json(conn, cur, user_id=user_id)},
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
            elif action == "set_due":
                raw = payload.get("value")
                t = board.set_due(conn, task_id, user_id, None if raw is None else int(raw))
            elif action == "set_start":
                raw = payload.get("value")
                t = board.set_schedule(
                    conn, task_id, user_id, start_at=None if raw is None else int(raw)
                )
            else:  # set_duration
                raw = payload.get("value")
                t = board.set_schedule(
                    conn, task_id, user_id, duration_days=None if raw is None else int(raw)
                )
            return ok_task(t)

        # --- план: расчёт дат по зависимостям (зеркало команды /план) ---
        if action == "reschedule":
            board_id = int(payload.get("board", 0) or 0)
            if board.role_of(conn, user_id, board.area_for_board(conn, board_id)) is None:
                return web.json_response({"error": "нет доступа к этой доске"}, status=403)
            board.require(conn, user_id, board.area_for_board(conn, board_id), "plan.run")
            data = plan.reschedule_board(conn, board_id, user_id)
            return web.json_response({"ok": True, "changed": data["changed"], "gantt": data})
        if action == "baseline":
            board_id = int(payload.get("board", 0) or 0)
            if board.role_of(conn, user_id, board.area_for_board(conn, board_id)) is None:
                return web.json_response({"error": "нет доступа к этой доске"}, status=403)
            board.require(conn, user_id, board.area_for_board(conn, board_id), "plan.run")
            data = plan.set_baseline(conn, board_id, user_id)
            return web.json_response({"ok": True, "changed": data["changed"], "gantt": data})

        # --- люди области: приглашение, роль, выселение ---
        if action in ("invite", "role_set", "kick"):
            area_id = int(payload.get("area", 0))
            if action == "invite":
                row = board.invite(
                    conn, area_id, None, str(payload.get("role", "member")), user_id,
                    username=str(payload.get("username", "")),
                )
                return web.json_response({
                    "ok": True,
                    "invite": {"id": int(row["id"]), "role": str(row["role"])},
                })
            if action == "role_set":
                target = int(payload.get("user", 0))
                role = board.set_role(conn, area_id, target, str(payload.get("role", "")), user_id)
                label = board.ROLE_LABEL.get(role, role)
                return web.json_response({"ok": True, "role": role, "role_label": label})
            was = board.kick(conn, area_id, user_id, int(payload.get("user", 0)))
            return web.json_response({"ok": True, "was": was})

        # --- карточные действия бота: люди, чек-листы, метки, заметки, связи ---
        task_id = int(payload.get("id", 0))
        if action == "ocr":
            att = board.get_attachment(conn, int(payload.get("attachment", 0)))
            saved = str(att.get("local_path") or "")
            if not saved:
                return web.json_response(
                    {"error": "файл не сохранён: распознаю только сохранённые вложения"}, status=400
                )
            try:
                text = await ocr.recognize_image(Path(saved))
            except Exception as exc:  # движок может быть недоступен — это не роняет борд
                return web.json_response({"error": f"текст не читается: {exc}"}, status=502)
            row = board.set_ocr_text(conn, int(att["id"]), user_id, text)
            return web.json_response({"ok": True, "ocr": text, "attachment": _web_attachment(conn, row)})
        if action == "ocr_apply":
            att = board.get_attachment(conn, int(payload.get("attachment", 0)))
            text = str(att.get("ocr_text") or "").strip()
            if not text:
                return web.json_response({"error": "текст ещё не распознан"}, status=400)
            target = int(att["task_id"])
            old = str(board.get_task(conn, target).get("description") or "").strip()
            mode = str(payload.get("mode", "replace"))
            new = f"{old}\n\n{text}" if mode == "append" and old else text
            return ok_task(board.set_description(conn, target, user_id, new))
        if action == "assign":
            return ok_task(board.assign(conn, task_id, user_id, _uid(payload.get("user"))))
        if action == "review":  # /review 12 @anna — заказчик приёмки
            return ok_task(board.set_acceptance(conn, task_id, user_id, _uid(payload.get("user"))))
        if action == "helper_add":
            return ok_task(board.add_helper(conn, task_id, user_id, _uid(payload.get("user"))))
        if action == "helper_del":
            return ok_task(board.remove_helper(conn, task_id, user_id, _uid(payload.get("user"))))
        if action == "watch":
            on = board.toggle_watch(conn, task_id, user_id)
            return web.json_response({"ok": True, "watch": on})
        if action == "note":
            board.add_note(conn, task_id, user_id, str(payload.get("text", "")))
            return fresh(task_id)
        if action == "note_del":
            board.delete_note(conn, int(payload.get("note", 0)), user_id)
            return fresh(task_id)
        if action == "check_add":
            board.add_check(conn, task_id, str(payload.get("text", "")), user_id)
            return fresh(task_id)
        if action == "check_toggle":
            board.toggle_check(conn, task_id, int(payload.get("index", 0)), user_id)
            return fresh(task_id)
        if action == "check_del":
            board.delete_check(conn, task_id, int(payload.get("index", 0)), user_id)
            return fresh(task_id)
        if action == "label_add":
            board.add_label(conn, task_id, str(payload.get("name", "")), user_id)
            return fresh(task_id)
        if action == "label_del":
            board.remove_label(conn, task_id, str(payload.get("name", "")), user_id)
            return fresh(task_id)
        if action == "sub_add":
            sub = board.create_subtask(conn, task_id, user_id, str(payload.get("text", "")))
            return web.json_response(
                {"ok": True, "id": int(sub["id"]),
                 "task": _web_task_json(conn, board.get_task(conn, task_id), user_id=user_id)}
            )
        if action == "sub_close":
            board.close_task(conn, int(payload.get("sub", 0)), user_id)
            return fresh(task_id)
        if action == "sub_reopen":
            board.reopen_task(conn, int(payload.get("sub", 0)), user_id)
            return fresh(task_id)
        if action == "block":
            return ok_task(
                board.block_task(conn, task_id, user_id, str(payload.get("reason", "")).strip() or None)
            )
        if action == "unblock":
            return ok_task(board.unblock_task(conn, task_id, user_id))
        if action == "back":  # /back 12 причина — вернуть выдавшему
            reason = str(payload.get("reason", "")).strip() or None
            t, _moved = board.return_task(conn, task_id, user_id, reason)
            return ok_task(t)
        if action == "est":
            raw = payload.get("minutes")
            return ok_task(board.set_estimate(conn, task_id, user_id, None if raw is None else int(raw)))
        if action == "spent":
            raw = payload.get("minutes")
            return ok_task(board.add_spent(conn, task_id, user_id, None if raw is None else int(raw)))
        if action == "type_set":
            return ok_task(board.set_task_type(conn, task_id, user_id, _uid(payload.get("type"))))
        if action == "theme_set":
            return ok_task(board.set_task_theme(conn, task_id, user_id, _uid(payload.get("theme"))))
        if action == "repeat":  # /repeat 12 «каждый пн»; «нет» снимает
            spec = str(payload.get("spec", "")).strip() or None
            return ok_task(board.set_recurrence(conn, task_id, user_id, spec))
        if action == "dup":
            copy = board.duplicate_task(conn, task_id, user_id)
            return web.json_response({"ok": True, "id": int(copy["id"])})
        if action == "del":
            title = board.delete_task(conn, task_id, user_id)
            return web.json_response({"ok": True, "title": title})
        if action == "dep_add":
            board.depend(
                conn, task_id, int(payload.get("blocker", 0)), user_id,
                lag_days=payload.get("lag"),
            )
            return fresh(task_id)
        if action == "dep_del":
            board.unlink(conn, task_id, int(payload.get("blocker", 0)), user_id)
            return fresh(task_id)
        if action == "dep_lag":
            t = board.set_link_lag(
                conn, task_id, int(payload.get("blocker", 0)), user_id, int(payload.get("lag", 0))
            )
            return ok_task(t)
    except board.NotFound as exc:
        return web.json_response({"error": str(exc)}, status=404)
    except board.Forbidden as exc:
        return web.json_response({"error": str(exc)}, status=403)
    except board.BoardError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except (TypeError, ValueError):
        return web.json_response({"error": "кривые параметры"}, status=400)
    return web.json_response({"error": f"неизвестное действие «{action}»"}, status=400)


async def handle_web_archived(request: web.Request) -> web.Response:
    """Архив доски для панели «архив»: свежие сверху."""
    user_id = _web_user(request)
    if user_id is None:
        return web.json_response({"error": "нет подписи Telegram"}, status=401)
    conn = request.app["state"].conn
    board_id = int(request.query.get("board", 0) or 0)
    if board.role_of(conn, user_id, board.area_for_board(conn, board_id)) is None:
        return web.json_response({"error": "нет доступа к этой доске"}, status=403)
    return web.json_response([
        {"id": int(t["id"]), "title": str(t["title"]),
         "column": board.column(conn, int(t["column_id"]))["name"],
         "archived_at": t["archived_at"]}
        for t in board.archived_tasks(conn, board_id)
    ])


async def handle_web_gantt(request: web.Request) -> web.Response:
    """Гантт борда: строки по сохранённым расчётным датам, без пересчёта на чтение."""
    user_id = _web_user(request)
    if user_id is None:
        return web.json_response({"error": "нет подписи Telegram"}, status=401)
    conn = request.app["state"].conn
    board_id = int(request.query.get("board", 0) or 0)
    if board.role_of(conn, user_id, board.area_for_board(conn, board_id)) is None:
        return web.json_response({"error": "нет доступа к этой доске"}, status=403)
    return web.json_response(plan.gantt_data(conn, board_id))


async def handle_web_search(request: web.Request) -> web.Response:
    """Поиск по доске (/find): id, заголовок, колонка — клик открывает карточку."""
    user_id = _web_user(request)
    if user_id is None:
        return web.json_response({"error": "нет подписи Telegram"}, status=401)
    conn = request.app["state"].conn
    board_id = int(request.query.get("board", 0) or 0)
    if board.role_of(conn, user_id, board.area_for_board(conn, board_id)) is None:
        return web.json_response({"error": "нет доступа к этой доске"}, status=403)
    q = request.query.get("q", "").strip()
    if not q:
        return web.json_response([])
    return web.json_response([
        {"id": int(t["id"]), "title": str(t["title"]),
         "column": board.column(conn, int(t["column_id"]))["name"]}
        for t in board.search(conn, board_id, q)[:30]
    ])


async def handle_web_template(request: web.Request) -> web.Response:
    """Excel-форма импорта: пустая или с незакрытыми задачами (правка по ID)."""
    user_id = _web_user(request)
    if user_id is None:
        return web.json_response({"error": "нет подписи Telegram"}, status=401)
    state = request.app["state"]
    conn = state.conn
    board_id = int(request.query.get("board", 0) or 0)
    if board.role_of(conn, user_id, board.area_for_board(conn, board_id)) is None:
        return web.json_response({"error": "нет доступа к этой доске"}, status=403)
    with_tasks = request.query.get("mode", "") in ("tasks", "задачи", "план")
    tz = getattr(state, "tz", None) or times.get_tz("Europe/Moscow")
    data = xlsxio.form_xlsx(conn, board_id, tz, with_tasks=with_tasks)
    name = "board-plan.xlsx" if with_tasks else "board-form.xlsx"
    return web.Response(
        body=data,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


async def handle_web_attach(request: web.Request) -> web.Response:
    """Файл, загруженный с борда: сохраняем рядом с базой, чтобы его можно было перечитать."""
    user_id = _web_user(request)
    if user_id is None:
        return web.json_response({"error": "нет подписи Telegram"}, status=401)
    state = request.app["state"]
    conn = state.conn
    task_id = int(request.query.get("task", 0) or 0)
    data = await request.read()
    if not data:
        return web.json_response({"error": "пустой файл"}, status=400)
    name = request.query.get("name", "") or "file"
    try:
        with tx(conn):
            row = board.add_attachment(
                conn, task_id, user_id, "", str(request.content_type or ""), None, str(save_file(data, name))
            )
    except board.BoardError as exc:
        return web.json_response({"error": str(exc)}, status=403)
    return web.json_response({"ok": True, "attachment": _web_attachment(conn, row)})


async def handle_web_file(request: web.Request) -> web.Response:
    """Сохранённый файл вложения — картинка модалки."""
    user_id = _web_user(request)
    if user_id is None:
        return web.json_response({"error": "нет подписи Telegram"}, status=401)
    state = request.app["state"]
    conn = state.conn
    try:
        att = board.get_attachment(conn, int(request.match_info["attachment_id"]))
        area_id = board.area_for_board(conn, int(board.get_task(conn, int(att["task_id"]))["board_id"]))
    except board.BoardError as exc:
        return web.json_response({"error": str(exc)}, status=404)
    if board.role_of(conn, user_id, area_id) is None:
        return web.json_response({"error": "нет доступа к этой доске"}, status=403)
    saved = str(att.get("local_path") or "")
    if not saved or not Path(saved).exists():
        return web.json_response({"error": "файл не сохранён"}, status=404)
    return web.FileResponse(saved)


def create_app(state: Any) -> web.Application:
    app = web.Application()
    app["state"] = state
    app.router.add_get("/api/areas", handle_areas)
    app.router.add_get("/api/board", handle_board)
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/web/data", handle_web_data)
    app.router.add_get("/api/web/task", handle_web_task)
    app.router.add_post("/api/web/task", handle_web_task_post)
    app.router.add_get("/api/web/archived", handle_web_archived)
    app.router.add_get("/api/web/gantt", handle_web_gantt)
    app.router.add_get("/api/web/search", handle_web_search)
    app.router.add_get("/api/web/template", handle_web_template)
    app.router.add_post("/api/web/attach", handle_web_attach)
    app.router.add_get("/api/web/file/{attachment_id}", handle_web_file)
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
