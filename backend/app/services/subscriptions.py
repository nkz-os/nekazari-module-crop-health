"""The sensor subscription of this module, declared once.

Created where the module is enabled, removed where it is not, and repaired when Orion pauses it
(after three failed deliveries it never resumes one by itself). Runs at startup and periodically;
activating a parcel ensures the same subscription at once.
"""

import logging

from nkz_platform_sdk.notify_auth import derived_tokens_from_env
from nkz_platform_sdk.subscriptions import SubscriptionRegistrar

from app.config import get_settings

logger = logging.getLogger(__name__)

# The id in marketplace_modules, and part of the subscription id: changing it orphans the
# existing subscriptions.
MODULE_ID = "crop-health"


def build_registrar() -> SubscriptionRegistrar | None:
    """None without the secret: our webhook would reject every delivery and Orion would pause them."""
    settings = get_settings()
    secret = settings.internal_service_secret
    if not secret:
        logger.error("INTERNAL_SERVICE_SECRET not set: sensor subscriptions NOT registered")
        return None
    return SubscriptionRegistrar(
        orion_url=settings.orion_ld_url,
        notification_url=f"{settings.self_url}{settings.api_prefix}/webhooks/fiware-sensors",
        subscriptions=[{"type": "DeviceMeasurement", "throttling": None}],
        module_name=MODULE_ID,
        context_url=settings.orion_ld_context,
        # The registrar owns the receiver auth header: the master secret (legacy) or,
        # with NKZ_NOTIFY_DERIVED_TOKENS on, a token bound to the tenant and this
        # receiver so the broker never stores the master.
        internal_secret=secret,
        derived_tokens=derived_tokens_from_env(),
    )


_registrar: SubscriptionRegistrar | None = None


def get_registrar() -> SubscriptionRegistrar | None:
    """One per process: its lock keeps two passes from overlapping."""
    global _registrar
    if _registrar is None:
        _registrar = build_registrar()
    return _registrar


async def run_subscription_reconciler() -> None:
    """Reconcile now, then periodically. Only cancellation ends it."""
    registrar = get_registrar()
    if registrar is None:
        return
    try:
        logger.info("Subscriptions at startup: %s", await registrar.reconcile_installations(MODULE_ID))
    except Exception as exc:  # noqa: BLE001 — the periodic pass tries again
        logger.warning("Subscriptions at startup failed: %s", exc)
    await registrar.periodic_reconcile(MODULE_ID)
