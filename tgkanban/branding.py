"""Аватарка бота: два бурундука грузят орехи в перемалыватель.

Рисунок плоский и векторный, рисуется Pillow'ом без внешних файлов:
его можно перегенерировать и положить в репозиторий рядом с кодом.
"""

from __future__ import annotations

import contextlib
import math
from pathlib import Path
from typing import Any

from aiogram import Bot
from aiogram.methods import SetMyName, SetMyProfilePhoto
from aiogram.types import FSInputFile, InputProfilePhotoStatic
from PIL import Image, ImageDraw, ImageOps

SIZE = 640
BG = "#F6E7CB"
BAND = "#F1D9AE"
HALO = "#F2B33D"
OUTLINE = "#3A2A1C"
FUR = "#B26A34"
FUR_DARK = "#8C4E22"
BELLY = "#E9CDA8"
MUZZLE = "#F4E6D2"
EAR = "#E9A87C"
STRIPE = "#5B3A1E"
DARK = "#2B2118"
METAL = "#BAC4CE"
METAL_DARK = "#6E7885"
NUT = "#C98A4B"
NUT_CAP = "#7A4B22"


def _ellipse(d: ImageDraw.ImageDraw, box: list[float], fill: str, width: int = 5) -> None:
    d.ellipse(box, fill=fill, outline=OUTLINE, width=width)


def _chipmunk(side: int) -> Image.Image:
    """Бурундук на задних лапках с орехом над головой; side=1 смотрит вправо."""
    canvas = Image.new("RGBA", (260, 340), (0, 0, 0, 0))
    d = ImageDraw.Draw(canvas)

    # хвост: большой серп за спиной
    d.pieslice([8, 96, 150, 300], 200, 350, fill=FUR_DARK, outline=OUTLINE, width=5)
    d.pieslice([34, 128, 128, 268], 200, 350, fill=FUR, outline=OUTLINE, width=4)

    # тело и живот
    _ellipse(d, [74, 150, 206, 320], FUR)
    _ellipse(d, [96, 188, 190, 312], BELLY, width=3)
    # полоски на спинке
    for x in (92, 108, 124):
        d.line([x, 168, x - 6, 214], fill=STRIPE, width=6)

    # лапки внизу
    _ellipse(d, [92, 296, 140, 330], FUR_DARK, width=4)
    _ellipse(d, [146, 296, 194, 330], FUR_DARK, width=4)

    # руки подняты: держат орех над головой
    d.line([96, 196, 118, 128], fill=FUR, width=22)
    d.line([186, 196, 164, 128], fill=FUR, width=22)
    d.line([96, 196, 118, 128], fill=OUTLINE, width=4)
    d.line([186, 196, 164, 128], fill=OUTLINE, width=4)

    # голова
    _ellipse(d, [86, 74, 208, 196], FUR)
    _ellipse(d, [118, 122, 190, 190], MUZZLE, width=3)
    # ушки
    _ellipse(d, [84, 54, 130, 104], FUR)
    _ellipse(d, [98, 66, 122, 94], EAR, width=2)
    _ellipse(d, [164, 54, 210, 104], FUR)
    _ellipse(d, [172, 66, 196, 94], EAR, width=2)
    # щёки, нос, глаза
    d.ellipse([124, 150, 150, 174], fill=MUZZLE, outline=STRIPE, width=3)
    d.ellipse([152, 150, 178, 174], fill=MUZZLE, outline=STRIPE, width=3)
    d.ellipse([140, 146, 156, 160], fill=DARK)
    d.ellipse([112, 112, 134, 134], fill="#FFFFFF", outline=OUTLINE, width=3)
    d.ellipse([160, 112, 182, 134], fill="#FFFFFF", outline=OUTLINE, width=3)
    d.ellipse([118, 118, 130, 130], fill=DARK)
    d.ellipse([166, 118, 178, 130], fill=DARK)
    d.arc([128, 156, 172, 182], 20, 160, fill=STRIPE, width=4)
    # усики
    d.line([188, 158, 226, 150], fill=OUTLINE, width=3)
    d.line([188, 166, 226, 172], fill=OUTLINE, width=3)

    # жёлудь в лапах
    d.ellipse([110, 66, 176, 132], fill=NUT, outline=OUTLINE, width=5)
    d.pieslice([104, 56, 182, 108], 180, 360, fill=NUT_CAP, outline=OUTLINE, width=5)
    d.line([140, 56, 140, 40], fill=OUTLINE, width=6)

    if side < 0:
        canvas = ImageOps.mirror(canvas)
    return canvas


def _grinder(d: ImageDraw.ImageDraw, cx: int, top: int) -> None:
    """Воронка, корпус с шестернёй и горка перемолотого ореха."""
    d.polygon(
        [cx - 130, top, cx + 130, top, cx + 78, top + 96, cx - 78, top + 96], fill=METAL, outline=OUTLINE
    )
    d.rectangle([cx - 84, top + 96, cx + 84, top + 190], fill=METAL_DARK, outline=OUTLINE, width=5)
    d.rectangle([cx - 60, top + 116, cx + 60, top + 140], fill=METAL, outline=OUTLINE, width=4)
    d.line([cx - 46, top + 12, cx - 30, top + 82], fill=OUTLINE, width=4)
    d.line([cx + 46, top + 12, cx + 30, top + 82], fill=OUTLINE, width=4)
    d.line([cx, top + 8, cx, top + 84], fill=OUTLINE, width=4)

    # шестерня сбоку
    for angle in range(0, 360, 30):
        x0 = cx + 118 + 40 * math.cos(math.radians(angle))
        y0 = top + 132 + 40 * math.sin(math.radians(angle))
        x1 = cx + 118 + 58 * math.cos(math.radians(angle))
        y1 = top + 132 + 58 * math.sin(math.radians(angle))
        d.line([x0, y0, x1, y1], fill=OUTLINE, width=10)
    d.ellipse([cx + 78, top + 92, cx + 158, top + 172], fill=METAL, outline=OUTLINE, width=5)
    d.ellipse([cx + 104, top + 118, cx + 132, top + 146], fill=BG, outline=OUTLINE, width=4)

    # что высыпается снизу
    for i, (dx, r) in enumerate([(-64, 9), (-40, 12), (-14, 10), (12, 13), (38, 11), (62, 9)]):
        d.ellipse(
            [cx + dx - r, top + 196 - r + (i % 2) * 6, cx + dx + r, top + 196 + r + (i % 2) * 6],
            fill=NUT,
            outline=OUTLINE,
            width=3,
        )
    d.arc([cx - 92, top + 176, cx + 92, top + 246], 180, 360, fill=OUTLINE, width=4)


def draw_avatar(path: str | Path, size: int = SIZE) -> str:
    """Собрать картинку и сохранить её; возвращает путь."""
    img = Image.new("RGB", (size, size), BG)
    d = ImageDraw.Draw(img)

    # фон: тёплые полосы и ореол по центру
    for i in range(0, size, 46):
        d.polygon([(i, 0), (i + 22, 0), (size - (size - i - 22), size), (size - (size - i), size)], fill=BAND)
    d.ellipse([size // 2 - 250, size // 2 - 250, size // 2 + 250, size // 2 + 250], fill=HALO)
    d.ellipse([size // 2 - 216, size // 2 - 216, size // 2 + 216, size // 2 + 216], fill=BG)

    _grinder(d, size // 2, 300)

    left = _chipmunk(1)
    right = _chipmunk(-1)
    img.paste(left, (44, 116), left)
    img.paste(right, (size - 44 - 260, 116), right)

    # скобки движения вокруг воронки
    for x in (150, 470):
        d.arc([x - 26, 250, x + 26, 306], 90, 270, fill=OUTLINE, width=5)
    for x in (250, 390):
        d.line([x, 232, x + 18, 214], fill=OUTLINE, width=4)
        d.line([x + 6, 250, x + 26, 236], fill=OUTLINE, width=4)

    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, "PNG")
    return str(out)


async def apply_avatar(
    bot: Bot,
    path: str | Path,
    donor_chat: int,
    name: str = "Перемалыватель Задач",
) -> dict[str, Any]:
    """Поставить аватар и подпись.

    Telegram даёт file_id только когда фото куда-то отправлено, а самому себе
    бот писать не умеет — поэтому картинка отправляется в donor_chat (чат
    владельца) и сразу удаляется.
    """
    sent = await bot.send_photo(int(donor_chat), photo=FSInputFile(str(path)))
    photo_id = sent.photo[-1].file_id if sent.photo else ""
    await bot(SetMyName(name=name))
    if photo_id:
        await bot(SetMyProfilePhoto(photo=InputProfilePhotoStatic(photo=photo_id)))
    with contextlib.suppress(Exception):  # картинка в чате — расходный материал
        await bot.delete_message(int(donor_chat), int(sent.message_id))
    return {"name": name, "file_id": photo_id, "photo_set": bool(photo_id)}
