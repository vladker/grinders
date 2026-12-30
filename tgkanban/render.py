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
    accept: str | None = None,
    effort: str | None = None,
    type_name: str | None = None,
    parent_ref: str | None = None,
    subtasks: list[dict[str, Any]] | None = None,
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
    if type_name:
        lines.append(f"🏷 тип: {esc(type_name)}")
    if recurrence:
        lines.append(f"🔁 повтор: {esc(recurrence)}")
    if accept:
        lines.append(f"🔎 <b>принимает:</b> {esc(accept)}")
    if effort:
        lines.append(f"⏱ {esc(effort)}")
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
    if parent_ref:
        lines.append(f"🧩 подзадача: {esc(parent_ref)}")
    if subtasks:
        closed = sum(1 for s in subtasks if s["closed_at"] is not None)
        lines.append(f"🧩 подзадачи {closed}/{len(subtasks)}:")
        for s in subtasks[:8]:
            mark = "✅" if s["closed_at"] is not None else "⬜"
            lines.append(f"  {mark} #{s['id']} {esc(s['title'])}")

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


def boss_report_text(
    mode: str, area_name: str, board_name: str, tasks: list[dict[str, Any]], tz: ZoneInfo, ts: int
) -> str:
    """Отчёт руководителю: «в работе» утром, «сделано» вечером."""
    if mode == "morning":
        head = f"<b>В работе · {esc(area_name)} / {esc(board_name)}</b>"
        if not tasks:
            return head + "\n<i>сейчас никто ни над чем не работает</i>"
        lines = [head, ""]
        for t in tasks:
            line = f"· #{t['id']} {esc(t['title'])} — {esc(str(t['column_name']))}"
            if t.get("assignee_nick") or t.get("assignee_name"):
                who = f"@{t['assignee_nick']}" if t.get("assignee_nick") else str(t["assignee_name"])
                line += f" · {esc(who)}"
            if t["due_at"] is not None:
                late = " 🔴" if int(t["due_at"]) < ts else ""
                line += f" · срок {stamp(t['due_at'], tz, '%d.%m')}{late}"
            lines.append(line)
    else:
        head = f"<b>Сделано сегодня · {esc(area_name)} / {esc(board_name)}</b>"
        if not tasks:
            return head + "\n<i>за день не закрыто ни одной задачи</i>"
        lines = [head, ""]
        for t in tasks:
            lines.append(
                f"✅ #{t['id']} {esc(t['title'])} "
                f"({stamp(t['closed_at'], tz, '%H:%M')})"
            )
    lines.append("")
    lines.append(f"<i>отчёт на {stamp(ts, tz, '%d.%m %H:%M')} · /menu «📣 отчёты» — выкл</i>")
    return "\n".join(lines)


def area_digest_text(area_name: str, data: dict[str, Any], tz: ZoneInfo, ts: int) -> str:
    """Сводка по области: одна картинка для всех досок сразу."""
    lines = [f"<b>Область · {esc(area_name)}</b>", ""]
    total = data["total"]
    lines.append(
        f"открытых {total['open']} · просрочено {total['late']} · "
        f"в блоке {total['blocked']} · закрыто за сутки {total['closed24']}"
    )
    lines.append("")
    for b in data["boards"]:
        lines.append(
            f"· {esc(b['name'])}: {b['open']} откр. · {b['late']} проср. · "
            f"{b['blocked']} блок · {b['closed24']} готово"
        )
    if data["per_person"]:
        lines.append("")
        lines.append("<b>кто чем занят</b>")
        for who, count in data["per_person"].items():
            lines.append(f"· {esc(who)} — {count}")
    lines.append("")
    lines.append(f"<i>сводка на {stamp(ts, tz, '%d.%m %H:%M')}</i>")
    return "\n".join(lines)


def weekly_report_text(
    area_name: str, data: dict[str, Any], tz: ZoneInfo, start: int, end: int
) -> str:
    """Недельный отчёт руководителю: итоги недели по области."""
    period = f"{stamp(start, tz, '%d.%m')} — {stamp(end - 1, tz, '%d.%m')}"
    lines = [f"<b>Неделя · {esc(area_name)}</b> · {period}", ""]
    span = data["median_span"]
    span_label = "—"
    if span:
        days, rem = divmod(span, 86400)
        span_label = f"{days} дн." if days else f"{max(1, rem // 3600)} ч."
    lines.append(
        f"закрыто <b>{data['closed']}</b> · сейчас просрочено <b>{data['late']}</b> · "
        f"медианный век задачи {span_label}"
    )
    if data["by_type"]:
        lines.append("")
        lines.append("<b>тип · задач · оценка → факт</b>")
        for row in data["by_type"]:
            est, sp = row.get("est"), row.get("sp")
            plan = (
                f"{_mins(est)} → {_mins(sp)}"
                if est or sp
                else "без времени"
            )
            lines.append(f"· {esc(str(row['name']))} · {row['n']} · {plan}")
    lines.append("")
    lines.append("<i>кнопка «📊 недельный отчёт» в 🧰 профи — выкл</i>")
    return "\n".join(lines)


def _mins(minutes: Any) -> str:
    if not minutes:
        return "—"
    hours, rest = divmod(int(minutes), 60)
    return f"{hours}ч{rest}м" if rest else f"{hours}ч"


def load_text(board_name: str, people: list[dict[str, Any]], tz: ZoneInfo, ts: int) -> str:
    """Загрузка людей: полоска из задач, просрочки красным."""
    head = f"<b>Загрузка · {esc(board_name)}</b>"
    if not people:
        return head + "\n<i>ни на ком задач нет</i>"
    lines = [head, ""]
    for person in people:
        bar = "█" * min(int(person["open"]), 12)
        late = f" · 🔴 {person['late']} просрочено" if person["late"] else ""
        soon = f" · ⏰ {person['due_within_days']} до срока" if person.get("due_within_days") else ""
        helping = f" · 👥 {person['helping']} помогает" if person.get("helping") else ""
        lines.append(f"{esc(person['name'])} — {person['open']} {bar}{late}{soon}{helping}")
    lines.append("")
    lines.append(f"<i>срез на {stamp(ts, tz, '%d.%m %H:%M')}</i>")
    return "\n".join(lines)


def focus_text(
    board_name: str,
    data: dict[str, Any],
    stuck: list[dict[str, Any]],
    tz: ZoneInfo,
    ts: int,
    blocked: dict[str, int] | None = None,
) -> str:
    """Где борд сейчас: колонки с лимитами и главное застоявшееся."""
    lines = [f"<b>Где борд сейчас · {esc(board_name)}</b>", ""]
    parts = []
    for name, count in data["by_status"].items():
        limit = data["limits"].get(name)
        if limit and count > int(limit):
            parts.append(f"⚠️ {esc(name)}: {count}/{limit}")
        else:
            parts.append(f"{esc(name)}: {count}")
    lines.append(" · ".join(parts))
    if stuck:
        lines.append("")
        lines.append("<b>застоялось</b>")
        for t in stuck[:6]:
            lines.append(
                f"⌛ #{t['id']} {esc(str(t['title'])[:50])} — {t['days_in_column']} дн. в "
                f"«{esc(str(t['column_name']))}»"
            )
    if blocked:
        lines.append("")
        reasons = " · ".join(f"{esc(name)} ×{count}" for name, count in blocked.items())
        lines.append(f"<b>🚫 блокировки:</b> {reasons}")
    lines.append("")
    lines.append(f"<i>срез на {stamp(ts, tz, '%d.%m %H:%M')}</i>")
    return "\n".join(lines)


def day_label(iso: Any) -> str:
    """Дата из плана (ISO) в вид дд.мм — так же читает борд."""
    if not iso:
        return "—"
    return f"{iso[8:10]}.{iso[5:7]}"


def plan_text(board_name: str, plan: dict[str, Any], tz: ZoneInfo, ts: int) -> str:
    """План борда: что сдвинулось, границы сетки и строки, которых касается цикл."""
    lines = [f"<b>План · {esc(board_name)}</b>", ""]
    lines.append(f"<b>пересчитано:</b> {plan.get('changed', 0)} из {len(plan['rows'])}")
    grid = plan.get("range") or {}
    if grid:
        lines.append(
            f"<b>сетка:</b> {day_label(grid['from'])} → {day_label(grid['to'])} · "
            f"{grid['workdays']} рабочих дней"
        )
    rows = [r for r in plan["rows"] if r["planned"]]
    if not rows:
        lines.append("ни у одной задачи нет опоры: ни старта, ни длительности, ни предшественника")
    else:
        lines.append("")
        for r in rows[:15]:
            if r["milestone"]:
                mark = "◇"
            elif r.get("cycle"):
                mark = "⤮"
            elif r.get("critical"):
                mark = "⚑"  # критический путь: резерв 0
            else:
                mark = ""
            lines.append(
                f"{mark}#{r['id']} {esc(str(r['title'])[:50])} — {day_label(r['start'])} → "
                f"{day_label(r['finish'])} ({r['duration']} р.дн.)"
            )
    cycles = [r for r in plan["rows"] if r.get("cycle")]
    if cycles:
        lines.append("")
        lines.append("<b>циклы:</b> " + ", ".join(f"#{r['id']}" for r in cycles))
    moved = [
        r for r in plan["rows"]
        if r.get("baseline_start") and r["baseline_start"] != r.get("start")
    ]
    if moved:
        lines.append("")
        lines.append(f"<b>бейзлайн:</b> сдвинуто {len(moved)} из {len(plan['rows'])}")
    lines.append("")
    lines.append(f"<i>расчёт на {stamp(ts, tz, '%d.%m %H:%M')}</i>")
    return "\n".join(lines)


def baseline_text(board_name: str, data: dict[str, Any], tz: ZoneInfo, ts: int) -> str:
    """Бейзлайн зафиксирован: снимок расчёта, от которого считается отклонение."""
    lines = [f"<b>Бейзлайн · {esc(board_name)}</b>", ""]
    lines.append(f"<b>зафиксировано:</b> {data.get('changed', 0)} из {len(data['rows'])}")
    grid = data.get("range") or {}
    if grid:
        lines.append(
            f"<b>сетка:</b> {day_label(grid['from'])} → {day_label(grid['to'])} · "
            f"{grid['workdays']} рабочих дней"
        )
    lines.append("")
    lines.append(f"<i>снимок на {stamp(ts, tz, '%d.%m %H:%M')}</i>")
    return "\n".join(lines)


def calendar_text(
    board_name: str,
    cal: dict[str, Any],
    themes: list[dict[str, Any]],
    tz: ZoneInfo,
    ts: int,
) -> str:
    """Календарь сроков: просрочено, ближайшие две недели, вехи тем."""
    lines = [f"<b>Сроки · {esc(board_name)}</b>", ""]
    if cal["late"]:
        lines.append("<b>🔴 просрочено</b>")
        for item in cal["late"][:10]:
            lines.append(
                f"#{item['id']} {esc(str(item['title'])[:50])} · {stamp(item['due_at'], tz, '%d.%m')} "
                f"({abs(item['days_left']):.0f} дн. назад)"
            )
        lines.append("")
    if cal["soon"]:
        lines.append("<b>⏰ ближайшие две недели</b>")
        for item in cal["soon"][:10]:
            lines.append(
                f"#{item['id']} {esc(str(item['title'])[:50])} · {stamp(item['due_at'], tz, '%d.%m')} "
                f"(через {item['days_left']:.0f} дн.)"
            )
        lines.append("")
    if themes:
        lines.append("<b>📅 вехи тем</b>")
        for item in themes:
            mark = "🔴" if int(item["due_at"]) < ts else "🗂"
            lines.append(f"{mark} {esc(str(item['title']))} · до {stamp(int(item['due_at']), tz, '%d.%m')}")
    if not (cal["late"] or cal["soon"] or themes):
        lines.append("<i>в ближайшие две недели сроков нет</i>")
    return "\n".join(lines).rstrip()


def standup_text(
    person: str,
    closed: list[dict[str, Any]],
    doing: list[dict[str, Any]],
    late: list[dict[str, Any]],
    tz: ZoneInfo,
    ts: int,
) -> str:
    """Стендап в личку: что закрыто, что на тебе, что горит."""
    lines = [f"<b>Стендап · {esc(person)}</b>", ""]
    if closed:
        lines.append("<b>закрыто за сутки</b>")
        for t in closed[:8]:
            lines.append(f"✅ #{t['id']} {esc(str(t['title'])[:50])}")
        lines.append("")
    if doing:
        lines.append("<b>на тебе</b>")
        for t in doing[:8]:
            lines.append(f"· #{t['id']} {esc(str(t['title'])[:50])} — {esc(str(t['column_name']))}")
        lines.append("")
    if late:
        lines.append("<b>🔴 горит</b>")
        for t in late[:8]:
            when = stamp(int(t["due_at"]), tz, "%d.%m")
            lines.append(f"#{t['id']} {esc(str(t['title'])[:50])} · срок {when}")
        lines.append("")
    if not (closed or doing or late):
        lines.append("<i>на тебе пусто</i>")
    lines.append(f"<i>{stamp(ts, tz, '%d.%m %H:%M')}</i>")
    return "\n".join(lines).rstrip()


def notice_text(kind: str, payload: dict[str, Any]) -> str:
    """Личное уведомление: назначили, упомянули, следишь за задачей."""
    title = esc(str(payload.get("title", ""))[:60])
    task = payload.get("task")
    if kind == "assign":
        return f"👤 тебя назначил на #{task} «{title}» {esc(str(payload.get('actor', '')))}"
    if kind == "helper":
        return f"👥 тебя добавил соисполнителем в #{task} «{title}» {esc(str(payload.get('actor', '')))}"
    if kind == "mention":
        return f"💬 тебя упомянул в #{task} «{title}» {esc(str(payload.get('actor', '')))}"
    if kind == "back":
        why = str(payload.get("reason", "")).strip()
        tail = f": {esc(why[:100])}" if why else ""
        return f"↩ #{task} «{title}» вернул тебе {esc(str(payload.get('actor', '')))}{tail}"
    if kind == "status":
        answer = str(payload.get("text", "")).strip()
        return (
            f"💬 {esc(str(payload.get('actor', '')))} ответил по #{task} «{title}»:\\n{esc(answer[:300])}"
        )
    if kind == "watch":
        actor = esc(str(payload.get("actor", "")))
        if payload.get("what") == "closed":
            return f"🏁 закрыта задача, за которой ты следишь: #{task} «{title}» ({actor})"
        text = str(payload.get("text", "")).strip()
        tail = f": {esc(text[:200])}" if text else ""
        return f"👁 комментарий к #{task} «{title}» от {actor}{tail}"
    return f"🔔 #{task} «{title}»"


def help_text() -> str:
    """Справка: команды латиницей, пояснения по-русски."""
    lines = ["<b>Канбан-бот: очередь задач команды</b>", "нажми /menu — всё делается кнопками"]
    lines.append("/help борд — справка только по теме (домены: борд, сроки, права…)")
    for title, body in _HELP_BLOCKS:
        lines.append(f"<b>{esc(title)}</b>\n<code>{esc(body)}</code>")
    return "\n\n".join(lines)


def help_blocks() -> dict[str, str]:
    """Справка по доменам для /help <домен>: имя блока -> текст."""
    return {str(title): str(body) for title, body in _HELP_BLOCKS}


_HELP_BLOCKS: list[tuple[str, str]] = [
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
            "/edit 12 новое название — переименовать · /desc 12 текст — описание («нет» — очистить) · "
            "/watch 12 — следить: закрытие и комментарии придут в личку (/watch off 12 снять) · "
            "/check 12 add пункт · /check 12 2 отметить · /check 12 del 2 снять · "
            "/block 12 причина · /back 12 причина — вернуть задачу выдавшему (с заметкой) · "
            "/ask @ivan статус — спросить у человека по всем его задачам · /ask all — по всем "
            "сразу (кнопка в /menu → люди) · "
            "/helper 12 @anna — соисполнитель: может править задачу и считается в /load "
            "как на полноценной; повторное нажатие снимает · кнопка «👥 соисполнители» на карточке · "
            "/sub 12 текст — подзадача: живёт в карточке родителя, а доска, сводки и /load считают "
            "родителя · кнопка «🧩 подзадача»",
        ),
        ("сроки", "/due 12 завтра · /prio 12 высокий · /label 12 hotfix"),
        (
            "план",
            "/план — расставить даты по зависимостям: длительность в рабочих днях, "
            "ручной старт — ограничение «не ранее», лаг добавляется после следующего "
            "рабочего дня предшественника · /baseline — зафиксировать бейзлайн (снимок дат), "
            "⚑ — критический путь (без резерва) · кнопки «⟳ пересчёт» и «⛳ бейзлайн» на веб-борде",
        ),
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
        (
            "наблюдение",
            "/focus — где борд: лимиты и застоявшиеся задачи · /load — загрузка людей · "
            "/calendar 30 — сроки и вехи тем на N дней · /digest — сводка сейчас · "
            "/digest area — сводка по всем доскам области · /digest 09:30 — время сводки в чат",
        ),
        (
            "уведомления",
            "/notify on|off — лички «тебя назначили» и «тебя упомянули» · "
            "/notify standup 09:30 — утренний стендап в личку · /notify standup off · "
            "в выходные и ночью бот молчит, всё накопленное приходит в рабочее окно · "
            "/quiet 20-08 — ночное окно, /quiet off — ночью не молчать",
        ),
        (
            "приёмка и время",
            "/review 12 @anna — закрывает только заказчик (кнопка «🔎 приёмка») · "
            "/review 12 - — снять · /est 12 2ч — оценка · /spent 12 1ч30м — приписать время",
        ),
        (
            "отпуск и масса",
            "/away 20.01 — отпуск: напоминания ждут · /away нет — снять · "
            "/give @anna @ivan — передать все открытые дела · "
            "/bulk close 3 5 7 · /bulk move в_работе 3 · /bulk assign @ivan 3 · /bulk prio высокий 3",
        ),
        (
            "типы и шаблоны",
            "/type — список · /type create Bug · /type 12 bug — тип на задаче · /type del Bug · "
            "/tpl save 12 Командировка — сохранить образец · /tpl Командировка — родить задачу · "
            "/tpl del Командировка",
        ),
        (
            "правила и ссылка",
            "/flow — кто как двигает задачи · /flow add Очередь В_работе исполнитель · /flow del N · "
            "/flow clear — снять всё · /board link Доска — гостевая ссылка (наблюдатель), "
            "/board unlink Доска — выключить",
        ),
        (
            "внешний мир",
            "/hook add https://… create,move,close — исходящие вебхуки · /hook · /hook del N · "
            "/apikey create Название — ключ HTTP-API (показать один раз) · /apikey del N · "
            "сервер включается переменной TGKANBAN_API_PORT",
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
            "/undo · /undo list — выбрать, что отменять · /del 12 — удалить задачу (спросит) · "
            "/export csv|xlsx|json · /import (CSV-файл) · /digest "
            "· /usage — журнал области · "
            "отчёты руководителю: день 10:00/18:00 и неделя по понедельникам — тумблеры в 🧰 профи · "
            "застой-алерты: застой 5 дней — бот сам пишет руководителям, блок дольше 5 дней — "
            "спрашивает кнопками (тумблер в 🧰 профи)",
        ),
        (
            "календарь",
            "/calendar 30 — сроки и вехи текстом · /calendar ics — файл .ics: открытые сроки "
            "и вехи тем в твоём календаре (Outlook, Google)",
        ),
        ("меню", "/menu — все действия кнопками: ничего печатать не нужно, бот сам спросит, что он хочет"),
        (
            "ссылки",
            "/link 12 — ссылку можно переслать кому угодно · "
            "/share 12 @anna — карточка уйдёт человеку в личку",
        ),
        (
            "картинки",
            "/pic — картинка борда в чат · /pic heat [Доска] — heatmap закрытых задач за 12 недель",
        ),
        (
            "доски",
            "/board list · /board create Общая · /board use Общая — этот чат ведёт другую доску · "
            "/board rename старое новое · /board archive Общая · /board unarchive Общая · "
            "/board delete Общая (спросит)",
        ),
    ]
