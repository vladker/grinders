"""Чтение текста со скриншотов.

Движок подбирается из окружения: по умолчанию — модель, которая видит картинку;
альтернатива — локальный тессеракт. Тесты и вызывающий код могут передать
свой движок, тогда окружение не читается и сеть не трогается.
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path

import aiohttp

PROMPT = "Перечисли весь текст на изображении точно как он выглядит. Только текст, без комментариев."

Engine = Callable[[Path], str | Awaitable[str]]

_OVERRIDE: Engine | None = None


def use_engine(engine: Engine | None) -> None:
    """Задаёт движок для всего процесса — этим пользуются тесты."""
    global _OVERRIDE
    _OVERRIDE = engine


def engine() -> Engine | None:
    return _OVERRIDE


async def recognize_image(path: Path, engine_name: str | None = None) -> str:
    """Текст с картинки. Движок: заданный через use_engine, иначе из окружения."""
    if _OVERRIDE is not None:
        result = _OVERRIDE(Path(path))
        return str(await result) if isinstance(result, Awaitable) else str(result)
    name = engine_name or os.environ.get("TGKANBAN_OCR_ENGINE", "llm")
    if name == "tesseract":
        return recognize_tesseract(Path(path))
    return await recognize_llm(Path(path))


def config() -> tuple[str, str, str]:
    return (
        os.environ.get("TGKANBAN_OCR_URL", "http://100.106.109.120:8080/v1/chat/completions"),
        os.environ.get("TGKANBAN_OCR_MODEL", "qwen3.8-flash-next-iq3_s-uncensored"),
        os.environ.get("TGKANBAN_OCR_KEY", ""),
    )


async def recognize_llm(path: Path) -> str:
    url, model, key = config()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    image = base64.b64encode(path.read_bytes()).decode()
    body = {
        "model": model,
        "max_tokens": 1500,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": PROMPT},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image}"}},
                ],
            }
        ],
    }
    timeout = aiohttp.ClientTimeout(total=120)
    async with (
        aiohttp.ClientSession(timeout=timeout) as session,
        session.post(url, json=body, headers=headers) as resp,
    ):
        resp.raise_for_status()
        data = await resp.json()
    content = str(data["choices"][0]["message"]["content"]).strip()
    if not content:
        raise RuntimeError("модель вернула пустой текст")
    return content


def recognize_tesseract(path: Path) -> str:
    binary = shutil.which("tesseract")
    if binary is None:
        raise RuntimeError("tesseract не установлен")
    argv = [binary, str(path), "stdout"]
    out = subprocess.run(argv, capture_output=True, check=True, timeout=60)  # noqa: S603
    return out.stdout.decode("utf-8", errors="replace").strip()
