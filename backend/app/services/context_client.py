"""
Context Client — External service integration with caching and circuit breaker.

Connects to:
1. TimescaleDB (weather_observations) — for current weather data
2. BioOrchestrator (Neo4j via REST) — for phenology parameters (D1, D2, Kc, MDS_ref)
   Endpoint: GET /api/graph/phenology-params?species=...&stage=...

Design:
- TTLCache for phenology params (1h) — species data changes very slowly
- Circuit breaker: if bioorchestrator fails, return hardcoded defaults and log warning
- Weather data queried directly from TimescaleDB (weather-worker has no REST API)
"""

from __future__ import annotations

import logging
import math
import re
from datetime import date
from dataclasses import dataclass
from typing import Any

import httpx
from cachetools import TTLCache

from app.config import get_settings
from app.engines.root_zone import parse_horizons
from app.services import eo_reader
from nkz_platform_sdk.crop_timeline import fetch_crop_timeline
from nkz_platform_sdk.orion import OrionClient
from app.schemas import (
    PhenologyAlternative,
    PhenologyParams,
    WaterStressReference,
    PhenologyProvenance,
    StageTable,
)

logger = logging.getLogger(__name__)


# ── Phenology cache ──────────────────────────────────────────────────────────
# Key: (species, stage), Value: PhenologyParams
_phenology_cache: TTLCache[tuple[str, str], PhenologyParams] = TTLCache(
    maxsize=128,
    ttl=get_settings().phenology_cache_ttl,
)



# Cache for StageTable results: key is the species alone (the plain request), or
# (species, rounded lat, rounded lon, regime) for the site-aware cereal request.
_stages_cache: TTLCache[Any, StageTable] = TTLCache(
    maxsize=256,
    ttl=get_settings().phenology_cache_ttl,
)
# bioorch's Kc curves; a failed request is not kept.
_kc_curve_cache: TTLCache[Any, dict] = TTLCache(maxsize=512, ttl=3600)

_POINT_DECIMALS = 2  # ~1 km: enough for a province-level calendar, and the cache key


# ── Default phenology parameters (fallback) ──────────────────────────────────
# Conservative defaults for generic crop when bioorchestrator unavailable.
_DEFAULT_PARAMS = PhenologyParams(
    kc=0.85,      # Mid-season generic crop coefficient (FAO-56)
    mds_ref=150.0,  # µm — typical olive in vegetative
    species="generic",
    stage="vegetative",
    is_default=True,
)


# Generic FAO-style maize-like fallback (GDD base 10°C). Used when BioOrch
# has no stage table for the species. Honest, coarse default.
_DEFAULT_STAGE_TABLE = StageTable(
    stages={
        "emergence": (0.0, 90.0),
        "vegetative": (90.0, 520.0),
        "flowering": (520.0, 1100.0),
        "maturity": (1100.0, 1600.0),
    },
    base_temp=10.0,
    upper_cutoff=30.0,
    gdd_method="simple_avg_capped",
)


def _stage_bbch(stages: list[dict]) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for s in stages:
        lo, hi = s.get("bbchFrom"), s.get("bbchTo")
        if isinstance(lo, int) and isinstance(hi, int) and not isinstance(lo, bool) and not isinstance(hi, bool):
            out[s["stage"]] = (lo, hi)
    return out


def _dict_or_none(value: Any) -> dict | None:
    return value if isinstance(value, dict) else None


async def get_phenology_stages(
    species: str,
    *,
    lat: float | None = None,
    lon: float | None = None,
    irrigation: str | None = None,
) -> StageTable:
    """Full {stage: (gdd_min, gdd_max)} table from BioOrch; default on miss.

    Calls GET /api/graph/phenology-stages?species=... (Task 0), adding the
    parcel point (rounded) and ``irrigation`` (rainfed|irrigated) when known:
    the cereal calendar is regional. Falls back to _DEFAULT_STAGE_TABLE when
    bioorchestrator_url is not configured, the service is unreachable/errors,
    or the response has no stages — never raises (fail-safe).
    """
    rlat = round(float(lat), _POINT_DECIMALS) if lat is not None and lon is not None else None
    rlon = round(float(lon), _POINT_DECIMALS) if lat is not None and lon is not None else None
    regime = irrigation if irrigation in ("rainfed", "irrigated") else None
    key: Any = species if (rlat is None and regime is None) else (species, rlat, rlon, regime)
    cached = _stages_cache.get(key)
    if cached is not None:
        return cached
    settings = get_settings()
    if not settings.bioorchestrator_url:
        _stages_cache[key] = _DEFAULT_STAGE_TABLE
        return _DEFAULT_STAGE_TABLE
    url = f"{settings.bioorchestrator_url}/api/graph/phenology-stages"
    params: dict[str, str] = {"species": species}
    if rlat is not None:
        params["lat"], params["lon"] = str(rlat), str(rlon)
    if regime is not None:
        params["irrigation"] = regime
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, params=params)
            if resp.status_code == 200:
                body = resp.json()
                stages = body.get("stages") or []
                table = {
                    s["stage"]: (float(s["gddMin"]), float(s["gddMax"]))
                    for s in stages
                    if s.get("gddMin") is not None and s.get("gddMax") is not None
                }
                if not table:
                    _stages_cache[key] = _DEFAULT_STAGE_TABLE
                    return _DEFAULT_STAGE_TABLE
                base_temp = None
                for s in stages:
                    bt = s.get("baseTemp")
                    if bt is not None:
                        base_temp = float(bt)
                        break
                cutoff = body.get("upperCutoff")
                sources = body.get("sources")
                result = StageTable(
                    stages=table,
                    base_temp=base_temp if base_temp is not None else _DEFAULT_STAGE_TABLE.base_temp,
                    upper_cutoff=float(cutoff) if isinstance(cutoff, (int, float)) and not isinstance(cutoff, bool)
                    else _DEFAULT_STAGE_TABLE.upper_cutoff,
                    gdd_method=body.get("gddMethod") or _DEFAULT_STAGE_TABLE.gdd_method,
                    stage_bbch={n: r for n, r in _stage_bbch(stages).items() if n in table},
                    model=_dict_or_none(body.get("model")),
                    calibration=_dict_or_none(body.get("calibration")),
                    validation=_dict_or_none(body.get("validation")),
                    sources=[x for x in sources if isinstance(x, dict)] if isinstance(sources, list) else None,
                    origin=body.get("origin") if isinstance(body.get("origin"), str) else None,
                )
                _stages_cache[key] = result
                return result
    except Exception as exc:  # noqa: BLE001 — fail-safe to default
        logger.warning("get_phenology_stages failed for %s — default table: %s", species, exc)
    _stages_cache[key] = _DEFAULT_STAGE_TABLE
    return _DEFAULT_STAGE_TABLE


def _parse_water_stress_reference(raw: Any, species: str) -> WaterStressReference | None:
    """Parse bioorch's reference; absent or malformed gives None (one warning, never raises)."""
    if raw is None:
        return None
    try:
        return WaterStressReference.model_validate(raw)
    except Exception as exc:  # noqa: BLE001 — a bad reference must not break the params
        logger.warning(
            "water_stress_reference from bioorchestrator ignored (malformed): species=%s error=%s",
            species, str(exc).splitlines()[0] if str(exc) else type(exc).__name__,
        )
        return None


async def get_kc_curve(
    species: str, sowing: date | None, *, lat: float | None = None, lon: float | None = None,
    irrigation: str | None = None,
) -> dict | None:
    """bioorch's answer for the crop's Kc curve; None when it cannot be read (never a default)."""
    settings = get_settings()
    if not settings.bioorchestrator_url:
        return None
    params: dict[str, str] = {"species": species}
    if sowing is not None:
        params["sowing"] = sowing.isoformat()
    if lat is not None and lon is not None:
        params["lat"], params["lon"] = str(round(float(lat), _POINT_DECIMALS)), str(round(float(lon), _POINT_DECIMALS))
    if irrigation in ("rainfed", "irrigated"):
        params["irrigation"] = irrigation
    key = tuple(sorted(params.items()))
    cached = _kc_curve_cache.get(key)
    if cached is not None:
        return cached
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{settings.bioorchestrator_url}/api/graph/crop-coefficient-curve", params=params)
        if resp.status_code != 200:
            logger.warning("get_kc_curve: HTTP %d for %s", resp.status_code, species)
            return None
        body = resp.json()
    except Exception as exc:  # noqa: BLE001 — unreadable, and said so
        logger.warning("get_kc_curve failed for %s: %s", species, exc)
        return None
    if not isinstance(body, dict):
        return None
    _kc_curve_cache[key] = body
    return body


async def get_phenology_params(
    species: str = "generic",
    stage: str | None = None,
    cultivar: str | None = None,
    management: str | None = None,
    gdd: float | None = None,
) -> PhenologyParams:
    """Fetch phenology-dependent parameters from BioOrchestrator.

    Returns hardcoded defaults if:
    - BioOrchestrator is unreachable (circuit breaker)
    - Requested species/stage is not in the graph
    - HTTP error or timeout

    Args:
        species: Crop species name or AGROVOC URI.
        stage: Phenological stage identifier; None lets bioorch pick it from gdd.
        cultivar: Optional cultivar for context-aware matching.
        management: Optional irrigation strategy for context-aware matching.

    Returns:
        PhenologyParams with provenance when available,
        is_default=True when using fallback values.
    """
    cache_key = (species, stage or "", cultivar or "", management or "", str(gdd or ""))
    cached = _phenology_cache.get(cache_key)
    if cached is not None:
        return cached

    settings = get_settings()
    if not settings.bioorchestrator_url:
        logger.warning("BIOORCHESTRATOR_URL not configured — using defaults")
        return _DEFAULT_PARAMS

    url = f"{settings.bioorchestrator_url}/api/graph/phenology-params"
    params: dict[str, str] = {"species": species}
    if stage:
        params["stage"] = stage
    if cultivar:
        params["cultivar"] = cultivar
    if management:
        params["management"] = management
    if gdd is not None:
        params["gdd"] = str(gdd)

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, params=params)
            if resp.status_code == 200:
                data = resp.json()
                prov = data.get("provenance", {})
                alts = [
                    PhenologyAlternative(
                        kc=a.get("kc"),
                        source_short=a.get("sourceShort"),
                        source_doi=a.get("sourceDoi"),
                        conditions=a.get("conditions"),
                    )
                    for a in (data.get("alternatives") or [])
                ]
                water_ref = _parse_water_stress_reference(
                    data.get("water_stress_reference"), data.get("species", species)
                )
                params = PhenologyParams(
                    kc=data.get("kc", _DEFAULT_PARAMS.kc),
                    mds_ref=data.get("mds_ref", _DEFAULT_PARAMS.mds_ref),
                    species=data.get("species", species),
                    stage=data.get("stage") or stage or _DEFAULT_PARAMS.stage,
                    is_default=data.get("is_default", False),
                    scientific_name=data.get("scientific_name"),
                    stage_description=data.get("stage_description"),
                    kc_confidence_interval=data.get("kc_confidence_interval"),
                    mds_ref_confidence_interval=data.get("mds_ref_confidence_interval"),
                    cultivar=data.get("cultivar"),
                    management=data.get("management"),
                    climate_zone=data.get("climate_zone"),
                    match_level=data.get("match_level"),
                    stage_gdd_min=data.get("stage_gdd_min"),
                    stage_gdd_max=data.get("stage_gdd_max"),
                    stage_base_temp=data.get("stage_base_temp"),
                    water_stress_reference=water_ref,
                    provenance=PhenologyProvenance(
                        doi=prov.get("doi"),
                        short=prov.get("short"),
                        author=prov.get("author"),
                        year=prov.get("year"),
                        institution=prov.get("institution"),
                        method=prov.get("method"),
                        conditions=prov.get("conditions"),
                    ) if prov else None,
                    alternatives=alts,
                )
                _phenology_cache[cache_key] = params
                logger.info(
                    "Phenology params for %s/%s from bioorchestrator (match=%s, source=%s)",
                    species, stage, data.get("match_level"), prov.get("short"),
                )
                return params

            if resp.status_code == 404:
                logger.info(
                    "No phenology data for %s/%s (404) — using defaults", species, stage
                )
            else:
                logger.warning(
                    "BioOrchestrator returned %d for %s/%s — using defaults",
                    resp.status_code, species, stage,
                )

    except httpx.TimeoutException:
        logger.warning("BioOrchestrator timeout for %s/%s — using defaults", species, stage)
    except httpx.ConnectError:
        logger.warning("BioOrchestrator unreachable — using defaults")
    except Exception as exc:
        logger.error("Unexpected error from bioorchestrator: %s", exc)

    # Cache the default too, to avoid hammering a failing service
    _phenology_cache[cache_key] = _DEFAULT_PARAMS
    return _DEFAULT_PARAMS


class CropUnavailable(Exception):
    """The parcel's crop or crop cycle could not be read (not the same as having none)."""


# ── Current crop (the crop timeline's current cycle) ───────────────────────
class CropNotAssessed(Exception):
    """The crop timeline answered, and there is no crop growing to assess; ``reason`` says why."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class CurrentCrop:
    """The crop an assessment is about: species (EPPO), variety and season start, from one cycle."""

    species: str
    variety: str | None
    season_start: str | None
    lifecycle: str | None


# A start that is a fact; a planned start is not a sowing (same set as bioorch's in-season rule).
_SOWN = ("actual", "declared")


def _cycle_lifecycle(cycle: dict) -> str | None:
    """The cycle's own lifecycle when declared; the species table's only when the cycle's is unknown."""
    own = cycle.get("lifecycle")
    return own if own in ("annual", "perennial") else cycle.get("species_lifecycle") or own


# An EPPO code: what a catalogue crop must carry to be assessed (its name alone is not a species).
_EPPO = re.compile(r"^[A-Z0-9]{5,6}$")


def _variety(cycle: dict) -> str | None:
    v = cycle.get("variety")
    return v.strip() if isinstance(v, str) and v.strip() else None


async def read_current_crop(parcel_id: str, tenant_id: str) -> CurrentCrop:
    """The parcel's crop to assess, from ONE read of its crop timeline (SDK ``fetch_crop_timeline``).

    The same order as bioorch's ``resolve_sown_crop``: a fallow or unidentified current cycle,
    or one whose start is only planned, is not assessed; with no current cycle, a pending plan
    is ``not_sown``. After a harvest the parcel stops only if the crop is known to be annual;
    a perennial or unknown one is assessed as before, with no season in progress.

    Raises:
        CropUnavailable: the timeline could not be read (never the same as no crop).
        CropNotAssessed: there is no crop to assess; ``reason`` is a stable code.
    """
    settings = get_settings()
    urn = parcel_id if parcel_id.startswith("urn:") else f"urn:ngsi-ld:AgriParcel:{parcel_id}"
    try:
        timeline = await fetch_crop_timeline(
            tenant_id, urn, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context,
        )
    except Exception as e:
        logger.warning("crop cycle unreadable tenant=%s parcel=%s: %r", tenant_id, urn, e)
        raise CropUnavailable(f"crop cycle of {urn}: {e!r}") from e
    if not isinstance(timeline, dict):
        raise CropUnavailable(f"crop cycle of {urn}: no answer")

    current = timeline.get("current")
    if isinstance(current, dict):
        kind = current.get("kind")
        if kind == "fallow":
            raise CropNotAssessed("fallow")
        if kind == "unidentified" or not current.get("species"):
            raise CropNotAssessed("crop_unidentified")
        if (current.get("start") or {}).get("provenance") not in _SOWN:
            raise CropNotAssessed("not_sown")
        return CurrentCrop(
            species=str(current["species"]),
            variety=_variety(current),
            season_start=(timeline.get("accumulation") or {}).get("start"),
            lifecycle=_cycle_lifecycle(current),
        )
    if timeline.get("pending"):
        raise CropNotAssessed("not_sown")
    previous = timeline.get("previous")
    if isinstance(previous, dict) and previous.get("species"):
        if previous.get("kind") == "fallow":
            raise CropNotAssessed("no_committed_crop")
        if previous.get("kind") not in (None, "crop") or (
                previous.get("crop") and not _EPPO.match(str(previous["species"]))):
            raise CropNotAssessed("crop_unidentified")
        if _cycle_lifecycle(previous) == "annual":
            raise CropNotAssessed("season_ended")
        return CurrentCrop(
            species=str(previous["species"]), variety=_variety(previous),
            season_start=None, lifecycle=_cycle_lifecycle(previous),
        )
    raise CropNotAssessed("no_committed_crop")


def clear_phenology_cache() -> None:
    """Clear the phenology cache (useful for testing)."""
    _phenology_cache.clear()


# ── Soil Properties Client ──────────────────────────────────────────────────

_soil_cache: TTLCache[str, dict] = TTLCache(maxsize=128, ttl=3600)
_coord_cache: TTLCache[str, tuple[float, float]] = TTLCache(maxsize=256, ttl=86400)

_DEFAULT_SOIL_DICT = {
    "sand_pct": 40, "clay_pct": 20, "silt_pct": 40,
    "organic_carbon_pct": 1.0, "field_capacity": 0.27,
    "wilting_point": 0.12, "ksat_mm_h": 13.0,
    "scs_hydrologic_group": "B", "usda_texture_class": "loam",
    "source": "default_modeled", "has_data": False,
}


def _soil_num(value: Any, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _finite_num(value: Any) -> float | None:
    """A finite float from a plain number or numeric string; None for anything else."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _hydraulics_from_soil(fc_raw: Any, wp_raw: Any) -> bool:
    """True only when field capacity and wilting point both came from Soil (fc > wp)."""
    fc, wp = _finite_num(fc_raw), _finite_num(wp_raw)
    return fc is not None and wp is not None and fc > wp


def _summary_data_source(data: dict[str, Any], horizon: dict[str, Any]) -> str:
    raw = data.get("dataSource")
    if isinstance(raw, dict):
        val = raw.get("value")
        if val:
            return str(val)
    elif isinstance(raw, str) and raw.strip():
        return raw.strip()
    src = horizon.get("source")
    if src:
        return str(src)
    return "soilgrids"


async def _resolve_parcel_coords(parcel_id: str, tenant_id: str) -> tuple[float, float] | None:
    """Resolve parcel centroid coordinates from Orion-LD AgriParcel."""
    cache_key = f"{tenant_id}:{parcel_id}"
    cached = _coord_cache.get(cache_key)
    if cached:
        return cached

    settings = get_settings()
    orion_client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
    try:
        data = await orion_client.get_entity(
            f"urn:ngsi-ld:AgriParcel:{parcel_id}",
            options="keyValues",
        )
        loc = data.get("location")
        if isinstance(loc, dict) and loc.get("type") == "Point":
            coords = loc["coordinates"]
            result = (coords[1], coords[0])  # lat, lon
            _coord_cache[cache_key] = result
            return result
        elif isinstance(loc, dict) and loc.get("type") == "Polygon":
            ring = loc.get("coordinates", [[[]]])[0]
            if ring:
                lats = [p[1] for p in ring]
                lons = [p[0] for p in ring]
                result = (sum(lats) / len(lats), sum(lons) / len(lons))
                _coord_cache[cache_key] = result
                return result
    except Exception as exc:
        logger.warning("_resolve_parcel_coords: failed for parcel %s: %s", parcel_id, exc)
    finally:
        await orion_client.close()
    return None


async def _resolve_parcel_geometry(parcel_id: str, tenant_id: str) -> dict | None:
    """Resolve a parcel's raw GeoJSON geometry (Polygon/Point) from Orion-LD.

    Used as the whole-parcel fallback zone geometry for zonal synthesis.
    Returns ``None`` on any failure (caller degrades to parcel-level mode).
    """
    settings = get_settings()
    orion_client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
    try:
        data = await orion_client.get_entity(
            f"urn:ngsi-ld:AgriParcel:{parcel_id}",
            options="keyValues",
        )
        loc = data.get("location")
        if isinstance(loc, dict):
            if loc.get("type") == "GeoProperty":
                loc = loc.get("value")
            if isinstance(loc, dict) and loc.get("type") in ("Polygon", "MultiPolygon", "Point"):
                return loc
    except Exception as exc:
        logger.warning("_resolve_parcel_geometry: failed for parcel %s: %s", parcel_id, exc)
    finally:
        await orion_client.close()
    return None


async def get_soil_properties(parcel_id: str, tenant_id: str = "") -> "SoilProperties":
    """Fetch soil physical properties for a parcel.

    Resolution chain:
    1. Try GET /v1/soil/parcel/{id}/summary (pre-ingested AgriSoilExtended)
    2. Fallback: resolve coords -> GET /v1/soil/point/texture?lat=X&lon=Y
    3. If all fail: return default loam values

    Results cached with 1h TTL.
    """
    from app.schemas import SoilProperties

    cache_key = f"{tenant_id}:{parcel_id}"
    cached = _soil_cache.get(cache_key)
    if cached:
        return SoilProperties(**cached)

    settings = get_settings()
    soil_url = settings.soil_module_url

    soil_data = None

    # Attempt 1: parcel/summary endpoint
    try:
        from app.services.soil_headers import soil_module_headers

        async with httpx.AsyncClient(timeout=10.0) as client:
            headers = soil_module_headers(tenant_id) if tenant_id else {}
            resp = await client.get(
                f"{soil_url}/v1/soil/parcel/{parcel_id}/summary",
                headers=headers,
            )
            if resp.status_code == 200:
                data = resp.json()
                horizons_raw = data.get("horizons")
                if isinstance(horizons_raw, dict):
                    horizons = horizons_raw.get("value", [])
                elif isinstance(horizons_raw, list):
                    horizons = horizons_raw
                else:
                    horizons = []
                if horizons:
                    h = horizons[0]
                    soil_data = {
                        "sand_pct": _soil_num(h.get("sand"), 40),
                        "clay_pct": _soil_num(h.get("clay"), 20),
                        "silt_pct": _soil_num(h.get("silt"), 40),
                        "organic_carbon_pct": _soil_num(h.get("organicCarbon"), 1.0),
                        "field_capacity": _soil_num(h.get("fieldCapacity"), 0.27),
                        "wilting_point": _soil_num(h.get("wiltingPoint"), 0.12),
                        "ksat_mm_h": _soil_num(
                            h.get("ksatSaturated") or h.get("saturatedHydraulicConductivity"),
                            13.0,
                        ),
                        "scs_hydrologic_group": h.get("hydrologicGroup") or "B",
                        "usda_texture_class": h.get("usdaTextureClass") or "loam",
                        "ph": h.get("ph"),
                        "source": _summary_data_source(data, h),
                        "has_data": True,
                        "hydraulics_from_soil": _hydraulics_from_soil(
                            h.get("fieldCapacity"), h.get("wiltingPoint")
                        ),
                        "horizons": parse_horizons(horizons),
                    }
    except Exception:
        pass

    # Attempt 2: point/texture fallback with parcel coords
    if soil_data is None:
        coords = await _resolve_parcel_coords(parcel_id, tenant_id)
        if coords:
            lat, lon = coords
            try:
                from app.services.soil_headers import soil_module_headers

                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.get(
                        f"{soil_url}/v1/soil/point/texture",
                        params={"lat": lat, "lon": lon, "depth": "0-60"},
                        headers=soil_module_headers(tenant_id) if tenant_id else {},
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        tex = data.get("texture", {})
                        hyd = data.get("hydraulic", {})
                        soil_data = {
                            "sand_pct": _soil_num(tex.get("sand"), 40),
                            "clay_pct": _soil_num(tex.get("clay"), 20),
                            "silt_pct": _soil_num(tex.get("silt"), 40),
                            "organic_carbon_pct": _soil_num(tex.get("organicCarbon"), 1.0),
                            "field_capacity": _soil_num(hyd.get("fieldCapacity"), 0.27),
                            "wilting_point": _soil_num(hyd.get("wiltingPoint"), 0.12),
                            "ksat_mm_h": _soil_num(hyd.get("saturatedHydraulicConductivity"), 13.0),
                            "scs_hydrologic_group": hyd.get("hydrologicGroup") or "B",
                            "usda_texture_class": tex.get("usdaTextureClass") or "loam",
                            "source": (data.get("source") or {}).get("provider") or "soilgrids",
                            "has_data": True,
                            "hydraulics_from_soil": _hydraulics_from_soil(
                                hyd.get("fieldCapacity"), hyd.get("wiltingPoint")
                            ),
                        }
            except Exception:
                pass

    # Default fallback
    if soil_data is None:
        soil_data = dict(_DEFAULT_SOIL_DICT)
        logger.warning("No soil data for parcel %s — using default loam", parcel_id)
    else:
        logger.info(
            "Soil data for parcel %s from %s: %s, FC=%.2f WP=%.2f ksat=%.1f",
            parcel_id, soil_data["source"], soil_data["usda_texture_class"],
            soil_data["field_capacity"], soil_data["wilting_point"], soil_data["ksat_mm_h"],
        )

    _soil_cache[cache_key] = soil_data
    return SoilProperties(**soil_data)


# ── F4: Crop Context from BioOrchestrator ────────────────────────────────────

_crop_context_cache: TTLCache[str, "CropContext"] = TTLCache(maxsize=128, ttl=3600)


async def get_crop_context(
    parcel_id: str,
    tenant_id: str = "",
    gdd: float | None = None,
):
    """Fetch full crop context from BioOrchestrator.

    Calls GET /api/graph/agriculture/crop-context?parcel_id=X.
    Returns None if BioOrchestrator unreachable (circuit breaker).
    Uses TTLCache with 1h TTL.
    """
    from app.schemas import CropContext

    cache_key = f"{tenant_id}:{parcel_id}:{gdd or 0}"
    cached = _crop_context_cache.get(cache_key)
    if cached is not None:
        return cached

    settings = get_settings()
    if not settings.bioorchestrator_url:
        logger.warning("BIOORCHESTRATOR_URL not configured — crop context unavailable")
        return None

    url = f"{settings.bioorchestrator_url}/api/graph/agriculture/crop-context"
    params: dict = {"parcel_id": parcel_id}
    if gdd is not None:
        params["gdd"] = str(gdd)

    headers: dict[str, str] = {}
    if tenant_id:
        headers = {"X-Tenant-ID": tenant_id, "X-User-ID": "crop-health-worker"}
        if settings.internal_service_secret:
            headers["X-Internal-Service-Secret"] = settings.internal_service_secret

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, params=params, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                ctx = CropContext(**data)
                _crop_context_cache[cache_key] = ctx
                logger.info(
                    "Crop context for parcel %s: species=%s variety=%s match=%s",
                    parcel_id,
                    (data.get("crop") or {}).get("eppo"),
                    (data.get("variety") or {}).get("name"),
                    data.get("match_level"),
                )
                return ctx
            elif resp.status_code == 404:
                logger.info("No crop context for parcel %s (404 — no crop assigned)", parcel_id)
                return None
            else:
                logger.warning("BioOrchestrator returned %d for crop-context", resp.status_code)
    except httpx.TimeoutException:
        logger.warning("BioOrchestrator timeout for crop-context")
    except httpx.ConnectError:
        logger.warning("BioOrchestrator unreachable for crop-context")
    except Exception as exc:
        logger.error("Unexpected error from bioorchestrator crop-context: %s", exc)

    return None


# ── Soil Susceptibility (Phase 2 — Compaction Risk) ───────────────────────────

_soil_susceptibility_cache: TTLCache[str, dict] = TTLCache(maxsize=128, ttl=86400)


async def get_soil_susceptibility(parcel_id: str, tenant_id: str) -> dict | None:
    """Fetch compaction susceptibility from the soil module.

    Calls GET /v1/soil/parcel/{id}/compaction-susceptibility on the
    soil module API. Result is cached for 24h (soil data is static).

    Returns:
        {
            "overall_score": float,
            "overall_class": str,
            "worst_horizon_score": float,
            "worst_horizon_class": str,
            "by_horizon": [...],
        }
        or None if soil module is unreachable or parcel has no soil data.
    """
    settings = get_settings()
    soil_url = settings.soil_module_url
    if not soil_url:
        logger.warning("SOIL_MODULE_URL not configured — compaction risk unavailable")
        return None

    cache_key = f"{tenant_id}:{parcel_id}"
    cached = _soil_susceptibility_cache.get(cache_key)
    if cached is not None:
        return cached

    url = f"{soil_url}/v1/soil/parcel/{parcel_id}/compaction-susceptibility"

    try:
        from app.services.soil_headers import soil_module_headers

        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                url,
                headers=soil_module_headers(tenant_id) if tenant_id else {},
            )
            if resp.status_code == 200:
                data = resp.json()
                overall = data.get("overall", {})
                result = {
                    "overall_score": overall.get("score"),
                    "overall_class": overall.get("class"),
                    "worst_horizon_score": overall.get("worstHorizonScore"),
                    "worst_horizon_class": overall.get("worstHorizonClass"),
                    "by_horizon": data.get("byHorizon", []),
                }
                _soil_susceptibility_cache[cache_key] = result
                logger.info(
                    "Soil susceptibility for parcel %s: score=%s class=%s",
                    parcel_id, result["overall_score"], result["overall_class"],
                )
                return result
            elif resp.status_code == 404:
                logger.info("No soil data for parcel %s (404)", parcel_id)
                return None
            else:
                logger.warning("Soil module returned %d for parcel %s", resp.status_code, parcel_id)
    except httpx.TimeoutException:
        logger.warning("Soil module timeout for parcel %s", parcel_id)
    except httpx.ConnectError:
        logger.warning("Soil module unreachable for parcel %s", parcel_id)
    except Exception as exc:
        logger.error("Unexpected error from soil module: %s", exc)

    return None


# ── Multi-year Vigor Anomaly (Phase 3 — Compaction Risk) ─────────────────────

# Growing season months for northern hemisphere (April–October inclusive)
_GROWING_SEASON_MONTHS = {4, 5, 6, 7, 8, 9, 10}


def _extract_season_year(assessed_at_str: str) -> int | None:
    """Extract the growing season year from an ISO-8601 timestamp.

    Timestamps in Apr–Oct belong to the current calendar year's season.
    Timestamps in Jan–Mar belong to the PREVIOUS calendar year's season
    (e.g., March 2025 NDVI is part of the 2024 growing season).

    Returns None if the month is outside the growing season (Nov, Dec).
    """
    try:
        from datetime import datetime as dt
        parsed = dt.fromisoformat(assessed_at_str.replace("Z", "+00:00"))
        month = parsed.month
        year = parsed.year
        if month in _GROWING_SEASON_MONTHS:
            return year
        # Jan–Mar: belongs to previous calendar year's growing season
        if month <= 3:
            return year - 1
        return None
    except (ValueError, TypeError):
        return None


async def get_multiyear_vigor_anomaly(
    parcel_id: str,
    tenant_id: str,
    seasons: int = 3,
) -> dict | None:
    """Analyze multiple growing seasons of vigor data for persistent anomalies.

    Queries Orion-LD for CropHealthAssessment entities linked to this parcel,
    groups by growing season year, computes mean vigor per season, and returns
    the average anomaly vs. the overall multi-year mean.

    Returns None if:
    - Fewer than 2 seasons of data available
    - Orion-LD unreachable
    - Parcel has no assessments

    Returns:
        {
            "avg_anomaly": float,       # -1 to +1, negative = below mean
            "seasons_analyzed": int,    # number of distinct growing seasons
            "seasonal_means": {year: float, ...},
            "overall_mean_vigor": float,
        }
    """
    settings = get_settings()

    client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
    try:
        # Query all CropHealthAssessment entities for this parcel
        entities = await client.query_entities(
            type="CropHealthAssessment",
            q=f'hasAgriParcel==\"urn:ngsi-ld:AgriParcel:{parcel_id}\"|refAgriParcel==\"urn:ngsi-ld:AgriParcel:{parcel_id}\"',
            limit=500,
            options="keyValues",
        )
        if not isinstance(entities, list) or len(entities) < 2:
            logger.info(
                "Insufficient CropHealthAssessment entities for parcel %s: %d",
                parcel_id, len(entities) if isinstance(entities, list) else 0,
            )
            return None

        # ── Group by growing season year ──
        seasonal_vigors: dict[int, list[float]] = {}
        for e in entities:
            # Handle both flat keyValues and nested NGSI-LD Property format
            raw_at = e.get("assessedAt")
            if isinstance(raw_at, dict):
                assessed_at = raw_at.get("value")
            else:
                assessed_at = raw_at

            raw_vigor = e.get("vigorIndex")
            if isinstance(raw_vigor, dict):
                vigor = raw_vigor.get("value")
            else:
                vigor = raw_vigor

            if assessed_at is None or vigor is None:
                continue

            season_year = _extract_season_year(str(assessed_at))
            if season_year is None:
                continue

            try:
                vigor_val = float(vigor)
                if 0.0 <= vigor_val <= 1.0:
                    seasonal_vigors.setdefault(season_year, []).append(vigor_val)
            except (ValueError, TypeError):
                continue

        # Need at least 2 seasons per Phase 2 engine contract
        if len(seasonal_vigors) < 2:
            logger.info(
                "Only %d growing season(s) found for parcel %s (need ≥2)",
                len(seasonal_vigors), parcel_id,
            )
            return None

        # Only keep the most recent N seasons
        sorted_years = sorted(seasonal_vigors.keys(), reverse=True)[:seasons]
        seasonal_vigors = {y: seasonal_vigors[y] for y in sorted_years}

        # ── Compute per-season means ──
        seasonal_means: dict[int, float] = {}
        for year, vigors in seasonal_vigors.items():
            seasonal_means[year] = round(sum(vigors) / len(vigors), 4)

        # ── Overall mean across all seasons ──
        all_vigors = [v for vigors in seasonal_vigors.values() for v in vigors]
        overall_mean = round(sum(all_vigors) / len(all_vigors), 4) if all_vigors else 0.5

        # ── Average anomaly: mean of (season_mean - overall_mean) ──
        anomalies = [seasonal_means[y] - overall_mean for y in sorted_years]
        avg_anomaly = round(sum(anomalies) / len(anomalies), 4) if anomalies else 0.0

        seasons_count = len(seasonal_vigors)

        logger.info(
            "Multi-year vigor for parcel %s: %d seasons, mean=%.3f, anomaly=%.3f",
            parcel_id, seasons_count, overall_mean, avg_anomaly,
        )

        return {
            "avg_anomaly": avg_anomaly,
            "seasons_analyzed": seasons_count,
            "seasonal_means": seasonal_means,
            "overall_mean_vigor": overall_mean,
        }

    except httpx.TimeoutException:
        logger.warning("Orion-LD timeout for multi-year vigor query (parcel %s)", parcel_id)
    except httpx.ConnectError:
        logger.warning("Orion-LD unreachable for multi-year vigor query")
    except Exception as exc:
        logger.error("Unexpected error in multi-year vigor analysis: %s", exc)
    finally:
        await client.close()

    return None


# ── Penetrometer Ground Truth (Phase 4c — Compaction Risk) ──────────────────


async def get_penetrometer_data(
    parcel_id: str,
    tenant_id: str,
) -> dict | None:
    """Check if real penetrometer measurements exist for a parcel.

    Queries Orion-LD for soil samples linked to this parcel that have
    penetrationResistance data: legacy SoilSamplingPoint (MPa, cm, in horizons)
    and AgriSoilSample (SDM units: Pa and m, one depth per entity at the root). If found, the compaction risk
    engine can use this as ground truth instead of modeled susceptibility.

    Returns None if no penetrometer data exists. ``point_count`` counts
    readings (one per horizon), not entities; the mean mixes depths.

    Returns:
        {
            "available": True,
            "point_count": int,
            "mean_mpa": float,
            "max_mpa": float,
            "depth_range": str,
        }
    """
    settings = get_settings()

    client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
    try:
        entities = await client.query_entities(
            type="SoilSamplingPoint,AgriSoilSample",
            q=f'hasAgriParcel==\"urn:ngsi-ld:AgriParcel:{parcel_id}\"|refAgriParcel==\"urn:ngsi-ld:AgriParcel:{parcel_id}\"',
            limit=50,
            options="keyValues",
        )
        if not isinstance(entities, list):
            return None

        def _val(v):
            return v.get("value") if isinstance(v, dict) else v

        mpa_values = []
        depths = set()
        for e in entities:
            if str(e.get("type", "")).rsplit("/", 1)[-1] == "AgriSoilSample":
                # SDM units: Pa -> MPa, m -> cm (one sampled depth per entity).
                try:
                    pr = float(_val(e.get("penetrationResistance"))) / 1e6
                    df = round(float(_val(e.get("depthFrom"))) * 100)
                    dt = round(float(_val(e.get("depthTo"))) * 100)
                except (TypeError, ValueError):
                    continue
                if pr > 0:
                    mpa_values.append(pr)
                    depths.add(f"{df}-{dt}")
                continue
            # Readings live in horizons.value[]; the entity root only serves legacy
            # entities written before horizons existed. A reading without a depth
            # range is discarded (unknown beats an unplaceable figure).
            hs = e.get("horizons")
            if isinstance(hs, dict) and "value" in hs:
                hs = hs["value"]
            if isinstance(hs, dict):
                hs = [hs]
            readings = []
            if isinstance(hs, list):
                for h in hs:
                    if isinstance(h, dict) and _val(h.get("penetrationResistance")) is not None:
                        readings.append((
                            _val(h.get("penetrationResistance")), h.get("depthFrom"), h.get("depthTo"),
                        ))
            elif _val(e.get("penetrationResistance")) is not None:
                readings.append((
                    _val(e.get("penetrationResistance")), _val(e.get("depthFrom")), _val(e.get("depthTo")),
                ))
            for pr, df, dt in readings:
                if df is None or dt is None:
                    continue
                try:
                    val = float(pr)
                except (ValueError, TypeError):
                    continue
                if val > 0:
                    mpa_values.append(val)
                    depths.add(f"{df}-{dt}")

        if len(mpa_values) < 1:
            return None

        return {
            "available": True,
            "point_count": len(mpa_values),
            "mean_mpa": round(sum(mpa_values) / len(mpa_values), 2),
            "max_mpa": round(max(mpa_values), 2),
            "depth_range": ", ".join(sorted(depths)) if depths else "unknown",
        }

    except Exception:
        pass
    finally:
        await client.close()

    return None


# ── LST Climatology for TCI ───────────────────────────────────────────────

_lst_climatology_cache: TTLCache[str, dict] = TTLCache(maxsize=128, ttl=86400)


async def get_lst_climatology(
    parcel_id: str,
    tenant_id: str,
    target_month: int,
) -> dict:
    """LST climatology of a parcel for a month, from its satellite LST history.

    Returns percentiles (p05 = typical min, p95 = typical max) for TCI
    computation. Uses every Landsat or CLMS observation of the parcel with an ``lst``.

    Returns:
        dict with keys: lst_p05, lst_p95, sample_count, is_reliable, reason
    """

    cache_key = f"{tenant_id}:{parcel_id}:{target_month}"
    cached = _lst_climatology_cache.get(cache_key)
    if cached is not None:
        return cached

    settings = get_settings()
    orion_url = settings.orion_ld_url
    if not orion_url:
        return _climatology_unavailable_lst("ORION_LD_URL not configured", tenant_id=tenant_id, parcel_id=parcel_id)

    try:
        obs = await eo_reader.observations(tenant_id, parcel_id=parcel_id)
        with_lst = eo_reader.pick(obs, families=eo_reader.LST_FAMILIES, require={eo_reader.LST})
        if len(with_lst) < 3:
            return _climatology_unavailable_lst(f"Only {len(with_lst)} LST records", tenant_id=tenant_id, parcel_id=parcel_id)

        month_obs = [o for o in with_lst if _in_month_window(o.sensing_day.month, target_month)]
        if len(month_obs) < 2:
            return _climatology_unavailable_lst(
                f"Only {len(month_obs)} LST records in month {target_month}+-1", tenant_id=tenant_id, parcel_id=parcel_id)

        lst_vals = _in_range([eo_reader.number(o, eo_reader.LST) for o in month_obs], -20.0, 70.0)
        if not lst_vals or len(lst_vals) < 2:
            return _climatology_unavailable_lst("No valid LST values in window", tenant_id=tenant_id, parcel_id=parcel_id)

        result = _build_lst_climatology_result(lst_vals, [o.sensing_day for o in month_obs])
        _lst_climatology_cache[cache_key] = result
        logger.info(
            "LST climatology for %s: %d records (month %d)",
            parcel_id, len(month_obs), target_month,
        )
        return result

    except Exception as exc:
        return _climatology_unavailable_lst(f"Error: {exc}", tenant_id=tenant_id, parcel_id=parcel_id)


def _in_month_window(month: int, target_month: int) -> bool:
    """``month`` is the target month or a neighbour (December and January are neighbours)."""
    return abs(month - target_month) <= 1 or (target_month == 1 and month == 12) or (
        target_month == 12 and month == 1
    )


def _in_range(values: list, low: float, high: float) -> list[float]:
    return [v for v in values if v is not None and low <= v <= high]


def _build_lst_climatology_result(values: list[float], dates: list) -> dict:
    """Compute LST percentiles for TCI min/max."""
    sorted_vals = sorted(values)
    n = len(sorted_vals)
    p05_idx = max(0, int(n * 0.05))
    p95_idx = min(n - 1, int(n * 0.95))
    sorted_dates = sorted(dates)
    return {
        "lst_p05": round(sorted_vals[p05_idx], 2),
        "lst_p95": round(sorted_vals[p95_idx], 2),
        "sample_count": n,
        "period_start": sorted_dates[0].strftime("%Y-%m-%d"),
        "period_end": sorted_dates[-1].strftime("%Y-%m-%d"),
        "is_reliable": n >= 3,
        "reason": None,
    }


def _climatology_unavailable_lst(reason: str, *, tenant_id: str = "", parcel_id: str = "") -> dict:
    logger.warning("LST climatology unavailable tenant=%s parcel=%s: %s", tenant_id, parcel_id, reason)
    return {
        "lst_p05": None,
        "lst_p95": None,
        "sample_count": 0,
        "period_start": None,
        "period_end": None,
        "is_reliable": False,
        "reason": reason,
    }


# ── NDVI Climatology for VHI ────────────────────────────────────────────────

_ndvi_climatology_cache: TTLCache[str, dict] = TTLCache(maxsize=128, ttl=86400)


async def get_ndvi_climatology(
    parcel_id: str,
    tenant_id: str,
    target_month: int,
    eppo_code: str | None = None,
) -> dict:
    """Fetch NDVI climatology for a parcel and month.

    Same parcel, target month +-1, any crop (a satellite observation carries no
    crop; ``eppo_code`` only keys the cache). Not enough data -> unreliable.

    Returns:
        dict with keys: ndvi_p05, ndvi_p95, sample_count, filter_criteria,
        period_start, period_end, is_reliable, reason
    """

    cache_key = f"{tenant_id}:{parcel_id}:{target_month}:{eppo_code or ''}"
    cached = _ndvi_climatology_cache.get(cache_key)
    if cached is not None:
        return cached

    settings = get_settings()
    orion_url = settings.orion_ld_url
    if not orion_url:
        return _climatology_unavailable("ORION_LD_URL not configured", tenant_id=tenant_id, parcel_id=parcel_id)

    try:
        obs = await eo_reader.observations(tenant_id, parcel_id=parcel_id)
        with_ndvi = eo_reader.pick(obs, families=eo_reader.NDVI_FAMILIES, require={eo_reader.NDVI})
        if len(with_ndvi) < 3:
            return _climatology_unavailable(f"Only {len(with_ndvi)} satellite NDVI records", tenant_id=tenant_id, parcel_id=parcel_id)

        month_obs = [o for o in with_ndvi if _in_month_window(o.sensing_day.month, target_month)]
        if len(month_obs) < 2:
            return _climatology_unavailable(
                f"Only {len(month_obs)} records in month {target_month}+-1", tenant_id=tenant_id, parcel_id=parcel_id)

        # Same parcel, same months, any crop: a satellite observation carries no crop.
        ndvi_vals = _in_range([eo_reader.number(o, eo_reader.NDVI) for o in month_obs], 0.0, 1.0)
        if ndvi_vals and len(ndvi_vals) >= 2:
            result = _build_climatology_result(
                ndvi_vals, [o.sensing_day for o in month_obs],
                "parcel_specific:same_month",
            )
            _ndvi_climatology_cache[cache_key] = result
            logger.info(
                "NDVI climatology for %s: %d same-month records (month %d)",
                parcel_id, len(month_obs), target_month,
            )
            return result

        return _climatology_unavailable(
            f"No valid NDVI values in {len(month_obs)} records", tenant_id=tenant_id, parcel_id=parcel_id)

    except httpx.TimeoutException:
        return _climatology_unavailable("Orion-LD timeout", tenant_id=tenant_id, parcel_id=parcel_id)
    except httpx.ConnectError:
        return _climatology_unavailable("Orion-LD unreachable", tenant_id=tenant_id, parcel_id=parcel_id)
    except Exception as exc:
        return _climatology_unavailable(f"Unexpected error: {exc}", tenant_id=tenant_id, parcel_id=parcel_id)


def _build_climatology_result(
    values: list[float], dates: list, criteria: str
) -> dict:
    """Compute NDVI percentiles and build result dict."""
    sorted_vals = sorted(values)
    n = len(sorted_vals)
    p05_idx = max(0, int(n * 0.05))
    p95_idx = min(n - 1, int(n * 0.95))
    sorted_dates = sorted(dates)
    return {
        "ndvi_p05": round(sorted_vals[p05_idx], 4),
        "ndvi_p95": round(sorted_vals[p95_idx], 4),
        "sample_count": n,
        "filter_criteria": criteria,
        "period_start": sorted_dates[0].strftime("%Y-%m-%d"),
        "period_end": sorted_dates[-1].strftime("%Y-%m-%d"),
        "is_reliable": n >= 3,
        "reason": None,
    }


def _climatology_unavailable(reason: str, *, tenant_id: str = "", parcel_id: str = "") -> dict:
    logger.warning("NDVI climatology unavailable tenant=%s parcel=%s: %s", tenant_id, parcel_id, reason)
    return {
        "ndvi_p05": None,
        "ndvi_p95": None,
        "sample_count": 0,
        "filter_criteria": "none",
        "period_start": None,
        "period_end": None,
        "is_reliable": False,
        "reason": reason,
    }


# ── Per-zone soil and terrain wetness ────────────────────────────────────────

_ZONE_CALL_MAX = 20
_ZONE_CACHE_TTL_S = 7 * 86400
_ZONE_CALL_TIMEOUT_S = 15.0


def _zone_cache():
    """The module's Redis state, or None when it is not running."""
    try:
        from app.main import get_redis_state
        return get_redis_state()
    except Exception:  # noqa: BLE001 — cache is optional
        return None


async def _zonal_call(
    kind: str, url: str, parcel_id: str, tenant_id: str, zones: list, body_extra: dict,
    parcel_short: str | None,
) -> dict[str, dict]:
    """POST the zones that miss the cache; ``{zoneId: zone_dict}``, ``{}`` on any failure."""
    from app.services.soil_headers import soil_module_headers

    short = parcel_short or parcel_id.rsplit(":", 1)[-1]
    ordered = sorted(zones, key=lambda z: (z.zone_rank is None, z.zone_rank or 0))[:_ZONE_CALL_MAX]
    cache = _zone_cache()
    out: dict[str, dict] = {}
    misses = []
    for z in ordered:
        key = f"zone-{kind}:{tenant_id}:{short}:{z.zone_id}:{z.zone_version}"
        hit = None
        # Without a zone version there is no stable key: never read or write the cache.
        if cache is not None and z.zone_version is not None:
            try:
                hit = await cache.get_json(key)
            except Exception:  # noqa: BLE001 — a failed read is a miss
                hit = None
        if hit:
            out[z.zone_id] = hit
        else:
            misses.append(z)
    if not misses:
        return out
    payload = {
        **body_extra,
        "zones": [
            {"zoneId": z.zone_id, "zoneVersion": z.zone_version, "geometry": z.geometry}
            for z in misses
        ],
    }
    try:
        async with httpx.AsyncClient(timeout=_ZONE_CALL_TIMEOUT_S) as client:
            resp = await client.post(url, json=payload, headers=soil_module_headers(tenant_id))
        if resp.status_code != 200:
            logger.warning("zone %s: %s returned %s for %s", kind, url, resp.status_code, short)
            return out
        data = resp.json() or {}
    except Exception as exc:  # noqa: BLE001 — fail-safe: parcel values apply
        logger.warning("zone %s: request failed for %s: %s", kind, short, exc)
        return out
    versions = {z.zone_id: z.zone_version for z in misses}
    for entry in data.get("zones") or []:
        zid = entry.get("zoneId")
        if zid not in versions:
            continue
        out[zid] = entry
        if cache is not None and versions[zid] is not None and entry.get("fidelity") == "zone_specific":
            await cache.set_json(
                f"zone-{kind}:{tenant_id}:{short}:{zid}:{versions[zid]}", entry, _ZONE_CACHE_TTL_S,
            )
    return out


# Down to the 800 mm the roots reach.
ZONE_SOIL_LAYERS_CM = ((0, 30), (30, 60), (60, 100))


async def get_zone_soil(
    parcel_id: str, tenant_id: str, zones: list, parcel_short: str | None = None,
) -> dict[str, dict]:
    """Per-zone soil from the soil module, by layers; ``{}`` when unavailable.

    Each entry is the surface layer's answer plus ``horizons``: the layers that are the
    zone's own. A zone missing the answer of any layer is left out, so a failed request
    never mixes a partial profile into its water balance.
    """
    if not zones:
        return {}
    url = f"{get_settings().soil_module_url.rstrip('/')}/v1/soil/zonal"
    layers: list[dict[str, dict]] = []
    for top, bottom in ZONE_SOIL_LAYERS_CM:
        depth = f"{top}-{bottom}"
        answer = await _zonal_call(
            f"soil:{depth}", url, parcel_id, tenant_id, zones,
            {"parcel_id": parcel_id, "depth": depth}, parcel_short,
        )
        if not answer:
            return {}
        layers.append(answer)
    out = {}
    for zone_id, surface in layers[0].items():
        if any(zone_id not in layer for layer in layers):
            continue
        out[zone_id] = {**surface, "horizons": [
            {**(layer[zone_id].get("horizon") or {}), "depthFrom": top, "depthTo": bottom}
            for (top, bottom), layer in zip(ZONE_SOIL_LAYERS_CM, layers, strict=True)
            if layer[zone_id].get("fidelity") == "zone_specific"
        ]}
    return out


async def get_zone_twi(
    parcel_id: str, tenant_id: str, zones: list, parcel_short: str | None = None,
) -> dict[str, dict]:
    """Per-zone TWI stats from the hydrology module; ``{}`` when unavailable."""
    if not zones:
        return {}
    url = (
        f"{get_settings().hydrology_url.rstrip('/')}/api/v1/hydrology/parcels/"
        f"{parcel_id}/zonal-stats"
    )
    return await _zonal_call("twi", url, parcel_id, tenant_id, zones, {}, parcel_short)
