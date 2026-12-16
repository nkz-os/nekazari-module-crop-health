"""Assessments API — query CropHealthAssessment entities from Orion-LD."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, HTTPException, Query, Request

from app.api.assessment_mapper import (
    dedupe_latest_per_parcel,
    PARCEL_VALUE_KEYS,
    dedupe_latest_per_zone,
    differs_from_parcel,
    extract_parcel_id,
    extract_zone_id,
    extract_zone_urn,
    map_entity_to_assessment,
    map_entity_to_zone_assessment,
    nkz_value,
    prop_value,
)
from app.config import get_settings
from app.services import context_client
from app.services import eo_reader, vegetation_monitoring, worklist
from app.services.parcel_link import PARCEL_PREFIX
from app.services.zonation import is_whole_parcel, mark_sensor_nearby, resolve_zones
from nkz_platform_sdk.orion import OrionClient

router = APIRouter()

logger = logging.getLogger(__name__)

# Gateway-injected identity the timeseries-reader needs to authorize a call
# made on behalf of the user (its routes sit behind require_auth).
_READER_FORWARDED_HEADERS = ("Authorization", "X-Tenant-ID", "X-Auth-Signature")

_WORKLIST_KEYS = ("recommendedAction", "vigorCondition", "phenologyDeviation")

WORKLIST_MAX_CONCURRENCY = 10
WORKLIST_PARCEL_TIMEOUT_S = 10.0
# One deadline for the whole request; the gateway proxy gives up at 30 s.
WORKLIST_REQUEST_DEADLINE_S = 20

ORION_PAGE_SIZE = 1000
ORION_MAX_PAGES = 5
_DEFAULT_INPUTS = {"timeline": None, "agro": None, "forecast": None, "history": []}


async def _query_paged(client, **params) -> list[dict]:
    """All rows of an Orion query: pages of ORION_PAGE_SIZE, at most ORION_MAX_PAGES."""
    rows: list[dict] = []
    for page in range(ORION_MAX_PAGES):
        batch = await client.query_entities(limit=ORION_PAGE_SIZE, offset=page * ORION_PAGE_SIZE, **params)
        rows.extend(batch)
        if len(batch) < ORION_PAGE_SIZE:
            break
    else:
        logger.warning("orion: paged query hit the %d-page cap type=%s", ORION_MAX_PAGES, params.get("type"))
    return rows


def _request_budget() -> tuple[asyncio.Semaphore, float]:
    """A concurrency bound and an absolute deadline (loop time), both owned by one request."""
    return (asyncio.Semaphore(WORKLIST_MAX_CONCURRENCY),
            asyncio.get_running_loop().time() + WORKLIST_REQUEST_DEADLINE_S)


async def _bounded_inputs(request: Request | None, state, tenant_id: str, parcel_short: str,
                          semaphore: asyncio.Semaphore, deadline: float, *,
                          with_history: bool = True) -> dict:
    """Inputs of one parcel under the request's concurrency bound and deadline; defaults on timeout."""
    from app.services.worklist_sources import gather_parcel_inputs  # lazy: avoids an import cycle

    loop = asyncio.get_running_loop()
    async with semaphore:
        timeout = min(WORKLIST_PARCEL_TIMEOUT_S, max(0.0, deadline - loop.time()))
        try:
            return await asyncio.wait_for(
                gather_parcel_inputs(request, state, tenant_id, parcel_short, with_history=with_history),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            logger.warning("worklist: inputs timed out tenant=%s parcel=%s after %.1fs",
                           tenant_id, parcel_short, timeout)
            return {**_DEFAULT_INPUTS, "history": [], "_degraded": True}


def get_redis_state():
    """Late import: app.main imports this package. None when the app is not started."""
    try:
        from app.main import get_redis_state as _get

        return _get()
    except Exception as exc:  # noqa: BLE001 — forecast is optional input to the work list
        logger.warning("worklist: redis state unavailable: %s", exc)
        return None


def _flat(entity: dict | None) -> dict | None:
    """Plain values of the assessment attributes the work-list rules read."""
    if not entity:
        return None
    return {k: prop_value(entity, k, None) for k in _WORKLIST_KEYS}


def _planned_crop(timeline: dict | None, today: date) -> dict | None:
    planned = worklist.planned_cycle(timeline, today) or {}
    species = planned.get("species")
    if not species:
        return None
    out: dict = {"species": species}
    if planned.get("names"):
        out["names"] = planned["names"]
    sowing = (planned.get("start") or {}).get("date")
    out["sowingDate"] = sowing or None
    return out


def _local_today(timeline: dict | None, now: datetime) -> date:
    """The parcel's local day from the crop timeline, else the UTC date."""
    try:
        return date.fromisoformat(str((timeline or {}).get("at"))[:10])
    except ValueError:
        return now.date()


def _worklist_fields(*, assessment: dict | None, assessed_at: str | None, crop_name: str | None,
                     inputs: dict, alerts: list[dict], now: datetime,
                     monitoring_needed: bool = False) -> dict:
    """Crop status, freshness, next job and surprise of one parcel (pure over its inputs)."""
    timeline = inputs.get("timeline")
    status = worklist.crop_status(timeline)
    fresh = worklist.freshness(assessed_at, now)
    # An old assessment of a crop-less parcel must not drive its job or surprise.
    active = status == "active"
    live = assessment if active else None
    today = _local_today(timeline, now)
    return {
        "cropStatus": status,
        "freshness": fresh,
        "stale": fresh == "stale" or (status == "none" and assessed_at is not None),
        "nextJob": worklist.next_job(
            assessment=live, timeline=timeline, agro=inputs.get("agro"),
            alerts=alerts, forecast=inputs.get("forecast") if active else None,
            today=today,
        ),
        "jobs": worklist.actionable_jobs(
            assessment=live, timeline=timeline, agro=inputs.get("agro"),
            alerts=alerts, forecast=inputs.get("forecast") if active else None,
            today=today, monitoring_needed=monitoring_needed,
        ),
        "surprise": worklist.surprise(
            assessment=live, history=(inputs.get("history") or []) if active else [], alerts=alerts,
        ),
        "plannedCrop": _planned_crop(timeline, today),
        "lastAssessment": (
            {"assessedAt": assessed_at, "cropName": crop_name}
            if status == "none" and assessed_at is not None else None
        ),
    }


async def _alerts_safe(tenant_id: str, *, strict: bool = False) -> list[dict] | None:
    """Active disease alerts; [] on failure, or None when `strict` (the caller marks rows degraded)."""
    try:
        return await _active_alert_rows(tenant_id, strict=strict)
    except Exception as exc:  # noqa: BLE001
        logger.warning("worklist: alerts failed tenant=%s: %s", tenant_id, exc)
        return None if strict else []


def _reader_headers(request: Request) -> dict[str, str]:
    """Forward the caller's auth context to the timeseries-reader (only headers present)."""
    return {
        name: value
        for name in _READER_FORWARDED_HEADERS
        if (value := request.headers.get(name))
    }


async def _fetch_assessment_entities(tenant_id: str, parcel_id: str = "") -> list[dict]:
    settings = get_settings()
    client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
    try:
        q = None
        if parcel_id:
            q = (
                f'(hasAgriParcel=="urn:ngsi-ld:AgriParcel:{parcel_id}"'
                f'|refAgriParcel=="urn:ngsi-ld:AgriParcel:{parcel_id}")'
            )
        entities = await _query_paged(client, type="CropHealthAssessment", q=q, options="keyValues")
        # Exclude activation scaffolding placeholders (provenance == "placeholder"):
        # they carry no data and out-rank real dated assessments by assessedAt.
        return [e for e in entities if e.get("provenance") != "placeholder"]
    except Exception as e:
        logger.warning("Orion CropHealthAssessment query failed: %s", e)
        return []
    finally:
        await client.close()


async def _fetch_parcel_names(tenant_id: str) -> dict[str, str]:
    """Fetch AgriParcel display names keyed by short parcel id.

    The assessment mapper only sees the CropHealthAssessment entity, so it
    cannot know the human-readable parcel name (AgriParcel.name). Widgets
    fall back to the bare UUID without this lookup.
    """
    settings = get_settings()
    client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
    try:
        parcels = await client.query_entities(
            type="AgriParcel",
            limit=200,
            options="keyValues",
        )
    except Exception as e:
        logger.warning("Orion AgriParcel query failed (names): %s", e)
        return {}
    finally:
        await client.close()

    names: dict[str, str] = {}
    for p in parcels:
        pid = str(p.get("id", "")).replace("urn:ngsi-ld:AgriParcel:", "")
        if not pid:
            continue
        name = p.get("name")
        if isinstance(name, dict):
            name = name.get("value")
        names[pid] = name or pid
    return names


async def _fetch_zone_assessment_entities(tenant_id: str, parcel_id: str = "") -> list[dict]:
    settings = get_settings()
    client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
    try:
        q = None
        if parcel_id:
            q = (
                f'(hasAgriParcel=="urn:ngsi-ld:AgriParcel:{parcel_id}"'
                f'|refAgriParcel=="urn:ngsi-ld:AgriParcel:{parcel_id}")'
            )
        return await _query_paged(client, type="CropHealthZoneAssessment", q=q, options="keyValues")
    except Exception as e:
        logger.warning("Orion CropHealthZoneAssessment query failed: %s", e)
        return []
    finally:
        await client.close()


def _zone_geometry_lookup(zones: list) -> dict[str, dict]:
    """Map zoneId and zone URN to the zone's geometry metadata."""
    by_id: dict[str, dict] = {}
    for z in zones:
        entry = {
            "geometry": z.geometry,
            "sensorNearby": z.sensor_nearby,
        }
        by_id[z.zone_id] = entry
        if z.urn:
            by_id[z.urn] = entry
    return by_id


def _flag_sensor_nearby(live: list, parcel_id: str, devices: list[dict]) -> None:
    """Mark the zones that contain a located sensor of the parcel (positions only, no readings)."""
    if is_whole_parcel(live):
        return
    from app.services.pipeline import located_parcel_sensors

    try:
        mark_sensor_nearby(live, located_parcel_sensors(devices, parcel_id, live))
    except Exception as exc:  # noqa: BLE001 -- the flag is optional
        logger.warning("sensorNearby: flag failed for %s: %s", parcel_id, exc)


async def _parcel_values(tenant_id: str, parcel_id: str) -> dict:
    """Four headline values of the parcel's latest assessment ({} if none)."""
    entities = await _fetch_assessment_entities(tenant_id, parcel_id=parcel_id)
    if not entities:
        return {}
    latest = map_entity_to_assessment(max(entities, key=lambda e: prop_value(e, "assessedAt", "")))
    return {k: latest.get(k) for k in PARCEL_VALUE_KEYS}


def _live_zone_assessments(entities: list[dict], live: list, parcel_values: dict) -> list[dict]:
    """Latest assessment per live zone of the current run, mapped and flagged against the parcel.

    Only assessments of a live level AND of the live zoning run are kept (before
    deduplicating): the state of an older geometry is never shown on the new one.
    """
    run_by_key: dict[str, str | None] = {}
    for z in live:
        run_by_key[z.zone_id] = z.zone_version
        if z.urn:
            run_by_key[z.urn] = z.zone_version

    def _is_current(e: dict) -> bool:
        for key in (extract_zone_id(e), extract_zone_urn(e)):
            if key in run_by_key:
                run = run_by_key[key]
                return run is not None and nkz_value(e, "zoningRunId") == run
        return False

    kept = [e for e in entities if _is_current(e)]
    lookup = _zone_geometry_lookup(live)
    zones: list[dict] = []
    for entity in dedupe_latest_per_zone(kept):
        meta = lookup.get(extract_zone_urn(entity)) or lookup.get(extract_zone_id(entity)) or {}
        zone = map_entity_to_zone_assessment(
            entity,
            geometry=meta.get("geometry"),
            sensor_nearby=meta.get("sensorNearby"),
        )
        zone["differsFromParcel"] = differs_from_parcel(zone, parcel_values)
        zones.append(zone)
    return zones


def _sort_by_rank(zones: list[dict], live: list) -> list[dict]:
    """Order by the live zone rank (None last), then zoneId."""
    rank = {z.zone_id: z.zone_rank for z in live}

    def _key(z: dict):
        r = rank.get(z.get("zoneId"))
        return (r is None, r if r is not None else 0, z.get("zoneId", ""))

    return sorted(zones, key=_key)


@router.get("/assessments/zones/all")
async def all_zone_assessments(request: Request):
    """Latest assessment per live zone of every parcel — map-layer compat."""
    tenant_id = getattr(request.state, "tenant_id", "")
    entities = await _fetch_zone_assessment_entities(tenant_id)
    by_parcel: dict[str, list[dict]] = {}
    for e in entities:
        pid = extract_parcel_id(e)
        if pid:
            by_parcel.setdefault(pid, []).append(e)

    semaphore = asyncio.Semaphore(WORKLIST_MAX_CONCURRENCY)

    from app.services.pipeline import _list_devices

    devices = await _list_devices(tenant_id)  # one listing for every parcel

    async def _resolve(pid: str):
        async with semaphore:
            live, values = await asyncio.gather(
                resolve_zones(f"urn:ngsi-ld:AgriParcel:{pid}", tenant_id, {}),
                _parcel_values(tenant_id, pid),
            )
            _flag_sensor_nearby(live, pid, devices)
            return live, values

    pids = sorted(by_parcel)
    resolved = await asyncio.gather(*(_resolve(pid) for pid in pids))
    zones: list[dict] = []
    parcel_values: dict[str, dict] = {}
    for pid, (live, values) in zip(pids, resolved):
        parcel_values[pid] = values
        if is_whole_parcel(live):
            continue
        zones.extend(_sort_by_rank(_live_zone_assessments(by_parcel[pid], live, values), live))
    zones.sort(key=lambda z: z.get("parcelId", ""))  # stable: rank order kept within a parcel
    return {"zones": zones, "parcelValues": parcel_values}


@router.get("/assessments/zones")
async def zone_assessments(
    request: Request,
    parcelId: str = Query("", alias="parcelId"),
):
    """Latest zone assessment per live management zone, flagged against the parcel.

    Assessments of zones that no longer exist are dropped before deduplicating.
    """
    if not parcelId:
        return {"zones": [], "isWholeParcel": True, "parcelValues": {}}

    tenant_id = getattr(request.state, "tenant_id", "")
    live = await resolve_zones(f"urn:ngsi-ld:AgriParcel:{parcelId}", tenant_id, {})

    parcel_values = await _parcel_values(tenant_id, parcelId)

    if is_whole_parcel(live):
        return {"zones": [], "isWholeParcel": True, "parcelValues": parcel_values}

    from app.services.pipeline import _list_devices

    _flag_sensor_nearby(live, parcelId, await _list_devices(tenant_id))
    entities = await _fetch_zone_assessment_entities(tenant_id, parcel_id=parcelId)
    zones = _live_zone_assessments(entities, live, parcel_values)
    zones = _sort_by_rank(zones, live)
    return {"zones": zones, "isWholeParcel": not zones, "parcelValues": parcel_values}


def _linear_regression_stats(pairs: list[dict]) -> dict:
    valid = [
        (float(p["ndvi"]), float(p["cwsi"]))
        for p in pairs
        if p.get("ndvi") is not None and p.get("cwsi") is not None
    ]
    n = len(valid)
    if n < 3:
        return {"n": n, "r2": None, "slope": None, "intercept": None}

    xs = [x for x, _ in valid]
    ys = [y for _, y in valid]
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    ss_xx = sum((x - mean_x) ** 2 for x in xs)
    if ss_xx == 0:
        return {"n": n, "r2": None, "slope": None, "intercept": None}

    ss_xy = sum((x - mean_x) * (y - mean_y) for x, y in valid)
    slope = ss_xy / ss_xx
    intercept = mean_y - slope * mean_x

    ss_tot = sum((y - mean_y) ** 2 for y in ys)
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in valid)
    r2 = 1 - (ss_res / ss_tot) if ss_tot else None
    if r2 is not None and r2 < 0:
        r2 = 0.0

    return {
        "n": n,
        "r2": round(r2, 3) if r2 is not None else None,
        "slope": round(slope, 4),
        "intercept": round(intercept, 4),
    }


async def _latest_worklist(request: Request, tenant_id: str, parcel_id: str,
                           entity: dict | None, mapped: dict) -> dict:
    """Work-list fields for the single-parcel answer; never raises."""
    try:
        semaphore, deadline = _request_budget()
        inputs, alerts = await asyncio.gather(
            _bounded_inputs(request, get_redis_state(), tenant_id, parcel_id, semaphore, deadline),
            _alerts_safe(tenant_id),
        )
        fields = _worklist_fields(
            assessment=_flat(entity), assessed_at=mapped.get("assessedAt"),
            crop_name=mapped.get("cropName"), inputs=inputs,
            alerts=[a for a in alerts if a.get("parcelId") == parcel_id],
            now=datetime.now(timezone.utc),
        )
        fields.pop("lastAssessment")
        return fields
    except Exception as exc:  # noqa: BLE001
        logger.warning("worklist: latest fields failed tenant=%s parcel=%s: %s", tenant_id, parcel_id, exc)
        return {}


# The reason is a detail of the answer: it never holds the assessment for longer.
_REASON_TIMEOUT_S = 2.0


async def _no_balance_reason(entity: dict, assessment: dict) -> str | None:
    """Why an assessed crop has neither balance nor Kc, asked to the curve itself.

    A curve that cannot be read, or that can be read now, says nothing against the crop: the
    coefficient was unavailable when the parcel was assessed.
    """
    species = assessment.get("cropSpecies")
    if not species or assessment.get("kc") is not None or assessment.get("soilWaterMm") is not None:
        return None
    try:
        sowing = date.fromisoformat(str(prop_value(entity, "seasonStart") or "")[:10])
    except ValueError:
        sowing = None
    try:
        curve = await asyncio.wait_for(context_client.get_kc_curve(species, sowing), _REASON_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.warning("no balance reason: no answer from the Kc curve in %.1f s (species=%s)", _REASON_TIMEOUT_S, species)
        curve = None
    if not curve or curve.get("available") or curve.get("perennial"):
        return "coefficient_unavailable"
    return "sowing_unknown" if curve.get("reason") == "sowing_unknown" else "no_crop_coefficient"


@router.get("/assessments/latest")
async def latest_assessments(
    request: Request,
    parcelId: str = Query("", alias="parcelId"),
):
    """Return the latest CropHealthAssessment per parcel, or for one parcel if filtered."""
    tenant_id = getattr(request.state, "tenant_id", "")
    entities = await _fetch_assessment_entities(tenant_id, parcel_id=parcelId)

    extra: dict = {}
    if parcelId:
        if entities:
            latest = max(entities, key=lambda e: prop_value(e, "assessedAt", ""))
            assessments = [map_entity_to_assessment(latest)]
            extra, reason = await asyncio.gather(
                _latest_worklist(request, tenant_id, parcelId, latest, assessments[0]),
                _no_balance_reason(latest, assessments[0]),
            )
            assessments[0]["soilWaterReason"] = reason
        else:
            assessments = []
            extra = await _latest_worklist(request, tenant_id, parcelId, None, {})
    else:
        latest_entities = dedupe_latest_per_parcel(entities)
        assessments = [map_entity_to_assessment(e) for e in latest_entities]
        assessments.sort(key=lambda a: a.get("assessedAt", ""), reverse=True)

    # Resolve human-readable parcel names (AgriParcel.name) so widgets label
    # parcels instead of falling back to the bare UUID.
    parcel_names = await _fetch_parcel_names(tenant_id)
    for a in assessments:
        pid = a.get("parcelId")
        if pid and pid in parcel_names:
            a["parcelName"] = parcel_names[pid]

    return {"assessments": assessments, **extra}


@router.get("/assessments/all")
async def all_assessments(request: Request):
    """Alias for latest assessments without parcel filter (map-layer compat)."""
    return await latest_assessments(request, parcelId="")


class HistoryUnavailable(Exception):
    """The assessment series could not be read: not the same as a parcel without assessments."""


async def _history_points(
    request: Request,
    parcel_id: str,
    days: int,
    from_: date | None = None,
    to: date | None = None,
) -> list[dict]:
    """CropHealthAssessment series for a parcel, oldest first; [] when it has none.

    Raises HistoryUnavailable when the series could not be read.
    """
    try:
        settings = get_settings()
        start = from_ or (datetime.now(timezone.utc).date() - timedelta(days=days))
        params = {
            "attrs": "cwsiValue,mdsValue,waterBalanceDeficit,compositeStressIndex,overallSeverity,waterStressLevel",
            "limit": 500,
            "from": f"{start.isoformat()}T00:00:00Z",
        }
        if to is not None:
            # Reader's upper bound is exclusive: close the day so `to` is inclusive.
            params["to"] = f"{to.isoformat()}T23:59:59.999999Z"
        url = f"{settings.weather_api_url}/api/timeseries/type/CropHealthAssessment/parcel/{parcel_id}/data"
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, params=params, headers=_reader_headers(request))
            resp.raise_for_status()
            result = resp.json()

        points = [
            {
                "date": p.get("observed_at", ""),
                "cwsi": p.get("cwsiValue"),
                "mds": p.get("mdsValue"),
                "balance": p.get("waterBalanceDeficit"),
                "composite": p.get("compositeStressIndex"),
                "severity": p.get("overallSeverity"),
                "waterStressLevel": p.get("waterStressLevel"),
            }
            for p in result.get("data", [])
        ]
        points.sort(key=lambda p: p["date"])
        return points
    except httpx.HTTPStatusError as e:
        logger.error(
            "History query failed: timeseries-reader returned HTTP %s (parcel=%s)",
            e.response.status_code,
            parcel_id,
        )
        raise HistoryUnavailable(f"HTTP {e.response.status_code}") from e
    except Exception as e:
        # A timeout has no message of its own: without its type the log line was empty.
        logger.error("History query failed: %s %s (parcel=%s)", type(e).__name__, e, parcel_id)
        raise HistoryUnavailable(type(e).__name__) from e


@router.get("/assessments/history")
async def assessment_history(
    request: Request,
    parcelId: str = "",
    days: int = 7,
    from_: date | None = Query(None, alias="from"),
    to: date | None = None,
):
    """Return CWSI/MDS/water balance/composite time series for a parcel, oldest first.

    Range: ``from``/``to`` (UTC dates, ``to`` inclusive). Without ``from`` it is
    ``today - days``; without ``to`` the reader's default (now) applies.
    Queries timeseries-reader (no direct DB access), forwarding the caller's auth.
    503 when the series could not be read: an empty list only means "no assessments".
    """
    if not parcelId:
        return {"points": []}
    try:
        points = await _history_points(request, parcelId, days, from_=from_, to=to)
    except HistoryUnavailable as exc:
        raise HTTPException(status_code=503, detail={"code": "history_unavailable"}) from exc
    return {"points": points}


@router.get("/assessments/correlation")
async def ndvi_cwsi_correlation(
    request: Request,
    parcelId: str = "",
    days: int = 30,
):
    """Return paired NDVI/CWSI data points for correlation analysis.

    Reads the parcel's last 30 satellite NDVI observations (both stored shapes) and the
    CropHealthAssessment series from timeseries-reader, aligned by day.
    """
    if not parcelId:
        return {"pairs": []}

    pairs = []
    try:
        tenant_id = getattr(request.state, "tenant_id", "")
        try:
            obs = await eo_reader.observations(tenant_id, parcel_id=parcelId)
            ndvi_obs = eo_reader.pick(obs, families=eo_reader.NDVI_FAMILIES, require={eo_reader.NDVI})[-30:]
        except Exception as e:
            logger.warning("ndvi_cwsi_correlation satellite read failed tenant=%s parcel=%s: %s", tenant_id, parcelId, e)
            ndvi_obs = []

        # Query CropHealthAssessment from timeseries-reader (no direct DB)
        settings = get_settings()
        url = (
            f"{settings.weather_api_url}/api/timeseries/type/CropHealthAssessment"
            f"/parcel/{parcelId}/data"
            f"?attrs=cwsiValue&limit=500"
        )
        cwsi_by_date = {}
        async with httpx.AsyncClient(timeout=10.0) as http_client:
            resp = await http_client.get(url, headers=_reader_headers(request))
            resp.raise_for_status()
            result = resp.json()
            for p in result.get("data", []):
                date_str = str(p.get("observed_at", ""))[:10]
                cwsi_val = p.get("cwsiValue")
                if date_str and cwsi_val is not None:
                    cwsi_by_date[date_str] = float(cwsi_val)

            # Align satellite and ground data by sensing day
            for o in ndvi_obs:
                date_str = o.sensing_day.isoformat()
                pairs.append({
                    "date": date_str,
                    "ndvi": eo_reader.number(o, eo_reader.NDVI),
                    "cwsi": cwsi_by_date.get(date_str),
                })

    except Exception as e:
        logger.error("Correlation query failed: %s", e)

    stats = _linear_regression_stats(pairs)
    return {"pairs": pairs, "stats": stats}


@router.get("/assessments/export")
async def export_assessments(
    request: Request,
    parcelId: str = "",
    days: int = 30,
    format: str = "csv",
):
    """Export crop health indicators as CSV with source metadata and dataFidelity.

    Returns a CSV file with columns:
    date, cwsiValue, mdsValue, waterBalanceDeficit, vigorIndex,
    compositeStressIndex, yieldUtilizationPct, overallSeverity,
    recommendedAction, phenologySource, dataFidelity
    """
    import csv
    import io

    from fastapi.responses import StreamingResponse

    tenant_id = getattr(request.state, "tenant_id", "")
    settings = get_settings()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "date", "cwsiValue", "mdsValue", "mdsSeverity", "vpdKpa",
        "waterBalanceDeficit_mm", "vigorIndex", "vigorCondition",
        "compositeStressIndex", "dominantStressor",
        "yieldUtilizationPct", "yieldGapConfidence",
        "thermalCondition", "thermalSeverity",
        "overallSeverity", "recommendedAction",
        "phenologySource", "dataFidelity",
    ])

    try:
        q = f'(hasAgriParcel=="urn:ngsi-ld:AgriParcel:{parcelId}"|refAgriParcel=="urn:ngsi-ld:AgriParcel:{parcelId}")' if parcelId else None
        client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
        try:
            entities = await client.query_entities(type="CropHealthAssessment", q=q, limit=100, options="keyValues")
        except Exception as e:
            logger.warning("export_assessments Orion query failed: %s", e)
            entities = []
        finally:
            await client.close()

        for e in entities:
            writer.writerow([
                e.get("assessedAt", ""),
                e.get("cwsiValue", ""),
                e.get("mdsValue", ""),
                e.get("mdsSeverity", ""),
                e.get("vpdKpa", ""),
                e.get("waterBalanceDeficit", ""),
                e.get("vigorIndex", ""),
                e.get("vigorCondition", ""),
                e.get("compositeStressIndex", ""),
                e.get("dominantStressor", ""),
                e.get("yieldUtilizationPct", ""),
                e.get("yieldGapConfidence", ""),
                e.get("thermalCondition", ""),
                e.get("thermalSeverity", ""),
                e.get("overallSeverity", ""),
                e.get("recommendedAction", ""),
                e.get("phenologySource", ""),
                e.get("dataFidelity", ""),
            ])
    except Exception as e:
        logger.error("Export failed: %s", e)
        output.write(f"Error: {e}\n")

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=crop-health-export-{parcelId or 'all'}.csv"},
    )


@router.get("/parcels")
async def list_parcels(request: Request):
    """Return lightweight list of all tenant parcels with latest crop health status.

    Queries Orion-LD for CropHealthAssessment entities (grouped by parcel,
    latest per parcel) and AgriParcel entities (for name and area).
    Parcels without assessments appear with hasData=false.
    """
    tenant_id = getattr(request.state, "tenant_id", "")
    parcels = await build_parcel_rows(request, tenant_id)
    parcels.sort(key=worklist.rank)
    summary = {
        "surprises": sum(1 for p in parcels if p["surprise"]),
        "jobsToday": sum(1 for p in parcels if (p["nextJob"] or {}).get("when") == "today"),
        "noData": sum(1 for p in parcels
                      if p.get("cropStatus") == "active" and not p.get("hasData")),
    }
    return {"parcels": parcels, "summary": summary}


async def build_parcel_rows(request: Request | None, tenant_id: str, *,
                            with_history: bool = True, strict: bool = False) -> list[dict]:
    """The work-list rows of a tenant's parcels (unsorted), as `GET /parcels` serves them.

    `strict` re-raises Orion read failures instead of degrading to an empty list, for
    callers (the work-alert job) that must not mistake an outage for "no parcels".
    `with_history=False` skips the timeseries history, which needs a user `request`.
    In strict mode a row whose inputs are unreliable (per-parcel timeout, malformed row,
    unreadable disease alerts) carries `_degraded: True`: its job is unknown, not absent.
    """
    settings = get_settings()
    client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)

    try:
        # Query 1: CropHealthAssessment entities
        try:
            assessments_raw = await _query_paged(client, type="CropHealthAssessment", options="keyValues")
        except Exception as e:
            logger.warning("list_parcels CropHealthAssessment query failed: %s", e)
            if strict:
                raise
            assessments_raw = []

        # Query 2: AgriParcel entities
        try:
            parcels_raw = await _query_paged(client, type="AgriParcel", options="keyValues")
        except Exception as e:
            logger.warning("list_parcels AgriParcel query failed: %s", e)
            if strict:
                raise
            parcels_raw = []
    except Exception as e:
        logger.error("Failed to query Orion-LD for parcels: %s", e)
        if strict:
            raise
        return []
    finally:
        await client.close()

    # Build assessment lookup by parcel ID (keep latest per parcel)
    assessment_by_parcel: dict[str, dict] = {}
    for e in assessments_raw:
        parcel = extract_parcel_id(e)  # the broker may compact the link under either name
        if not parcel:
            continue
        existing = assessment_by_parcel.get(parcel)
        if existing is None or (e.get("assessedAt", "") > existing.get("assessedAt", "")):
            assessment_by_parcel[parcel] = e

    # Build parcel info lookup
    parcel_info: dict[str, dict] = {}
    for p in parcels_raw:
        pid = p.get("id", "").replace("urn:ngsi-ld:AgriParcel:", "")
        if not pid:
            continue
        parcel_info[pid] = p

    # Merge: parcels with assessments first, then parcels without
    parcels: list[dict] = []
    seen: set[str] = set()

    for pid, a in assessment_by_parcel.items():
        if pid not in parcel_info:
            continue  # ghost: assessment references a deleted/non-existent AgriParcel
        seen.add(pid)
        info = parcel_info[pid]
        name_val = info.get("name")
        if isinstance(name_val, dict):
            name_val = name_val.get("value")
        area_val = info.get("area")
        if isinstance(area_val, dict):
            area_val = area_val.get("value")
        parcels.append({
            "parcelId": pid,
            "parcelName": name_val or pid,
            "cropName": a.get("cropName") if not isinstance(a.get("cropName"), dict) else a.get("cropName", {}).get("value"),
            "phenologyStage": a.get("phenologyStage") if not isinstance(a.get("phenologyStage"), dict) else a.get("phenologyStage", {}).get("value"),
            "areaHa": area_val,
            "overallSeverity": a.get("overallSeverity", "LOW") if not isinstance(a.get("overallSeverity"), dict) else a.get("overallSeverity", {}).get("value", "LOW"),
            "cwsiValue": a.get("cwsiValue") if not isinstance(a.get("cwsiValue"), dict) else a.get("cwsiValue", {}).get("value"),
            "vigorIndex": a.get("vigorIndex") if not isinstance(a.get("vigorIndex"), dict) else a.get("vigorIndex", {}).get("value"),
            "assessedAt": a.get("assessedAt") if not isinstance(a.get("assessedAt"), dict) else a.get("assessedAt", {}).get("value"),
            "irrigationRegime": prop_value(a, "irrigationRegime"),
            "hasData": True,
        })

    for pid, info in parcel_info.items():
        if pid in seen:
            continue
        name_val = info.get("name")
        if isinstance(name_val, dict):
            name_val = name_val.get("value")
        parcels.append({
            "parcelId": pid,
            "parcelName": name_val or pid,
            "hasData": False,
        })

    # Work-list fields: inputs of every parcel gathered in parallel, alerts once per request.
    state = get_redis_state()
    now = datetime.now(timezone.utc)
    semaphore, deadline = _request_budget()
    alerts, inputs_list = await asyncio.gather(
        _alerts_safe(tenant_id, strict=strict),
        asyncio.gather(*(
            _bounded_inputs(request, state, tenant_id, p["parcelId"], semaphore, deadline,
                            with_history=with_history)
            for p in parcels
        )),
    )
    alerts_failed = alerts is None
    alerts = alerts or []
    # One read per tenant; None (vegetation off or unreachable) means no row gets the job.
    try:
        candidates = await vegetation_monitoring.tenant_candidates(tenant_id)
    except Exception as exc:  # noqa: BLE001 — the prompt is optional, never fatal
        logger.warning("worklist: monitoring candidates failed tenant=%s: %s", tenant_id, exc)
        candidates = None
    for p, inputs in zip(parcels, inputs_list):
        if strict and (alerts_failed or inputs.get("_degraded")):
            p["_degraded"] = True
        try:
            p.update(_worklist_fields(
                assessment=_flat(assessment_by_parcel.get(p["parcelId"])),
                assessed_at=p.get("assessedAt"), crop_name=p.get("cropName"), inputs=inputs,
                alerts=[a for a in alerts if a.get("parcelId") == p["parcelId"]], now=now,
                monitoring_needed=candidates is not None and PARCEL_PREFIX + p["parcelId"] in candidates,
            ))
        except Exception as exc:  # noqa: BLE001 — one malformed parcel degrades to defaults
            logger.warning("worklist: row degraded tenant=%s parcel=%s: %s", tenant_id, p["parcelId"], exc)
            fresh = worklist.freshness(p.get("assessedAt"), now)
            p.update({"cropStatus": "unknown", "freshness": fresh, "stale": fresh == "stale",
                      "nextJob": None, "jobs": [], "surprise": None, "plannedCrop": None,
                      "lastAssessment": None})
            if strict:
                p["_degraded"] = True
    return parcels


async def _active_alert_rows(tenant_id: str, *, strict: bool = False) -> list[dict]:
    """Active disease Alert rows of the tenant (unfiltered by parcel), each with its Alert id."""
    settings = get_settings()
    client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
    try:
        entities = await _query_paged(client, type="Alert", options="keyValues")
    except Exception as e:
        logger.warning("active_disease_risks Orion query failed: %s", e)
        if strict:
            raise
        entities = []
    finally:
        await client.close()

    risks = []
    for e in entities:
        if e.get("category") != "disease":
            continue

        status = e.get("status")
        if status and status != "active":
            continue

        parcel = ""
        ref = e.get("refEntity")
        if isinstance(ref, dict):
            parcel = str(ref.get("object", "")).replace("urn:ngsi-ld:AgriParcel:", "")
        elif isinstance(ref, str):
            parcel = ref.replace("urn:ngsi-ld:AgriParcel:", "")

        eval_data = e.get("evaluationData") or {}
        if isinstance(eval_data, dict) and "value" in eval_data:
            eval_data = eval_data["value"]
        if not isinstance(eval_data, dict):
            eval_data = {}

        confidence = e.get("confidence", "medium")
        if isinstance(confidence, (int, float)):
            confidence = "high" if confidence >= 0.9 else ("medium" if confidence >= 0.7 else "low")

        # `conditions` es un string en los modelos epidemiológicos, pero un
        # árbol de condiciones (list/dict) en los presets threshold. Coercer a
        # texto legible: si es árbol, usar los `factors` humanizables.
        conditions = eval_data.get("conditions", "")
        if isinstance(conditions, (list, dict)):
            factors = eval_data.get("factors")
            conditions = "; ".join(str(f) for f in factors) if isinstance(factors, list) else ""

        risks.append({
            "disease": eval_data.get("disease") or str(e.get("alertType") or "unknown"),
            "crop": eval_data.get("crop", ""),
            "risk_level": str(e.get("severity") or "LOW").upper(),
            "conditions": conditions if isinstance(conditions, str) else "",
            "lwd_method": eval_data.get("lwd_method", ""),
            "confidence": confidence,
            "source_model": eval_data.get("source_model", ""),
            "recommended_action": eval_data.get("recommended_action", ""),
            "parcelId": parcel,
            "id": e.get("id"),
        })

    return risks


@router.get("/diseases/active")
async def active_disease_risks(
    request: Request,
    parcelId: str = "",
):
    """Return active disease risks from Orion-LD.

    Disease risks are published by the risk module as Alert entities with
    category = disease. The disease metadata (code, crop, conditions, model,
    action) lives in evaluationData. The legacy DiseaseRiskAssessment type is
    no longer written.

    Optionally filter by parcelId (refEntity relationship).
    """
    tenant_id = getattr(request.state, "tenant_id", "")
    risks = await _active_alert_rows(tenant_id)
    if parcelId:
        risks = [r for r in risks if r["parcelId"] == parcelId]
    return {"risks": risks}
