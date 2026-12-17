"""Driver: one POST per installed tenant; a failing tenant never stops the rest."""
import asyncio

import httpx
import pytest
from nkz_platform_sdk import TenantInstallations
from nkz_platform_sdk.installations import InstalledTenantsUnavailable

from scripts import cron_work_alerts as cron
from scripts import scheduled_tenants


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_failing_tenant_does_not_stop_the_others(monkeypatch):
    seen = []

    async def fake(tenant, base_url, secret):
        seen.append(tenant)
        if tenant == "t1":
            raise ConnectionError("down")
        return {"emitted": 1, "resolved": 0, "unchanged": 0}

    monkeypatch.setattr(cron, "_post_tenant", fake)
    failed = await cron.run_tenants(["t1", "t2"], "http://self", "s")
    assert seen == ["t1", "t2"] and failed == 1


def _waits(monkeypatch):
    waits = []

    async def no_wait(seconds):
        waits.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    return waits


@pytest.mark.anyio
async def test_a_fresh_pod_asks_for_the_tenants_again(monkeypatch):
    monkeypatch.delenv("SCHEDULED_TENANTS", raising=False)
    waits = _waits(monkeypatch)

    async def platform(module_id):
        if len(waits) < 2:
            raise InstalledTenantsUnavailable("no network yet")
        return TenantInstallations(module_id, ("a",), ("b",), ())

    monkeypatch.setattr(scheduled_tenants, "installed_tenants", platform)
    assert await cron._tenants() == ["a"] and waits == [2, 5]


@pytest.mark.anyio
async def test_a_platform_that_stays_down_fails_the_job(monkeypatch):
    monkeypatch.delenv("SCHEDULED_TENANTS", raising=False)
    waits = _waits(monkeypatch)

    async def platform(module_id):
        raise InstalledTenantsUnavailable("down")

    monkeypatch.setattr(scheduled_tenants, "installed_tenants", platform)
    with pytest.raises(InstalledTenantsUnavailable):
        await cron._tenants()
    assert waits == [2, 5, 10, 20]


@pytest.mark.anyio
@pytest.mark.parametrize("error,posts", [
    (httpx.ConnectError("x"), 3), (httpx.ConnectTimeout("x"), 3),
    (httpx.ReadTimeout("x"), 1), (httpx.ReadError("x"), 1), (httpx.RemoteProtocolError("x"), 1)])
async def test_only_a_request_that_was_never_sent_is_repeated(monkeypatch, error, posts):
    waits, sent = _waits(monkeypatch), []

    async def once(tenant, base_url, secret):
        sent.append(tenant)
        if len(sent) < 3:
            raise error
        return {"emitted": 1}

    monkeypatch.setattr(cron, "_post_once", once)
    failed = await cron.run_tenants(["a"], "http://self", "s")
    assert (len(sent), failed, waits) == (posts, 0 if posts == 3 else 1, [2, 5] if posts == 3 else [])


@pytest.mark.anyio
async def test_a_backend_that_stays_down_counts_the_tenant_as_failed(monkeypatch):
    waits = _waits(monkeypatch)

    async def once(tenant, base_url, secret):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(cron, "_post_once", once)
    assert await cron.run_tenants(["a"], "http://self", "s") == 1 and waits == [2, 5, 10, 20]
