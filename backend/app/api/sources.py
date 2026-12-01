"""Sources endpoint — diagnostic dashboard for data source health per parcel."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timezone

from fastapi import APIRouter, Query, Request

from app.api.assessments import _fetch_assessment_entities
from app.services.observation_medium import base_attribute, effective_medium, log_ignored, reading_allowed
from app.config import get_settings
from app.services import context_client, eo_reader, vegetation_monitoring, worklist
from app.services.parcel_link import PARCEL_PREFIX, parcel_link_targets
from nkz_platform_sdk.device_measurement import read_device_measurement
from nkz_platform_sdk.orion import OrionClient

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sources", tags=["sources"])

# Cache for detail responses: key=parcelId, value=(timestamp, data)
_detail_cache: dict[tuple[str, str], tuple[float, dict]] = {}  # (tenant, parcel)
_DETAIL_CACHE_TTL = 45  # seconds
_EPPO_CODE = re.compile(r"[A-Z0-9]{5,6}")
_MEASUREMENT_PAGE = 50  # DeviceMeasurement page size
_MEASUREMENT_MAX_PAGES = 20  # hard cap on pages per request



def _dt(value):
    """Extract an ISO string from an NGSI-LD DateTime literal (or pass through)."""
    if isinstance(value, dict):
        return value.get("@value") or value.get("value")
    return value


def _sensed_at(o) -> str:
    """The day a satellite observation was taken (YYYY-MM-DD) in both stored shapes; no time is invented."""
    return o.sensing_day.isoformat()


def _freshness(iso_ts: str | None) -> str:
    iso_ts = _dt(iso_ts)
    if not iso_ts:
        return "none"
    try:
        if len(iso_ts) == 10:  # a bare day (satellite products): counted in whole days
            age_d = (datetime.now(timezone.utc).date() - date.fromisoformat(iso_ts)).days
            return "fresh" if age_d <= 1 else "stale" if age_d <= 7 else "none"
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        age_h = (datetime.now(timezone.utc) - dt).total_seconds() / 3600
        if age_h < 24:
            return "fresh"
        if age_h < 168:  # 7 days
            return "stale"
        return "none"
    except Exception:
        return "none"


def _health_indicator(
    sources_active: int,
    sources_total: int,
    has_iot: bool,
    freshest_hours: float | None,
) -> str:
    """Determine the health indicator color for a parcel."""
    if sources_active == 0:
        return "grey"
    if freshest_hours is not None and freshest_hours > 168:
        return "red"
    if has_iot and sources_active >= 3:
        return "green"
    if not has_iot and sources_active >= 3:
        return "blue"
    if sources_active >= 1:
        return "yellow"
    return "red"


def _crop_code(cycle: dict) -> str | None:
    """EPPO code of a crop cycle: its species when that is a code (a name or a concept URL is not one)."""
    value = cycle.get("species")
    return value if isinstance(value, str) and _EPPO_CODE.fullmatch(value) else None


async def _crop_cycle(tenant_id: str, parcel_id: str) -> dict:
    """The cycle the parcel is about (crop timeline), or {} when there is none or it cannot be read."""
    try:
        timeline = await context_client.read_crop_timeline(parcel_id, tenant_id)
    except context_client.CropUnavailable:
        return {}
    return context_client.timeline_cycle(timeline) or {}


# ── Public route (dispatches to list or detail) ──────────────────────────

@router.get("")
async def get_sources(request: Request, parcelId: str | None = Query(None)):
    """Get source health for all parcels or detail for one."""
    if parcelId:
        return await _detail_sources(request, parcelId)
    return await _list_sources(request)


# ── List (all parcels) ───────────────────────────────────────────────────

async def _list_sources(request: Request) -> dict:
    """Get health summary for all parcels.

    Derived from existing Orion-LD entities (CropHealthAssessment,
    Device, DeviceMeasurement, AgriParcel) — no per-parcel external calls.
    """
    tenant_id = getattr(request.state, "tenant_id", "")
    settings = get_settings()
    client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
    try:
        try:
            assessments = await client.query_entities(type="CropHealthAssessment", limit=500, options="keyValues")
        except Exception as e:
            logger.warning("CropHealthAssessment query failed: %s", e)
            assessments = []
        try:
            parcels = await client.query_entities(type="AgriParcel", limit=500, options="keyValues")
        except Exception as e:
            logger.warning("AgriParcel query failed: %s", e)
            parcels = []
        try:
            # Devices, not measurements: the parcel link lives on the Device
            # (controlledAsset). A DeviceMeasurement carries only refDevice.
            iot_devices = await client.query_entities(type="Device", limit=1000, options="keyValues")
        except Exception as e:
            logger.warning("Device query failed: %s", e)
            iot_devices = []
    finally:
        await client.close()

    # Build parcel lookup
    parcel_map: dict[str, dict] = {}
    for p in parcels:
        pid = p.get("id", "").replace("urn:ngsi-ld:AgriParcel:", "")
        if pid:
            parcel_map[pid] = {
                "parcelId": pid,
                "parcelName": p.get("name", pid),
                "hasIot": False,
                "sourcesActive": 0,
                "sourcesDegraded": 0,
                "sourcesDown": 0,
                "healthIndicator": "grey",
            }

    # Count IoT devices per parcel
    iot_by_parcel: dict[str, int] = {}
    for d in iot_devices:
        # controlledAsset is canonical; the ref* names are the migration window
        ref_parcel = d.get("controlledAsset") or d.get("hasAgriParcel") or d.get("refAgriParcel") or ""
        for target in parcel_link_targets(ref_parcel):
            if not target.startswith(PARCEL_PREFIX):
                continue  # a solar park (or anything else) is not a parcel
            pid = target.replace(PARCEL_PREFIX, "")
            iot_by_parcel[pid] = iot_by_parcel.get(pid, 0) + 1

    for pid, count in iot_by_parcel.items():
        if pid in parcel_map:
            parcel_map[pid]["hasIot"] = True
            parcel_map[pid]["sourcesActive"] += 1

    # Count assessments as active source
    now = datetime.now(timezone.utc)
    latest_per_parcel: dict[str, datetime] = {}
    for a in assessments:
        ref_p = a.get("hasAgriParcel") or a.get("refAgriParcel") or ""
        if isinstance(ref_p, dict):
            ref_p = ref_p.get("object", "")
        pid = ref_p.replace("urn:ngsi-ld:AgriParcel:", "")
        if not pid:
            continue

        ts_str = a.get("assessedAt", "")
        try:
            ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        except Exception:
            ts = now
        if pid not in latest_per_parcel or ts > latest_per_parcel[pid]:
            latest_per_parcel[pid] = ts

        if pid in parcel_map:
            fidelity = a.get("dataFidelity", "")
            if fidelity in ("onsite_calibrated", "onsite_uncalibrated"):
                parcel_map[pid]["sourcesActive"] += 1

    # Compute health indicators
    for pid, pdata in parcel_map.items():
        latest = latest_per_parcel.get(pid)
        if latest:
            freshest_h = (now - latest).total_seconds() / 3600
        else:
            freshest_h = None

        pdata["healthIndicator"] = _health_indicator(
            pdata["sourcesActive"], max(pdata["sourcesActive"] + 1, 1), pdata["hasIot"], freshest_h
        )
        pdata["lastCheckedAt"] = now.isoformat()

    return {"parcels": sorted(parcel_map.values(), key=lambda p: p["parcelName"])}


# ── Detail (single parcel) ───────────────────────────────────────────────

async def _detail_sources(request: Request, parcelId: str) -> dict:
    """Get detailed source status for a single parcel.

    Result is cached for 45s to prevent rate-limit abuse on external services.
    """
    tenant_id = getattr(request.state, "tenant_id", "")
    cache_key = (tenant_id, parcelId)
    cached = _detail_cache.get(cache_key)
    if cached:
        ts, data = cached
        if (datetime.now(timezone.utc).timestamp() - ts) < _DETAIL_CACHE_TTL:
            return data

    settings = get_settings()

    now = datetime.now(timezone.utc)
    parcel_urn = f"urn:ngsi-ld:AgriParcel:{parcelId}"

    async def _query(type_: str, q: str = "", limit: int = 1, offset: int = 0) -> list:
        orion = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
        try:
            result = await orion.query_entities(type=type_, q=q or None, limit=limit, offset=offset, options="keyValues")
            if not isinstance(result, list):
                return []
            # Exclude activation scaffolding placeholders (provenance == "placeholder"):
            # they are subscription shims with no data and pollute "latest" picks.
            return [e for e in result if e.get("provenance") != "placeholder"]
        except Exception as e:
            logger.warning("Source query failed for %s: %s", type_, e)
            return []
        finally:
            await orion.close()

    # Query all sources in parallel; devices by any of their parcel relationships.
    device_q = (
        f'(controlledAsset=="{parcel_urn}"'
        f'|hasAgriParcel=="{parcel_urn}"'
        f'|refAgriParcel=="{parcel_urn}")'
    )
    async def _satellite() -> list:
        # Both stored shapes of the parcel's satellite products (zones left out).
        try:
            return await eo_reader.observations(tenant_id, parcel_id=parcelId)
        except Exception as e:  # noqa: BLE001 -- one source failing must not sink the panel
            logger.warning("Source query failed for satellite observations tenant=%s parcel=%s: %s",
                           tenant_id, parcelId, e)
            return []

    results = await asyncio.gather(
        # Every assessment of the parcel: the broker returns them oldest first, in pages.
        _fetch_assessment_entities(tenant_id, parcelId),
        _query("Device", device_q, 20),
        _satellite(),
        _crop_cycle(tenant_id, parcelId),
        _query("WeatherObserved", f'locatedAt=="{parcel_urn}"', 5),
        return_exceptions=True,
    )

    assessments = results[0] if not isinstance(results[0], BaseException) else []
    parcel_devices = results[1] if not isinstance(results[1], BaseException) else []
    satellite_obs = results[2] if not isinstance(results[2], BaseException) else []
    crop_cycle = results[3] if not isinstance(results[3], BaseException) else {}
    weather_obs = results[4] if not isinstance(results[4], BaseException) else []
    # Skip the per-parcel closed-day entity (dailySummary true): this picker
    # wants the running current-conditions station (#1043).
    weather_obs = [e for e in weather_obs if e.get("dailySummary") is not True]

    assessment = max(assessments, key=lambda e: str(e.get("assessedAt") or ""), default={})

    # ── Soil ──────────────────────────────────────────────────────────
    soil_texture = assessment.get("soilTexture")
    soil_ph = assessment.get("soilPh")
    soil_awc = assessment.get("soilAWCmm")
    soil_fc = assessment.get("soilFieldCapacity")
    soil_wp = assessment.get("soilWiltingPoint")
    soil_source = assessment.get("soilDataSource", "unknown")

    soil_ok = soil_texture is not None
    soil = {
        "status": "ok" if soil_ok else "unavailable",
        "freshness": _freshness(assessment.get("assessedAt")),
        "lastDataAt": assessment.get("assessedAt"),
        "summary": " · ".join(
            part
            for part in (
                soil_texture,
                f"pH {soil_ph}" if soil_ph else None,
                f"AWC {soil_awc}mm" if soil_awc else None,
            )
            if part
        ) if soil_texture else "",
        "details": {
            "texture": soil_texture,
            "fieldCapacity": soil_fc,
            "wiltingPoint": soil_wp,
            "awcMm": soil_awc,
            "ph": soil_ph,
            "organicCarbonPct": None,
            "source": soil_source,
        },
    }

    # ── IoT ───────────────────────────────────────────────────────────
    # Readings are their own entities, one per (device, property), reached from
    # the parcel's devices via refDevice — they carry no parcel link themselves.
    iot_sensors = []
    device_urns = [d.get("id", "") for d in parcel_devices if d.get("id")]
    measurements = []
    if device_urns:
        # One term with a value list, whatever the number of devices.
        measurement_q = "refDevice==" + ",".join(f'"{urn}"' for urn in device_urns)
        for page_no in range(_MEASUREMENT_MAX_PAGES):
            page = await _query("DeviceMeasurement", measurement_q, _MEASUREMENT_PAGE, page_no * _MEASUREMENT_PAGE)
            measurements.extend(page)
            if len(page) < _MEASUREMENT_PAGE:
                break
        else:
            logger.warning(
                "Source query for DeviceMeasurement hit the %d-page cap; remaining readings ignored",
                _MEASUREMENT_MAX_PAGES,
            )
    devices_by_urn = {d.get("id"): d for d in parcel_devices if d.get("id")}

    # One reading per DeviceMeasurement, keyed by its CHANNEL in either stored shape (the
    # legacy one, channel in controlledProperty, or the Smart Data Models one, channel in
    # name and catalogue property in controlledProperty).
    readings = [(m, read_device_measurement(m)) for m in measurements]

    # Window-statistic series (airTemperatureMin...) are not sources of their own: drop
    # one only when the base series of the same device is present.
    present = {(r.device_id, r.channel) for _, r in readings if r.channel}
    for m, r in readings:
        metric = r.channel
        if not metric:
            continue
        # Only sensors measuring the right medium count as a source for this metric.
        ref = r.device_id
        base = base_attribute(metric)
        if base != metric and (ref, base) in present:
            continue
        device = devices_by_urn.get(ref)
        if device is None or not reading_allowed(device, metric):
            if device is not None:
                log_ignored(tenant_id, ref, metric, effective_medium(device, metric))
            continue
        val = r.value
        if val is None:
            continue
        unit = "°C" if "Temp" in metric else "µm" if "trunk" in metric.lower() else "%" if "Moisture" in metric else ""
        iot_sensors.append({
            "metric": metric,
            "lastValue": val,
            "lastTs": _dt(m.get("dateObserved")),
            "unit": unit,
        })
    # Orion returns no particular order and the query is capped, so pick the
    # newest explicitly — otherwise a stale sensor can drive the freshness badge.
    iot_sensors.sort(key=lambda s: str(s.get("lastTs") or ""), reverse=True)
    iot_ok = len(iot_sensors) > 0
    iot_freshness = "none"
    if iot_sensors:
        iot_freshness = _freshness(iot_sensors[0].get("lastTs"))

    iot = {
        "status": "ok" if iot_ok else "unavailable",
        "freshness": iot_freshness,
        "lastDataAt": iot_sensors[0]["lastTs"] if iot_sensors else None,
        "summary": f"{len(iot_sensors)} sensores activos" if iot_ok else "sin sensores",
        "sensors": iot_sensors,
    }

    # ── Weather ───────────────────────────────────────────────────────
    weather_parts = []
    weather_last_ts = None
    # Check WeatherObserved entity (SDM standard)
    if weather_obs:
        wo = weather_obs[0]
        # temperature and airTemperature share one IRI; compaction picks either alias.
        temp = wo.get("temperature")
        if temp is None:
            temp = wo.get("airTemperature")
        if temp is not None:
            weather_parts.append(f"{temp}°C")
        et0 = wo.get("et0")
        if et0 is not None:
            weather_parts.append(f"ET0 {et0}mm")
        weather_last_ts = _dt(wo.get("dateObserved"))
    # Fallback: CropHealthAssessment VPD
    if assessment.get("vpdKpa") is not None:
        weather_parts.append(f"VPD {assessment['vpdKpa']:.1f}kPa")
        if not weather_last_ts:
            weather_last_ts = assessment.get("assessedAt")
    weather_summary = " · ".join(weather_parts) if weather_parts else "sin datos"
    weather = {
        "status": "ok" if weather_parts else "unavailable",
        "freshness": _freshness(weather_last_ts),
        "lastDataAt": weather_last_ts,
        "summary": weather_summary,
        "details": {
            "vpdKpa": assessment.get("vpdKpa"),
        },
    }

    # ── Satellite ──────────────────────────────────────────────────────
    ndvi_val = None
    ndvi_ts = None
    # Latest single-scene optical observation that carries NDVI (value = mean).
    latest_ndvi = eo_reader.newest(
        satellite_obs, families=eo_reader.NDVI_FAMILIES, require={eo_reader.NDVI},
    )
    if latest_ndvi is not None:
        ndvi_val = eo_reader.number(latest_ndvi, eo_reader.NDVI)
        ndvi_ts = _sensed_at(latest_ndvi)
    ndvi = {
        "status": "ok" if ndvi_val is not None else "unavailable",
        "freshness": _freshness(ndvi_ts) if isinstance(ndvi_ts, str) else "none",
        "lastDataAt": ndvi_ts if isinstance(ndvi_ts, str) else None,
        "lastValue": ndvi_val,
    }

    # Satellite monitoring state comes from vegetation; unknown (off, down, error) adds nothing.
    try:
        veg = await vegetation_monitoring.parcel_monitoring(tenant_id, parcel_urn)
    except Exception as exc:  # noqa: BLE001 — optional enrichment, never fatal
        logger.warning("vegetation monitoring state failed tenant=%s parcel=%s: %s", tenant_id, parcelId, exc)
        veg = None
    if veg is not None:
        needs = bool(veg.get("needs_activation"))
        ndvi["monitoring"] = {
            "state": veg.get("monitoring"),
            "needs_activation": needs,
            "period_start": (veg.get("period") or {}).get("start"),
            "activation_roles": veg.get("activation_roles") or [],
        }
        if needs:
            ndvi["reason"] = "not_monitored"

    # SAR (Sentinel-1 GRD products)
    sar_val = None
    sar_ts = None
    any_sar = eo_reader.pick(satellite_obs, families=eo_reader.SAR_FAMILIES, require=())
    with_value = [
        o for o in any_sar
        if eo_reader.number(o, eo_reader.VH) is not None or eo_reader.number(o, eo_reader.VV) is not None
    ]
    latest_sar = with_value[-1] if with_value else None
    if latest_sar is not None:
        vh = eo_reader.number(latest_sar, eo_reader.VH)
        sar_val = vh if vh is not None else eo_reader.number(latest_sar, eo_reader.VV)
        sar_ts = _sensed_at(latest_sar)
    sar = {
        "status": "ok" if sar_val is not None else "unavailable",
        "freshness": _freshness(sar_ts) if isinstance(sar_ts, str) else "none",
        "lastDataAt": sar_ts if isinstance(sar_ts, str) else None,
        "lastValue": sar_val,
        "reason": None if sar_val is not None else ("no_entity" if any_sar else "no_parcel_data"),
    }

    # ── Crop ───────────────────────────────────────────────────────────
    # The cycle the parcel is about (crop timeline); its name is readable text, never a catalogue URN.
    crop_code = _crop_code(crop_cycle)
    crop_label = (worklist.readable_crop_text(crop_cycle.get("crop_name"))
                  or worklist.readable_crop_text(crop_cycle.get("species")))
    crop_ok = bool(crop_label)
    planting_date = (crop_cycle.get("start") or {}).get("date")
    phenology_stage = assessment.get("phenologyStage")
    crop = {
        "status": "ok" if crop_ok else "unavailable",
        "freshness": "fresh" if crop_ok else "none",
        "lastDataAt": planting_date,
        "species": crop_label,
        "eppoCode": crop_code,
        "variety": crop_cycle.get("variety"),
        "plantingDate": planting_date,
        "harvestDate": (crop_cycle.get("end") or {}).get("date"),
        "phenologyStage": phenology_stage,
        "gddProgressPct": None,
        "source": "crop_timeline" if crop_ok else "none",
    }

    # ── BioOrchestrator ────────────────────────────────────────────────
    phenology_source = assessment.get("phenologySource", "default")
    kc_val = assessment.get("kc")
    bio_ok = phenology_source != "default" or kc_val is not None
    bio_generic = phenology_source == "default"
    bio = {
        "status": "ok" if bio_ok else "unavailable",
        "freshness": _freshness(assessment.get("assessedAt")),
        "lastDataAt": assessment.get("assessedAt"),
        "summary": "generic" if bio_generic else (f"Kc={kc_val}" if kc_val else "no_parameters"),
        "matchLevel": "SPECIES" if phenology_source == "bioorchestrator" else "NONE",
        "details": {
            "kc": kc_val,
            "d1": assessment.get("d1"),
            "d2": assessment.get("d2"),
            "ky": None,
            "mdsRef": None,
            "provenance": None,
            "generic": bio_generic,
        },
    }

    # ── Risks ──────────────────────────────────────────────────────────
    risks_alerts = []
    # Placeholder risk logic — expandable with real disease/thermal models
    risks = {
        "status": "advisory" if risks_alerts else "none",
        "alerts": risks_alerts,
    }

    response = {
        "parcelId": parcelId,
        "checkedAt": now.isoformat(),
        "sources": {
            "soil": soil,
            "iot": iot,
            "weather": weather,
            "satellite": {"ndvi": ndvi, "sar": sar},
            "crop": crop,
            "bioorchestrator": bio,
            "risks": risks,
        },
    }

    _detail_cache[cache_key] = (now.timestamp(), response)
    return response
