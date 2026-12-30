"""Excel-форма борда: генератор бланка и чтение заполненной формы для /import.

Лист «Задачи» — одна строка = задача (или обновление по колонке ID). Справочники
области уходят на скрытый лист «Справочник» и подпираются выпадающей валидацией,
чтобы
колонка/исполнитель/ярлык нельзя было написать криво. «Инструкция» объясняет
форматы. Форму скачивают с борда (кнопка «⬇ форма») или берут у бота (/template),
заполняют и возвращают боту в /import.
"""

from __future__ import annotations

import io
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from . import board, plan

# (заголовок, ключ строки импорта, ширина) — порядок колонок бланка
COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("ID", "id", 7),
    ("№", "no", 5),
    ("Задача", "title", 42),
    ("Описание", "description", 30),
    ("Колонка", "column", 14),
    ("Исполнитель", "assignee", 16),
    ("Приоритет", "priority", 12),
    ("Срок", "due", 12),
    ("Ярлыки", "labels", 18),
    ("Тип", "type", 12),
    ("Тема", "theme", 14),
    ("Чек-лист", "checklist", 26),
    ("Подзадачи", "subtasks", 26),
    ("Оценка, ч", "estimate", 10),
    ("Старт", "start", 12),
    ("Длительность, раб.дн", "duration", 14),
    ("Веха", "milestone", 8),
    ("Предшественники", "preds", 16),
    ("Лаг, дн", "lag", 8),
    # расчёт и бейзлайн — только для чтения: импорт их игнорирует, ручные поля выше
    ("Расчёт: старт", "calc_start", 12),
    ("Расчёт: финиш", "calc_finish", 12),
    ("Бейзлайн: старт", "baseline_start", 13),
    ("Бейзлайн: финиш", "baseline_finish", 13),
    ("Крит. путь", "critical", 10),
)

EXAMPLE = {
    "title": "пример: подготовить отчёт (удали эту строку)",
    "description": "что именно входит",
    "column": "очередь",
    "priority": "обычный",
    "due": "09.01.2026",
    "labels": "срочно,отчёт",
    "checklist": "собрать данные;проверить цифры",
    "subtasks": "черновик;согласовать",
    "estimate": "3",
    "start": "05.01.2026",
    "duration": "3",
    "preds": "",
    "lag": "",
}

HEADER_FILL = PatternFill("solid", fgColor="DDEBF7")
EXAMPLE_FONT = Font(italic=True, color="808080")

INSTRUCTIONS = (
    "Как заполнять",
    "",
    "• одна строка = задача; колонка «Задача» обязательна, остальные — по желанию;",
    "• ID заполнен — задача обновляется (пустая клетка = не трогать), ID пуст — создаётся новая;",
    "• № — номер строки, на него ссылаются «Предшественники» (например «3;5»);",
    "• сроки и старт: дд.мм.гггг (время — если нужно: дд.мм.гггг 14:00);",
    "• ярлыки, чек-лист, подзадачи, предшественники — списки через «;»;",
    "• приоритет: низкий / обычный / высокий / критичный (или 0..3);",
    "• веха — «да» (задача нулевой длительности); лаг — рабочих дней после предшественника;",
    "• «Старт/Длительность/Предшественники» пригодятся для вида «гантт»; канбан-план",
    "  работает и без них;",
    "• «Расчёт/Бейзлайн/Крит. путь» — только для чтения: это результат /план и /baseline,", 
    "  импорт их не меняет;",
    "• серую строку «пример:» удали перед импортом.",
    "",
    "Отдай заполненный файл боту командой /import (или просто пришли файл).",
)


def _ref_lists(conn, board_id: int) -> dict[str, list[str]]:
    """Значения справочников области для валидации колонок бланка."""
    area_id = board.area_for_board(conn, board_id)
    return {
        "Колонка": [str(c["name"]) for c in board.columns_of(conn, board_id)],
        "Исполнитель": [
            board.display_name(conn, int(m["user_id"])) for m in board.members(conn, area_id)
        ],
        "Приоритет": [board.PRIO_LABEL[p] for p in sorted(board.PRIO_LABEL)],
        "Ярлыки": [str(x["name"]) for x in board.list_labels(conn, area_id)],
        "Тип": [str(x["name"]) for x in board.list_types(conn, area_id)],
        "Тема": [str(x["title"]) for x in board.list_themes(conn, area_id, status=None)],
    }


def form_xlsx(conn, board_id: int, tz: ZoneInfo, *, with_tasks: bool = False) -> bytes:
    """Бланк импорта: пусто или с текущими незакрытыми задачами (update-by-ID)."""
    wb = Workbook()
    sheet = wb.active
    sheet.title = "Задачи"
    for idx, (title, _key, width) in enumerate(COLUMNS, start=1):
        cell = sheet.cell(row=1, column=idx, value=title)
        cell.font = Font(bold=True)
        cell.fill = HEADER_FILL
        sheet.column_dimensions[get_column_letter(idx)].width = width
    keys = [key for _t, key, _w in COLUMNS]
    if not with_tasks:
        for idx, key in enumerate(keys, start=1):
            sheet.cell(row=2, column=idx, value=EXAMPLE.get(key, "")).font = EXAMPLE_FONT
        sheet.freeze_panes = "A2"
        _add_reference_sheet(wb, conn, board_id)
        _add_instructions(wb)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    zone = tz
    gantt = {int(r["id"]): r for r in plan.gantt_data(conn, board_id)["rows"]}
    row_no = 2
    for t in board.board_tasks(conn, board_id):  # незакрытые, без подзадач
        checks = board.checks_of(conn, int(t["id"]))
        children = board.children_of(conn, int(t["id"]))
        values = {
            "id": int(t["id"]),
            "no": row_no - 1,
            "title": str(t["title"]),
            "description": t["description"] or "",
            "column": board.column(conn, int(t["column_id"]))["name"],
            "assignee": board.display_name(conn, t["assignee_id"]) if t["assignee_id"] is not None else "",
            "priority": board.PRIO_LABEL[int(t["priority"] or 1)],
            "due": _date_str(t["due_at"], zone),
            "labels": ";".join(board.labels_of(conn, int(t["id"]))),
            "type": board.type_of(conn, int(t["id"])) or "",
            "theme": _theme_title(conn, t),
            "checklist": ";".join(str(c["text"]) for c in checks),
            "subtasks": ";".join(str(s["title"]) for s in children),
            "estimate": round(int(t["planned_min"] or 0) / 60.0, 1) if t["planned_min"] else "",
            "start": _date_str(t["start_at"], zone),
            "duration": t["duration_days"] if t["duration_days"] is not None else "",
            "milestone": "да" if t["duration_days"] == 0 else "",
            "preds": ";".join(
                str(b["id"]) for b in board.blockers_of(conn, int(t["id"]))
            ),
            "lag": "",
            "calc_start": _date_str(t["calc_start"], zone),
            "calc_finish": _date_str(t["calc_finish"], zone),
            "baseline_start": _date_str(t["baseline_start"], zone),
            "baseline_finish": _date_str(t["baseline_finish"], zone),
            "critical": "да" if gantt.get(int(t["id"]), {}).get("critical") else "",
        }
        for idx, key in enumerate(keys, start=1):
            sheet.cell(row=row_no, column=idx, value=values[key])
        row_no += 1
    sheet.freeze_panes = "A2"
    _add_reference_sheet(wb, conn, board_id)
    _add_instructions(wb)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _date_str(ts: object, zone: ZoneInfo) -> str:
    if ts is None:
        return ""
    return datetime.fromtimestamp(int(ts), zone).strftime("%d.%m.%Y")


def _theme_title(conn, t) -> str:
    if t["theme_id"] is None:
        return ""
    row = conn.execute("SELECT title FROM themes WHERE id = ?", (t["theme_id"],)).fetchone()
    return str(row["title"]) if row else ""


def _add_reference_sheet(wb: Workbook, conn, board_id: int) -> None:
    """Скрытый лист со списками области + выпадашки на колонках листа «Задачи»."""
    refs = _ref_lists(conn, board_id)
    ref = wb.create_sheet("Справочник")
    col = 1
    for name, values in refs.items():
        ref.cell(row=1, column=col, value=name)
        for r, v in enumerate(values, start=2):
            ref.cell(row=r, column=col, value=v)
        if not values:
            continue
        letter = get_column_letter(col)
        dv = DataValidation(
            type="list", formula1=f"='Справочник'!${letter}$2:${letter}${len(values) + 1}",
            allow_blank=True, showErrorMessage=False,
        )
        wb["Задачи"].add_data_validation(dv)
        header = next(h for h, _k, _w in COLUMNS if name == h)
        idx = next(i for i, (h, _k, _w) in enumerate(COLUMNS, start=1) if h == header)
        dv.add(f"{get_column_letter(idx)}2:{get_column_letter(idx)}500")
        col += 1
    ref.sheet_state = "hidden"


def _add_instructions(wb: Workbook) -> None:
    note = wb.create_sheet("Инструкция")
    note.column_dimensions["A"].width = 90
    for r, line in enumerate(INSTRUCTIONS, start=1):
        cell = note.cell(row=r, column=1, value=line)
        if r == 1:
            cell.font = Font(bold=True)


def rows_from_xlsx(data: bytes) -> list[dict[str, str]]:
    """Заполненная форма → строки импорта (те же ключи, что у parse_import)."""
    wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    sheet = wb["Задачи"] if "Задачи" in wb.sheetnames else wb.active
    header: list[str] | None = None
    out: list[dict[str, str]] = []
    for raw in sheet.iter_rows(values_only=True):
        cells = [_cell_text(v) for v in raw]
        if not any(cells):
            continue
        mapped = [board.IMPORT_ALIASES.get(c.lower()) for c in cells]
        if header is None and any(mapped):
            header = [m or "" for m in mapped]
            continue
        if header is None:
            continue
        row = {k: v for k, v in zip(header, cells, strict=False) if k and v}
        if row.get("title", "").lower().startswith("пример"):
            continue
        if row:
            out.append(row)
    return out


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y") + (
            "" if (value.hour, value.minute) == (0, 0) else f" {value.strftime('%H:%M')}"
        )
    if isinstance(value, date):
        return value.strftime("%d.%m.%Y")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()
