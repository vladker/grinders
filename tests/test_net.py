# Транспорт до Telegram: как выбираются адреса при VPN и прокси.
from __future__ import annotations

from aiogram.client.session.aiohttp import AiohttpSession

from tgkanban import tgnet


def test_pinned_ips_by_default(monkeypatch):
    monkeypatch.delenv("TGKANBAN_NO_PIN", raising=False)
    monkeypatch.delenv("TG_PIN_IPS", raising=False)
    assert tgnet.pinned_ips() == tgnet.FALLBACK_IPS


def test_no_pin_leaves_only_dns(monkeypatch):
    monkeypatch.setenv("TGKANBAN_NO_PIN", "1")
    assert tgnet.pinned_ips() == ()
    session = tgnet.session()
    assert isinstance(session, AiohttpSession)
    assert "resolver" not in session._connector_init


def test_proxy_takes_precedence_over_pins(monkeypatch):
    monkeypatch.delenv("TGKANBAN_NO_PIN", raising=False)
    monkeypatch.setenv("TGKANBAN_PROXY", "http://127.0.0.1:3128")
    session = tgnet.session()
    assert isinstance(session, AiohttpSession)
    assert "resolver" not in session._connector_init
    assert str(session._proxy).startswith("http://127.0.0.1")
