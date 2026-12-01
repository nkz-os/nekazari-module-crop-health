"""Read-only phenology-status endpoint (keel contract) + explicit sync.

STRICT CQRS split:
- GET  /parcels/{parcel_id}/phenology-status        — READ-ONLY. Reads the
  latest stored CropHealthAssessment from Orion and projects the stage
  timeline on the fly. MUST NOT write to Orion — polling/page-reloads must
  never amplify writes.
- POST /parcels/{parcel_id}/phenology-status/sync   — explicit recompute.
  Calls ``compute_assessment`` (which performs the Orion write) and returns
  the freshly computed status.
"""
from __future__ import annotations

import logging
from datetime import date

from fastapi import APIRouter, Request

from nkz_platform_sdk.agronomy import (
    AgronomicValue, Source, confidence_from_fidelity,
)

from app.engines.phenology_milestones import extend_status
from app.schemas import StageTable
from app.services import context_client, observed_stage, parcel_site
from app.services.phenology_dates import record_key
from app.services.yield_forecast import parcel_urn
from app.services.pipeline import compute_assessment

logger = logging.getLogger(__name__)
router = APIRouter(tags=["phenology"])

_MEAN_DAILY_GDD_DEFAULT = 8.0  # Mediterranean default mean daily GDD
_METEO_VOCAB = {"iot_sensor", "zone_weather", "parcel_weather", "regional_proxy", "unavailable"}
# The SDK envelope's `fidelity` Literal has no zone_weather: label it with the
# nearest SDK value (same confidence tier as parcel_weather).
_ENVELOPE_FIDELITY = {"zone_weather": "parcel_weather"}


def _status_agronomic(status: dict) -> dict:
    """Build the additive `agronomic` map for phenology-status (P1 contract)."""
    fidelity = status.get("dataFidelity") or "regional_proxy"
    fidelity = _ENVELOPE_FIDELITY.get(fidelity, fidelity)
    conf = confidence_from_fidelity(fidelity)
    src = Source(short=status.get("phenologySource") or "default")
    # meteo-vocab fidelity values are the only ones valid on the envelope's
    # `fidelity` field; engine-vocab values are carried as confidence only.
    env_fidelity = fidelity if fidelity in _METEO_VOCAB else None
    stage_notes = ["Estadio asumido, sin dato meteo"] if fidelity == "unavailable" else []
    return {
        "currentStage": AgronomicValue(
            value=status.get("currentStage"), source=src,
            confidence=conf, fidelity=env_fidelity, notes=stage_notes,
        ).model_dump(),
        "deviation": AgronomicValue(
            value=status.get("deviation"), source=src,
            confidence=conf, fidelity=env_fidelity,
        ).model_dump(),
    }


async def _read_latest_assessment(parcel_id: str, tenant_id: str) -> dict | None:
    """Latest CropHealthAssessment for the parcel from Orion (read-only).

    Pure query — never upserts/patches/deletes. Fail-safe: returns ``None``
    on any error so the GET handler degrades to ``{"status": "pending"}``
    instead of 500ing.
    """
    from app.config import get_settings
    from nkz_platform_sdk.orion import OrionClient

    settings = get_settings()
    client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
    try:
        parcel_short = parcel_id.split(":")[-1] if parcel_id.startswith("urn:") else parcel_id
        rows = await client.query_entities(
            type="CropHealthAssessment",
            q=f'(hasAgriParcel=="urn:ngsi-ld:AgriParcel:{parcel_short}"|refAgriParcel=="urn:ngsi-ld:AgriParcel:{parcel_short}")',
            limit=1,
            options="keyValues",
        )
        return rows[0] if rows else None
    except Exception as exc:  # noqa: BLE001 — fail-safe, read-only path must never 500
        logger.warning("_read_latest_assessment failed for %s: %s", parcel_id, exc)
        return None
    finally:
        await client.close()


def _unwrap(value):
    """NGSI-LD keyValues already unwraps Property values, but guard for the
    occasional full-format leftover (``{"type": "Property", "value": ...}``)."""
    if isinstance(value, dict) and "value" in value:
        return value["value"]
    return value


def _build_status_from_dict(latest: dict, thresholds: dict[str, tuple[float, float]] | StageTable) -> dict:
    """Project the phenology status from a serialised assessment (dict)."""
    from app.engines.phenology_progress import project_stage_timeline

    if isinstance(thresholds, StageTable):
        thresholds = thresholds.stages
    gdd = _unwrap(latest.get("gddAccumulated"))
    today = date.today()
    stages = (
        project_stage_timeline(float(gdd), thresholds, _MEAN_DAILY_GDD_DEFAULT, today)
        if gdd is not None and thresholds
        else []
    )
    parcel_ref = latest.get("hasAgriParcel") or latest.get("refAgriParcel")
    if isinstance(parcel_ref, dict):
        parcel_ref = parcel_ref.get("object")

    status = {
        "parcelId": parcel_ref,
        "asOf": today.isoformat(),
        "seasonStart": _unwrap(latest.get("seasonStart")),
        "currentStage": _unwrap(latest.get("phenologyStage")) or "unknown",
        "gdd": {"accumulated": float(gdd)} if gdd is not None else None,
        # Keel-contract fidelity comes from the persisted meteoFidelity; fall
        # back to the engine-vocab dataFidelity (sensor-only path didn't set it).
        "dataFidelity": _unwrap(latest.get("meteoFidelity"))
        or _unwrap(latest.get("dataFidelity"))
        or "regional_proxy",
        "deviation": _unwrap(latest.get("phenologyDeviation")) or "on_track",
        "phenologySource": _unwrap(latest.get("phenologySource")) or "default",
        "stages": stages,
    }
    status["agronomic"] = _status_agronomic(status)
    return status


def _build_status_from_assessment(assessment, thresholds: dict[str, tuple[float, float]] | StageTable) -> dict:
    """Project the phenology status from a live ``CropHealthAssessment`` model."""
    from app.engines.phenology_progress import project_stage_timeline

    if isinstance(thresholds, StageTable):
        thresholds = thresholds.stages
    gdd = assessment.gdd_accumulated
    today = date.today()
    stages = (
        project_stage_timeline(gdd, thresholds, _MEAN_DAILY_GDD_DEFAULT, today)
        if gdd is not None and thresholds
        else []
    )
    deviation = (
        assessment.phenology_progress.deviation
        if assessment.phenology_progress else "on_track"
    )
    status = {
        "parcelId": assessment.parcel_id,
        "asOf": today.isoformat(),
        "seasonStart": assessment.season_start,
        "currentStage": assessment.phenology_stage or "unknown",
        "gdd": {"accumulated": gdd} if gdd is not None else None,
        "dataFidelity": assessment.meteo_fidelity
        if assessment.meteo_fidelity and assessment.meteo_fidelity != "unavailable"
        else assessment.data_fidelity,
        "deviation": deviation,
        "phenologySource": assessment.phenology_source or "default",
        "stages": stages,
    }
    status["agronomic"] = _status_agronomic(status)
    return status


async def _load_dates_record(tenant_id: str, parcel_id: str) -> dict | None:
    """Latest stored milestone-dates answer for the parcel, or None. Read-only; never raises."""
    try:
        from app.main import get_redis_state

        state = get_redis_state()
        if not state.available:
            return None
        return await state.get_json(record_key(tenant_id, parcel_urn(parcel_id)))
    except Exception as exc:  # noqa: BLE001 — the status is served without milestones
        logger.warning("phenology-status: milestone dates unreadable tenant=%s parcel=%s: %s",
                       tenant_id, parcel_id, exc)
        return None


async def _with_calendar(status: dict, table: StageTable, tenant_id: str, parcel_id: str) -> dict:
    """Additive cereal-calendar fields. Other crops (no model on the table) are returned untouched."""
    if table.model is None:
        return status
    try:
        record = await _load_dates_record(tenant_id, parcel_id)
        sowing = ((record or {}).get("season") or {}).get("sowing") or {}
        season_start = str(status.get("seasonStart") or "")[:10]
        if record and season_start and sowing.get("date") and str(sowing["date"])[:10] != season_start:
            record = None  # the answer belongs to another cycle
        since = season_start or (str(sowing.get("date"))[:10] if record and sowing.get("date") else "")
        observed = []
        if since:
            observed = await observed_stage.fetch_observed_stages(tenant_id, parcel_id, date.fromisoformat(since))
        return extend_status(status, table, record, observed)
    except Exception:  # noqa: BLE001 — the base status is still served
        logger.exception("phenology-status: calendar fields failed tenant=%s parcel=%s", tenant_id, parcel_id)
        return status


@router.get("/parcels/{parcel_id}/phenology-status")
async def phenology_status(parcel_id: str, request: Request):
    """Read-only phenology status. Never writes to Orion.

    Reads the latest stored CropHealthAssessment (a query) and projects the
    stage timeline on the fly using the cached/fallback phenology thresholds.
    Fail-safe: returns ``{"status": "pending"}`` when there is no assessment
    yet (never 500s).
    """
    tenant_id = request.state.tenant_id
    latest = await _read_latest_assessment(parcel_id, tenant_id)
    if latest is None:
        return {"status": "pending", "parcelId": parcel_id}

    species = _unwrap(latest.get("species")) or _unwrap(latest.get("cropSpecies")) or "generic"
    thresholds = await parcel_site.get_parcel_stage_table(species, parcel_id, tenant_id)
    return await _with_calendar(_build_status_from_dict(latest, thresholds), thresholds, tenant_id, parcel_id)


@router.post("/parcels/{parcel_id}/phenology-status/sync")
async def phenology_status_sync(parcel_id: str, request: Request):
    """Explicit recompute. Forces a fresh ``compute_assessment`` (Orion write).

    This is the ONLY write path for phenology status — the GET handler above
    never calls this. Fail-safe: returns ``{"status": "no_crop"}`` when the
    parcel has no assigned crop, ``{"status": "unavailable"}`` when its crop
    cannot be read (never 500s).
    """
    tenant_id = request.state.tenant_id
    try:
        assessment = await compute_assessment(parcel_id, tenant_id)
    except context_client.CropUnavailable:
        return {"status": "unavailable", "parcelId": parcel_id}
    except context_client.CropNotAssessed as exc:
        return {"status": "no_crop", "reason": exc.reason, "parcelId": parcel_id}
    if assessment is None:
        return {"status": "no_crop", "parcelId": parcel_id}

    species = assessment.crop_species or "generic"
    thresholds = await parcel_site.get_parcel_stage_table(species, parcel_id, tenant_id)
    return await _with_calendar(_build_status_from_assessment(assessment, thresholds), thresholds, tenant_id, parcel_id)
