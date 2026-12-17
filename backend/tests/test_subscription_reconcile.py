"""The sensor subscription is looked after by the service itself, not only when a parcel is activated."""
import asyncio
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport
from nkz_platform_sdk import TenantInstallations
from nkz_platform_sdk import subscriptions as sdk
from nkz_platform_sdk.installations import InstalledTenantsUnavailable

from app import main
from app.config import get_settings
from app.services import subscriptions as mod


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def service(monkeypatch):
    monkeypatch.setattr(mod, "_registrar", None)
    monkeypatch.setattr(get_settings(), "internal_service_secret", "s3cr3t")
    monkeypatch.setattr(get_settings(), "redis_url", "redis://127.0.0.1:1/0")
    monkeypatch.setattr(main, "ensure_signature_enforced", lambda: None)
    monkeypatch.setattr(main, "_redis_state", None)


class Broker:
    """Subscriptions per tenant, as the registrar's client sees them."""

    def __init__(self, monkeypatch, down=False):
        self.store, self.down = {}, down
        broker = self

        class Client:
            def __init__(self, tenant, **kw):
                self.subs = broker.store.setdefault(tenant, {})

            async def create_subscription(self, body):
                if broker.down:
                    raise httpx.ConnectError("down")
                if body["id"] in self.subs:
                    raise _status(409)
                self.subs[body["id"]] = dict(body, status="active")

            async def update_subscription(self, sub_id, fragment):
                self.subs[sub_id].update(fragment, status="active")

            async def delete_subscription(self, sub_id):
                if sub_id not in self.subs:
                    raise _status(404)
                del self.subs[sub_id]

            async def query_all_subscriptions(self):
                return list(self.subs.values())

            async def close(self):
                pass

        monkeypatch.setattr(sdk, "OrionClient", Client)


def _status(code):
    request = httpx.Request("POST", "http://orion")
    return httpx.HTTPStatusError(str(code), request=request, response=httpx.Response(code, request=request))


def _platform(monkeypatch, answer):
    asked = []

    async def installed(module_id, **kw):
        asked.append(module_id)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(sdk, "installed_tenants", installed)
    return asked


ID = "urn:ngsi-ld:Subscription:crop-health:DeviceMeasurement"


async def _until(condition):
    for _ in range(100):
        if condition():
            return True
        await asyncio.sleep(0.01)
    return False


@pytest.mark.anyio
async def test_the_start_creates_resumes_and_removes_by_installation(monkeypatch):
    broker = Broker(monkeypatch)
    broker.store = {"paused": {ID: {"id": ID, "status": "paused", "isActive": False}},
                    "off": {ID: {"id": ID, "status": "active"}, "other": {"id": "other"}}}
    asked = _platform(monkeypatch, TenantInstallations("crop-health", ("new", "paused"), ("off",), ()))
    async with main.lifespan(main.app):
        assert await _until(lambda: ID not in broker.store["off"])
    assert broker.store["new"][ID]["status"] == broker.store["paused"][ID]["status"] == "active"
    assert list(broker.store["off"]) == ["other"]
    assert set(asked) == {"crop-health"}


@pytest.mark.anyio
async def test_it_goes_on_after_the_start_and_stops_with_the_service(monkeypatch):
    broker = Broker(monkeypatch)
    _platform(monkeypatch, TenantInstallations("crop-health", ("a",), (), ()))
    for name in ("FIRST_CYCLE_SECONDS", "CHECK_SECONDS", "CONFIRM_SECONDS"):
        monkeypatch.setattr(sdk, name, 0.02)
    before = asyncio.all_tasks()
    async with main.lifespan(main.app):
        assert await _until(lambda: ID in broker.store.get("a", {}))
        broker.store["a"][ID]["status"] = "paused"
        assert await _until(lambda: broker.store["a"][ID]["status"] == "active")
        broker.store["a"].clear()
        assert await _until(lambda: ID in broker.store["a"])
    assert asyncio.all_tasks() == before


@pytest.mark.anyio
async def test_an_unreachable_platform_deletes_nothing(monkeypatch):
    broker = Broker(monkeypatch)
    broker.store = {"a": {ID: {"id": ID, "status": "active"}}}
    asked = _platform(monkeypatch, InstalledTenantsUnavailable("down"))
    async with main.lifespan(main.app):
        assert await _until(lambda: asked)
    assert ID in broker.store["a"]


@pytest.mark.anyio
@pytest.mark.parametrize("slow", ["platform", "broker"])
async def test_neither_the_start_nor_health_waits_for_the_others(monkeypatch, slow):
    async def never(*a, **kw):
        await asyncio.sleep(3600)

    Broker(monkeypatch)
    _platform(monkeypatch, TenantInstallations("crop-health", ("a",), (), ()))
    if slow == "platform":
        monkeypatch.setattr(sdk, "installed_tenants", never)
    else:
        monkeypatch.setattr(sdk.OrionClient, "create_subscription", never)
    started = time.monotonic()
    async with main.lifespan(main.app):
        await asyncio.sleep(0.05)
        async with httpx.AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t") as c:
            assert (await c.get("/health")).status_code == 200
        assert time.monotonic() - started < 1.0


@pytest.mark.anyio
async def test_a_failure_of_the_first_pass_does_not_end_the_task(monkeypatch):
    registrar = mod.get_registrar()
    monkeypatch.setattr(registrar, "reconcile_installations", AsyncMock(side_effect=RuntimeError("boom")))
    periodic = AsyncMock()
    monkeypatch.setattr(registrar, "periodic_reconcile", periodic)
    await mod.run_subscription_reconciler()
    periodic.assert_awaited_once_with("crop-health")


def test_without_the_secret_nothing_is_registered(monkeypatch):
    monkeypatch.setattr(get_settings(), "internal_service_secret", "")
    assert mod.get_registrar() is None
