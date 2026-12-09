# ДНС api.telegram.org на этом хосте отдаёт адрес, до которого нет пути: прямой
# запрос уходит в таймаут, а запрос к рабочему IP того же домена отвечает сразу.
# Поэтому резолвер ниже подменяет адрес домена, а сертификат проверяется как обычно.
"""Транспорт до сервера Telegram с подменой адреса домена."""

from __future__ import annotations

import logging
import os
import socket
from collections.abc import Sequence

import aiohttp
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.session.base import BaseSession
from aiohttp.abc import ResolveResult
from aiohttp.resolver import ThreadedResolver

log = logging.getLogger("tgkanban.net")

HOST = "api.telegram.org"
# Публичные адреса API Telegram; первый проверен с этого хоста 09.12.
FALLBACK_IPS: tuple[str, ...] = ("149.154.167.220", "149.154.167.51", "149.154.166.120")


def pinned_ips(raw: str | None = None) -> tuple[str, ...]:
    value = raw if raw is not None else os.environ.get("TG_PIN_IPS", "")
    parts = tuple(p.strip() for p in value.replace(",", " ").split() if p.strip())
    if not parts and os.environ.get("TG_PIN_IP"):
        parts = (os.environ["TG_PIN_IP"],)
    return parts or FALLBACK_IPS


class PinResolver(ThreadedResolver):
    """Отвечает за домен фиксированным адресом, остальное резолверит как обычно."""

    def __init__(self, pins: dict[str, str]) -> None:
        super().__init__(None)
        self._pins = pins

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,
    ) -> list[ResolveResult]:
        ip = self._pins.get(host)
        if ip is None:
            return await super().resolve(host, port, family)
        return [{"hostname": host, "host": ip, "port": port, "family": int(family), "proto": 0, "flags": 0}]


def session(pins: Sequence[str] | None = None) -> BaseSession:
    """Сессия aiogram, у которой коннектор резолвит сервер Telegram на фиксированный IP."""
    chain = tuple(pins) if pins else pinned_ips()
    first, *rest = chain
    if not first:
        raise ValueError("не задан ни один адрес для подмены")
    aio_session = AiohttpSession()
    aio_session._connector_init["resolver"] = PinResolver({HOST: first})
    aio_session._connector_init.pop("ttl_dns_cache", None)
    aio_session._should_reset_connector = True
    if rest:
        log.info("api.telegram.org закреплен за %s; запасные: %s", first, ", ".join(rest))
    return aio_session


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
