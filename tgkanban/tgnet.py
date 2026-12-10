# ДНС api.telegram.org то отдаёт адрес, до которого нет пути (127.0.0.53), то живые
# адреса, до которых пути нет из-за провайдера. Резолвер ниже ставит в очередь всё:
# сначала то, что отдал ДНС (если это не 127.x), потом публичные IP Telegram.
# Если трафик до Telegram ведёт VPN, подмену адресов выключают: TGKANBAN_NO_PIN=1.
"""Транспорт до сервера Telegram с запасными адресами домена."""

from __future__ import annotations

import logging
import os
import socket
from collections.abc import Sequence

import aiohttp
from aiogram.client.session.aiohttp import AiohttpSession
from aiohttp.abc import ResolveResult
from aiohttp.resolver import ThreadedResolver

log = logging.getLogger("tgkanban.net")

HOST = "api.telegram.org"
# Публичные адреса API Telegram; проверяются все по очереди, порядок не важен.
FALLBACK_IPS: tuple[str, ...] = (
    "149.154.166.110",
    "149.154.167.220",
    "149.154.167.51",
    "149.154.166.120",
    "91.108.56.130",
    "91.108.56.192",
)


def no_pin() -> bool:
    """True, когда до Telegram должен доезжать обычный ДНС (VPN-интерфейс, прокси)."""
    return os.environ.get("TGKANBAN_NO_PIN", "").strip().lower() in ("1", "true", "yes", "on", "да")


def pinned_ips(raw: str | None = None) -> tuple[str, ...]:
    """Адреса-подмены; пусто, если подмену выключили (TGKANBAN_NO_PIN=1)."""
    if no_pin():
        return ()
    value = raw if raw is not None else os.environ.get("TG_PIN_IPS", "")
    parts = tuple(p.strip() for p in value.replace(",", " ").split() if p.strip())
    if not parts and os.environ.get("TG_PIN_IP"):
        parts = (os.environ["TG_PIN_IP"],)
    return parts or FALLBACK_IPS


class PinResolver(ThreadedResolver):
    """Очередь адресов Telegram: ответ ДНС первым, публичные IP запасными."""

    def __init__(self, pins: Sequence[str]) -> None:
        super().__init__(None)
        self._pins = tuple(pins)

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,
    ) -> list[ResolveResult]:
        if host != HOST or not self._pins:
            return await super().resolve(host, port, family)
        try:
            real = await super().resolve(host, port, family)
        except Exception:  # ДНС может лежать - тогда только публичные адреса
            real = []
        # Отравленный ДНС отдаёт 127.0.0.53: с ним говорить бессмысленно.
        good = [r for r in real if not str(r["host"]).startswith("127.")]
        pinned: list[ResolveResult] = [
            {"hostname": host, "host": ip, "port": port, "family": int(family), "proto": 0, "flags": 0}
            for ip in self._pins
        ]
        return [*good, *pinned]


def session(pins: Sequence[str] | None = None) -> AiohttpSession:
    """Сессия aiogram: прокси, очередь адресов Telegram или обычный ДНС."""
    chain = tuple(pins) if pins is not None else pinned_ips()
    proxy = os.environ.get("TGKANBAN_PROXY", "").strip()
    aio_session = AiohttpSession(proxy=proxy or None)
    if not proxy and chain:
        aio_session._connector_init["resolver"] = PinResolver(chain)
    aio_session._connector_init.pop("ttl_dns_cache", None)
    aio_session._should_reset_connector = True
    if proxy:
        log.info("telegram через прокси %s", proxy)
    elif chain:
        log.info("api.telegram.org: кроме ДНС пробуем %s", ", ".join(chain))
    else:
        log.info("telegram по обычному ДНС: подмена адресов выключена (TGKANBAN_NO_PIN)")
    return aio_session


async def api_check(token: str) -> tuple[bool, str]:
    """Вопрос к API через ту же сессию, что у бота: есть ли путь (с прокси или без)."""
    from aiogram import Bot

    client = session()
    bot = Bot(token, session=client)
    try:
        me = await bot.get_me()
        return True, f"@{me.username} (id {me.id})"
    except Exception as exc:  # сеть бывает разная, важен вывод в check
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        await client.close()


async def probe(pins: Sequence[str] | None = None) -> list[tuple[str, str]]:
    """Проверяет цепочку адресов руками: для диагностики в --check."""
    out: list[tuple[str, str]] = []
    for ip in tuple(pins) if pins else pinned_ips():
        url = f"https://{ip}/"
        headers = {"Host": HOST}
        try:
            connector = aiohttp.TCPConnector(ssl=False)
            client = aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=6))
            async with client, client.get(url, headers=headers) as resp:
                out.append((ip, f"HTTP {resp.status}"))
        except Exception as exc:  # сеть есть разная, диагностика важнее точности
            out.append((ip, f"{type(exc).__name__}: {exc}"))
    return out
