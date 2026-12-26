# Интерфейсные строки по-русски: кириллица рядом с латинскими названиями команд
# выглядит «похожей на латиницу» для линтера, но именно так их и читает человек.
"""Тексты для чата: карточка задачи, лента колонки, сводка дня, справка.

Запросов к базе здесь нет: функции получают уже выбранные словари, поэтому их
легко проверять без мессенджера.
"""

from __future__ import annotations

from datetime import datetime
from html import escape
from typing import Any
from zoneinfo import ZoneInfo

PRIO_BADGE = {0: "🔵 низкий", 1: "⚪ обычный", 2: "🟠 высокий", 3: "🔴 критичный"}
PRIO_DOT = {0: "🔹", 1: "▪️", 2: "🔸", 3: "🔺"}
KIND_ICON = {
    "backlog": "🗄",
    "queue": "🚦",
    "doing": "🔨",
    "blocked": "⛔",
    "review": "🔍",
    "done": "✅",
}


def plain(value: Any) -> str:
    """Текст для кнопки: без разметки и переносов."""
    text = str(value)
    for a, b in (("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"')):
        text = text.replace(a, b)
    return " ".join(text.split())


def esc(value: Any) -> str:
    return escape("" if value is None else str(value))


def stamp(ts: Any, tz: ZoneInfo, fmt: str = "%d.%m %H:%M") -> str:
    """Время в поясе человека, а не в поясе сервера."""
    if ts is None:
        return ""
    return datetime.fromtimestamp(int(ts), tz).strftime(fmt)


def due_line(due_at: Any, tz: ZoneInfo, ts: int) -> str:
    if due_at is None:
        return ""
    when = int(due_at)
    if when < ts:
        return f"🔴 просрочено на {(ts - when) / 86400.0:.0f} дн. ({stamp(due_at, tz)})"
    icon = "⏰" if when - ts > 86400 else "⚡"
    return f"{icon} {stamp(due_at, tz)}"


def wip_line(column: dict[str, Any], count: int) -> str:
    limit = column["wip_limit"]
    if limit is None:
        return str(count)
    return f"{count}/{limit}" + (" ⚠️" if count >= int(limit) else "")


DELETED_CARD = "🗑 задача удалена"


def card_text(
    task: dict[str, Any],
    column: dict[str, Any],
    *,
    assignee: str,
    creator: str,
    labels: list[str],
    checks: list[dict[str, Any]],
    notes: int,
    attachments: int,
    blockers: list[dict[str, Any]],
    dependents: list[dict[str, Any]],
    column_count: int,
    tz: ZoneInfo,
    ts: int,
    description: str | None = None,
    channel: str | None = None,
    theme: str | None = None,
    helpers: list[str] | None = None,
    recurrence: str | None = None,
) -> str:
    """Карточка задачи: то, что человек читает с телефона."""
    icon = KIND_ICON.get(str(column["kind"]), "📄")
    badge = PRIO_BADGE[int(task["priority"] or 1)]
    lines = [f"<b>#{task['id']}</b> {esc(task['title'])}", ""]
    lines.append(f"{icon} {esc(column['name'])} ({wip_line(column, column_count)}) · {badge}")

    facts = [f"👤 {esc(assignee)}"]
    due = due_line(task["due_at"], tz, ts)
    if due:
        facts.append(due)
    lines.append(" · ".join(facts))

    if task["blocked_reason"]:
        lines.append(f"⛔ {esc(task['blocked_reason'])}")
    if theme:
        lines.append(f"🗂 <b>тема:</b> {esc(theme)}")
    if recurrence:
        lines.append(f"🔁 повтор: {esc(recurrence)}")
    if channel:
        lines.append(f"📮 сдавать результат: {esc(channel)}")
    if helpers:
        lines.append("👥 помогают: " + ", ".join(esc(h) for h in helpers))
    if labels:
        lines.append("🏷 " + " ".join(f"#{esc(x)}" for x in labels))
    if checks:
        done = sum(1 for c in checks if c["done"])
        lines.append(f"☑️ {done}/{len(checks)}")
        for c in checks[:8]:
            mark = "✅" if c["done"] else "⬜"
            lines.append(f"  {mark} {esc(c['text'])}")

    open_blocks = [b for b in blockers if b["closed_at"] is None]
    if open_blocks:
        lines.append("⛓ ждёт: " + ", ".join(f"#{b['id']} {esc(b['title'])}" for b in open_blocks))
    if dependents:
        waiting = ", ".join(f"#{d['id']}" for d in dependents)
        lines.append(f"⛓ ждут её: {waiting}")

    extra = []
    if notes:
        extra.append(f"💬 {notes}")
    if attachments:
        extra.append(f"📎 {attachments}")
    if extra:
        lines.append(" · ".join(extra))

    if description:
        lines.append("")
        lines.append(esc(description))
    lines.append("")
    lines.append(f"<i>создал {esc(creator)}, {stamp(task['created_at'], tz)}</i>")
    return "\n".join(lines)


def feed_text(
    column: dict[str, Any], tasks: list[dict[str, Any]], names: dict[int, str], tz: ZoneInfo, ts: int
) -> str:
    """Закреплённая лента колонки: живая доска в чате."""
    icon = KIND_ICON.get(str(column["kind"]), "📄")
    head = f"<b>{icon} {esc(column['name'])}</b> — {wip_line(column, len(tasks))}"

    if not tasks:
        return f"{head}\n<i>пусто</i>"
    lines = [head, ""]
    for t in tasks:
        dot = PRIO_DOT[int(t["priority"] or 1)]
        who = names.get(int(t["assignee_id"] or 0), "—")
        due = ""
        if t["due_at"] is not None:
            due = " 🔴" if int(t["due_at"]) < ts else f" ⏰{stamp(t['due_at'], tz, '%d.%m')}"
        if t.get("recurrence"):
            due += " 🔁"
        lines.append(f"{dot} <b>#{t['id']}</b> {esc(str(t['title'])[:70])} · {esc(who)}{due}")
    return "\n".join(lines)


def boards_line(boards: list[dict[str, Any]], current_id: int) -> str:
    """Список досок области прямо в ленте: видно, куда можно переключиться."""
    parts = []
    for item in boards:
        name = esc(str(item["name"]))
        parts.append(f"<b>▸ {name}</b>" if int(item["id"]) == current_id else name)
    return "🗂 доски: " + " · ".join(parts) if parts else "🗂 досок нет"


def sort_by_due(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Просроченные и скорые наверх; без срока — в конец."""
    return sorted(
        tasks,
        key=lambda t: (t["due_at"] is None, int(t["due_at"] or 0), -int(t["priority"] or 1), int(t["id"])),
    )


def mine_text(
    owner: str,
    tasks: list[dict[str, Any]],
    tz: ZoneInfo,
    ts: int,
    *,
    mode: str = "due",
    order: list[str] | None = None,
    boards: list[dict[str, Any]] | None = None,
    current_board: int = 0,
) -> str:
    """Лента человека: его задачи по сроку или разложенные по статусам."""
    late = [t for t in tasks if t["due_at"] is not None and int(t["due_at"]) < ts]
    head = f"<b>👤 {esc(owner)}</b> — {len(tasks)} задач" + (f", из них 🔴 {len(late)}" if late else "")
    lines = [head, ""]
    if not tasks:
        return head + "\n<i>на тебе ничего нет</i>"

    def row(t: dict[str, Any]) -> str:
        dot = PRIO_DOT[int(t["priority"] or 1)]
        due = due_line(t["due_at"], tz, ts)
        where = f" · {KIND_ICON.get(str(t.get('column_kind', '')), '📄')} {esc(t['column_name'])}"
        tail = f"{due}" if due else ""
        return f"{dot} <b>#{t['id']}</b> {esc(str(t['title'])[:60])}{where}" + (
            f"\n     {tail}" if tail else ""
        )

    if mode == "status":
        wanted = order or sorted({str(t["column_name"]) for t in tasks})
        by_column: dict[str, list[dict[str, Any]]] = {}
        for t in tasks:
            by_column.setdefault(str(t["column_name"]), []).append(t)
        for name in wanted:
            group = by_column.pop(name, [])
            if not group:
                continue
            lines.append(f"<b>{esc(name)}</b> · {len(group)}")
            for t in sort_by_due(group):
                lines.append(row(t))
            lines.append("")
        for name, group in by_column.items():
            lines.append(f"<b>{esc(name)}</b> · {len(group)}")
            for t in sort_by_due(group):
                lines.append(row(t))
    else:
        for t in sort_by_due(tasks):
            lines.append(row(t))

    if boards:
        lines.append("")
        lines.append(boards_line(boards, current_board))
    return "\n".join(lines).rstrip()


def digest_text(area_name: str, board_name: str, data: dict[str, Any], tz: ZoneInfo, ts: int) -> str:
    """Сводка дня в группу."""
    lines = [f"<b>Сводка · {esc(area_name)} / {esc(board_name)}</b>", ""]
    lines.append(" · ".join(f"{esc(name)}: {count}" for name, count in data["counts"].items()))

    if data["per_person"]:
        lines.append("")
        lines.append("<b>кто что держит</b>")
        for who, count in data["per_person"].items():
            lines.append(f"· {esc(who)} — {count}")

    if data["late"]:
        lines.append("")
        lines.append("<b>просрочено</b>")
        for t in data["late"][:8]:
            lines.append(f"🔴 #{t['id']} {esc(t['title'])} ({stamp(t['due_at'], tz, '%d.%m')})")

    if data["stale"]:
        lines.append("")
        lines.append("<b>застряло без движения</b>")
        for t in data["stale"]:
            lines.append(f"⌛ #{t['id']} {esc(t['title'])} — {t['age_days']} дн. в «{esc(t['column_name'])}»")

    lines.append("")
    lines.append(
        f"<i>закрыто за сутки: {data['closed_yesterday']}</i> · сводка на {stamp(ts, tz, '%d.%m %H:%M')}"
    )
    return "\n".join(lines)


def help_text() -> str:
    """Справка: команды латиницей, пояснения по-русски."""
    blocks = [
        ("борд", "/show очередь · /pin очередь · /pin off · /next · /mine · /id 12"),
        ("создать", "/add @anna починить экспорт #bug приоритет высокий срок 12.12"),
        (
            "из чата",
            "ответ на сообщение или пересылка — бот предложит создать задачу · "
            "/add в ответе берёт название из сообщения",
        ),
        ("двигать", "кнопки на карточке или /move 12 в работе"),
        (
            "детали",
            "/note 12 комментарий · /note del 34 снять заметку · "
            "/check 12 add пункт · /check 12 2 отметить · /check 12 del 2 снять · "
            "/block 12 причина",
        ),
        ("сроки", "/due 12 завтра · /prio 12 высокий · /label 12 hotfix"),
        (
            "ярлыки",
            "/labels словарь области · /label create hotfix · /label rename старое новое · "
            "/label delete hotfix · /label color hotfix 🔴",
        ),
        (
            "темы",
            "/theme Релиз — создать · /theme 12 Релиз — создать и привязать · "
            "/theme 12 - — снять · /theme delete Релиз — удалить пустую · "
            "/theme due Релиз 15.03 — веха темы · "
            "/themes all — и закрытые тоже · кнопка «🗂 тема» на карточке",
        ),
        (
            "повторы",
            "/repeat 12 каждый день · по будням · каждый пн · каждые 3 дня · каждый месяц · "
            "нет — снять · закрыл экземпляр — следующий завод сам",
        ),
        ("связи", "/depends 12 8 · /depends 12 -8 — снять зависимость · /stale 5 · /find отчёт"),
        (
            "архив",
            "/archive — список архива доски · /archive 12 — спрятать задачу · "
            "/archive off 12 — вернуть · кнопка «🗄 архив» на карточке",
        ),
        (
            "фильтры",
            "/views — список · /view create имя [колонка очередь · ярлык #важное · "
            "приоритет высокий · для @anna · все · архив · текст] · /view run 3 · "
            "/view share 3 @anna · /view del 3",
        ),
        (
            "области",
            "/area create Название · /area rename Новое имя · /area archive · /area unarchive · "
            "/area delete (спросит) · /area transfer @anna",
        ),
        (
            "команды",
            "/team create бэкенд [все] · /team rename старое новое · /team delete бэкенд · "
            "/team leave бэкенд",
        ),
        (
            "права",
            "/people · /people leave · /people remove @bob · /role set @bob руководитель · "
            "/role transfer @anna · /limit doing 3",
        ),
        (
            "страховка",
            "/undo · /undo list — выбрать, что отменять · /export · /digest · /usage — журнал области",
        ),
        ("меню", "/menu — все действия кнопками: ничего печатать не нужно, бот сам спросит, что он хочет"),
        (
            "ссылки",
            "/link 12 — ссылку можно переслать кому угодно · "
            "/share 12 @anna — карточка уйдёт человеку в личку",
        ),
        (
            "доски",
            "/board list · /board create Общая · /board use Общая — этот чат ведёт другую доску · "
            "/board rename старое новое · /board archive Общая · /board unarchive Общая · "
            "/board delete Общая (спросит)",
        ),
    ]

    lines = ["<b>Канбан-бот: очередь задач команды</b>", "нажми /menu — всё делается кнопками"]
    for title, body in blocks:
        lines.append(f"<b>{esc(title)}</b>\n<code>{esc(body)}</code>")
    return "\n\n".join(lines)
