"""The balance is stepped under a lock: its inputs must arrive, or be given up, before the lock expires."""
import asyncio
from datetime import date

import pytest

from app.services import pipeline
from app.services.daily_balance import BALANCE_LOCK_TTL_S

DAYS = (date(2026, 12, 1), date(2026, 12, 15))


async def _never(*a, **k):
    await asyncio.sleep(30)


def test_both_inputs_fit_inside_the_lock():
    assert pipeline._DAILY_DEADLINE_S + pipeline._IRRIGATION_DEADLINE_S <= BALANCE_LOCK_TTL_S - 30


@pytest.mark.asyncio
async def test_slow_weather_is_given_up(monkeypatch):
    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        get = _never

    monkeypatch.setattr(pipeline, "_hmac_secret", lambda: "s")
    monkeypatch.setattr(pipeline.get_settings(), "weather_daily_url", "http://weather", raising=False)
    monkeypatch.setattr(pipeline.httpx, "AsyncClient", Client)
    monkeypatch.setattr(pipeline, "_DAILY_DEADLINE_S", 0.01)
    assert await asyncio.wait_for(pipeline._fetch_daily_water("t", "p", *DAYS), 2) is None


@pytest.mark.asyncio
async def test_slow_irrigation_is_given_up_and_the_client_closed(monkeypatch):
    closed = []

    class Orion:
        def __init__(self, *a, **k):
            pass

        query_entities = _never

        async def close(self):
            closed.append(True)

    monkeypatch.setattr("nkz_platform_sdk.orion.OrionClient", Orion)
    monkeypatch.setattr(pipeline, "_IRRIGATION_DEADLINE_S", 0.01)
    assert await asyncio.wait_for(pipeline._fetch_irrigation("t", "p", *DAYS), 2) is None
    assert closed
