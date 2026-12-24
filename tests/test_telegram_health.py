import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramServerError, TelegramUnauthorizedError
from aiogram.methods import GetMe, GetUpdates, SetMyCommands
from fastapi.testclient import TestClient

from app.bot import run_bot
from app.config import settings
from app.db import Store
from app.runtime import Runtime
from app.service import ContentService
from app.telegram_health import TelegramHealth
from app.web import create_app


async def test_polling_health_reports_failure_and_recovery():
    monitor = TelegramHealth()
    assert monitor.snapshot()["status"] == "starting"
    request = AsyncMock(return_value=[])
    await monitor(request, None, GetMe())
    assert monitor.snapshot()["status"] == "starting"
    await monitor(request, None, GetUpdates())
    assert monitor.snapshot()["status"] == "ok"
    request.side_effect = TelegramServerError(method=GetUpdates(), message="secret-token-url")
    with pytest.raises(TelegramServerError):
        await monitor(request, None, GetUpdates())
    assert monitor.snapshot()["status"] == "error"
    assert monitor.snapshot()["last_error"] == "TelegramServerError"
    assert "secret" not in str(monitor.snapshot())
    request.side_effect = None
    await monitor(request, None, GetUpdates())
    assert monitor.snapshot()["status"] == "ok"
    assert monitor.snapshot()["last_error"] is None


async def test_polling_health_detects_stale_polling(monkeypatch):
    monitor = TelegramHealth(stale_after=10)
    monkeypatch.setattr("app.telegram_health.time.monotonic", lambda: 100.0)
    await monitor(AsyncMock(return_value=[]), None, GetUpdates())
    monkeypatch.setattr("app.telegram_health.time.monotonic", lambda: 111.0)
    assert monitor.snapshot()["status"] == "stale"


async def test_menu_requests_do_not_mask_polling_failures():
    monitor = TelegramHealth()
    monitor.last_error = "TelegramServerError"
    await monitor(AsyncMock(return_value=True), None, SetMyCommands(commands=[]))
    assert monitor.snapshot()["status"] == "error"


@pytest.mark.parametrize("error_type", [TelegramNetworkError, TelegramServerError])
async def test_startup_retries_transient_api_errors(monkeypatch, error_type):
    bot = SimpleNamespace(me=AsyncMock(side_effect=[error_type(method=GetMe(), message="outage"), object()]))
    dp = SimpleNamespace(start_polling=AsyncMock(), resolve_used_update_types=lambda: ["message"])
    sleep = AsyncMock()
    monkeypatch.setattr("app.bot.asyncio.sleep", sleep)
    monkeypatch.setattr(settings, "telegram_polling_timeout", 5)
    await run_bot(dp, bot)
    assert bot.me.await_count == 2
    sleep.assert_awaited_once_with(5)
    dp.start_polling.assert_awaited_once_with(
        bot, allowed_updates=["message"], polling_timeout=5, handle_signals=False
    )


async def test_startup_does_not_retry_invalid_token():
    bot = SimpleNamespace(me=AsyncMock(side_effect=TelegramUnauthorizedError(method=GetMe(), message="invalid")))
    dp = SimpleNamespace(start_polling=AsyncMock())
    with pytest.raises(TelegramUnauthorizedError):
        await run_bot(dp, bot)
    dp.start_polling.assert_not_awaited()


async def test_startup_cancellation_propagates():
    bot = SimpleNamespace(me=AsyncMock(side_effect=asyncio.CancelledError()))
    dp = SimpleNamespace(start_polling=AsyncMock())
    with pytest.raises(asyncio.CancelledError):
        await run_bot(dp, bot)
    dp.start_polling.assert_not_awaited()


async def test_http_health_reflects_actual_telegram_polling(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_token", "configured")
    store = Store(tmp_path / "health.db")
    store.init()
    rt = Runtime(store)
    app = create_app(ContentService(store, rt), rt)
    client = TestClient(app)
    assert client.get("/health").status_code == 503
    monitor = TelegramHealth()
    app.state.telegram_health = monitor
    monitor.last_error = "TelegramNetworkError"
    response = client.get("/health")
    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert response.json()["telegram"]["status"] == "error"
    await monitor(AsyncMock(return_value=[]), None, GetUpdates())
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["telegram"]["status"] == "ok"


async def test_monitor_integrates_with_aiogram_session(monkeypatch):
    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession

    session = AiohttpSession()
    monitor = TelegramHealth()
    session.middleware(monitor)
    request = AsyncMock(return_value=[])
    monkeypatch.setattr(session, "make_request", request)
    bot = Bot(token="123456:TEST", session=session)
    assert await bot(GetUpdates()) == []
    assert monitor.snapshot()["status"] == "ok"
    request.side_effect = TelegramNetworkError(method=GetUpdates(), message="offline")
    with pytest.raises(TelegramNetworkError):
        await bot(GetUpdates())
    assert monitor.snapshot()["status"] == "error"
    await session.close()
