"""setup-parcel registers a tenant-wide DeviceMeasurement subscription (idempotent)."""

from unittest.mock import AsyncMock, patch

import pytest

from app.config import get_settings
from app.services import subscriptions


@pytest.fixture(autouse=True)
def fresh_registrar(monkeypatch):
    monkeypatch.setattr(subscriptions, "_registrar", None)
    monkeypatch.setattr(get_settings(), "internal_service_secret", "s3cr3t")


@pytest.mark.asyncio
async def test_activate_ensures_subscription_for_tenant():
    from app.api import setup

    ensure_all = AsyncMock(return_value={"created": 1, "skipped": 0, "errors": []})

    with patch.object(setup, "INTERNAL_SECRET", "s3cr3t"), \
         patch("app.api.setup.ModuleActivation") as MA, \
         patch("app.services.subscriptions.SubscriptionRegistrar") as SR:
        MA.return_value.ensure_entities = AsyncMock(
            return_value={"created": 0, "skipped": 2, "errors": [], "entity_ids": []})
        MA.return_value.close = AsyncMock()
        SR.return_value.ensure_all = ensure_all

        body = setup.SetupParcelRequest(parcel_id="Parcela-4", tenant_id="t-1", action="activate")
        req = type("R", (), {"headers": {"X-Internal-Service-Secret": "s3cr3t"}, "client": None})()
        await setup.setup_parcel(req, body)  # type: ignore[arg-type]

    ensure_all.assert_awaited_once()
    assert ensure_all.await_args.args[0] == ["t-1"]
    sub_defs = SR.call_args.kwargs["subscriptions"]
    assert any(s["type"] == "DeviceMeasurement" for s in sub_defs)
    assert "/webhooks/fiware-sensors" in SR.call_args.kwargs["notification_url"]
    # The registrar owns the receiver auth header: master secret by default …
    assert SR.call_args.kwargs["internal_secret"] == "s3cr3t"
    assert SR.call_args.kwargs["derived_tokens"] is False
    assert "notification_headers" not in SR.call_args.kwargs


@pytest.mark.asyncio
async def test_activate_emits_derived_tokens_when_flag_on(monkeypatch):
    """… and a per-tenant, per-receiver token once NKZ_NOTIFY_DERIVED_TOKENS is on."""
    from app.api import setup

    monkeypatch.setenv("NKZ_NOTIFY_DERIVED_TOKENS", "true")
    with patch.object(setup, "INTERNAL_SECRET", "s3cr3t"), \
         patch("app.api.setup.ModuleActivation") as MA, \
         patch("app.services.subscriptions.SubscriptionRegistrar") as SR:
        MA.return_value.ensure_entities = AsyncMock(
            return_value={"created": 0, "skipped": 2, "errors": [], "entity_ids": []})
        MA.return_value.close = AsyncMock()
        SR.return_value.ensure_all = AsyncMock(return_value={"created": 0, "skipped": 1, "errors": []})

        body = setup.SetupParcelRequest(parcel_id="Parcela-4", tenant_id="t-1", action="activate")
        req = type("R", (), {"headers": {"X-Internal-Service-Secret": "s3cr3t"}, "client": None})()
        await setup.setup_parcel(req, body)  # type: ignore[arg-type]

    assert SR.call_args.kwargs["internal_secret"] == "s3cr3t"
    assert SR.call_args.kwargs["derived_tokens"] is True


@pytest.mark.asyncio
async def test_teardown_is_accepted_and_sets_nothing_up():
    """entity-manager sends `teardown` when a parcel is deleted: acknowledge it, create nothing."""
    from app.api import setup

    with patch.object(setup, "INTERNAL_SECRET", "s3cr3t"), \
         patch("app.api.setup.ModuleActivation") as MA, \
         patch("app.services.subscriptions.SubscriptionRegistrar") as SR:
        body = setup.SetupParcelRequest(parcel_id="Parcela-4", tenant_id="t-1", action="teardown")
        req = type("R", (), {"headers": {"X-Internal-Service-Secret": "s3cr3t"}, "client": None})()
        result = await setup.setup_parcel(req, body)  # type: ignore[arg-type]

    assert result["message"] == "torn_down"
    MA.assert_not_called()
    SR.assert_not_called()
