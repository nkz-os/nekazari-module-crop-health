"""
Pipeline Orchestrator — Webhook → Normalise → Enrich → Compute → Publish.

This is the core orchestration layer that wires together:
1. Redis temporal state
2. Context clients (weather, phenology)
3. Biophysical engines (CWSI, MDS, Water Balance)
4. FIWARE publisher

Architecture note: This module COMPLEMENTS the risk-worker's
water_stress_model.py. The risk-worker uses batch meteorological data
(precip-eto balance); this module adds real-time canopy-level sensing
(IR temperature → CWSI, dendrómetro → MDS) for precision agriculture.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import statistics
import time
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone

import httpx
from cachetools import TTLCache
from nkz_platform_sdk import auth as sdk_auth
from nkz_platform_sdk.crypto import generate_hmac_signature

from app.config import get_settings
from app.engines.mds_model import MDS_FETCH_HOURS, MDS_SPAN_S, calculate_mds_from_readings
from app.engines.window_coverage import window_coverage
from app.engines.soil_water_balance import SoilWaterBalanceResult
from app.engines.under_panel_stress import (
    MIN_GHI_WM2,
    PAR_PER_GHI,
    compute_water_stress,
    valid_theta_readings,
)
from app.engines.phenology_progress import derive_stage_from_gdd
from app.engines.senescence import end_of_season_reached
from app.engines.water_stress_level import CWSI_CUTS, resolve_indicator, severity_name
from app.engines.water_stress import (
    CLEAR_SKY_MIN_RS_RSO,
    cwsi_from_baseline,
    in_solar_window,
    select_baseline,
    sky_clear,
    solar_hour,
)
from app.schemas import (
    CropHealthAssessment,
    CWSIResult,
    InstantValue,
    MetricType,
    RecommendedAction,
    Severity,
    StageTable,
    ThermalStressResult,
    WaterStress,
    VHIClimatologyWindow,
    VigorResult as VigorResultSchema,
    WeatherSnapshot,
)
from app.services import context_client, eo_reader, parcel_site
from app.services.context_client import get_phenology_params
from app.services.crop_kc import UNREACHABLE, CropKc, crop_kc
from app.services.daily_balance import (
    DAY_FLOWS,
    SPINUP_DAYS,
    STATE_EXTRAS,
    advance_daily_balance,
    balance_from_state,
    balance_from_stored,
    correct_balance_state,
    day_flows,
    soil_with_overrides,
    legacy_as_state,
)
from app.services.fiware_publisher import publish_assessment
from app.services.meteo_context import resolve_meteo_context
from app.services.observation_medium import effective_medium, log_ignored, reading_allowed
from app.services.parcel_link import (
    OPEN_FIELD,
    PARCEL_PREFIX,
    UNDER_PANEL,
    owner_from_link,
    parcel_link_target,
    parcel_link_targets,
)
from app.services.redis_state import MAX_FUTURE_SKEW_S, RedisState, StoreError
from app.services.soil_profile import soil_for_root
from app.services.zonation import (
    zone_weights,
    resolve_zones,
    fetch_terrain_units,
    is_whole_parcel,
    sensors_in_zone,
    consolidate_sensor_readings,
    point_in_polygon,
    Zone,
)

logger = logging.getLogger(__name__)


# FAO-56 Table 22: Depletion fraction p by crop family
_DEPLETION_FRACTION_P: dict[str, float] = {
    "TRZAX": 0.55,  # wheat
    "HORVX": 0.55,  # barley
    "ZEAMX": 0.55,  # maize
    "OLEU": 0.65,   # olive (legacy code)
    "OLVEU": 0.65,  # olive (EPPO)
    "VITIS": 0.45,  # vine
    "ORYSA": 0.20,  # rice
    "SOLTU": 0.30,  # potato
    "ALLCE": 0.30,  # onion
    "LYPES": 0.35,  # tomato
    "MABSD": 0.50,  # apple
    "PRUND": 0.50,  # almond
    "CITSI": 0.50,  # citrus
}

# The day's sensor CWSI (spec §9b): every valid in-window result is kept per parcel
# (and zone) for the local solar day, and the day's value is their median, so a later
# webhook without a leaf reading keeps the day's level. Nothing carries to the next day.
_CWSI_DAY_TTL_S = 36 * 3600
# ASSUMPTION: at most 288 stored results per day (one every 5 min) bound the Redis value.
_CWSI_DAY_MAX_RESULTS = 288


def _cwsi_day_key(tenant_id: str, parcel_id: str, zone_id: str | None, day: date) -> str:
    return f"cwsi_day:{tenant_id}:{parcel_id}:{zone_id or 'parcel'}:{day.isoformat()}"


async def _local_solar_day(tenant_id: str, parcel_id: str, now: datetime) -> date:
    """Local solar date at ``now`` (UTC + longitude / 15 h, coordinates cached in-process)."""
    coords = await context_client._resolve_parcel_coords(parcel_id, tenant_id)
    if coords:
        return (now.astimezone(timezone.utc) + timedelta(hours=float(coords[1]) / 15.0)).date()
    # ASSUMPTION: without the parcel longitude the UTC date stands in for the solar date
    # (they differ only within |lon|/15 h of midnight, far from the noon CWSI window).
    return now.astimezone(timezone.utc).date()


def _median_cwsi(results: list[CWSIResult]) -> CWSIResult:
    """The day's CWSI: median value; the other fields are those of the upper-median result."""
    ordered = sorted(results, key=lambda r: r.cwsi)
    rep = ordered[len(ordered) // 2]
    return rep.model_copy(update={"cwsi": round(statistics.median(r.cwsi for r in ordered), 4)})


async def _day_cwsi(
    day_store, tenant_id: str, parcel_id: str, zone_id: str | None, now: datetime,
    current: CWSIResult | None,
) -> CWSIResult | None:
    """Store ``current`` (when given) and return the median of the day's stored results.

    Any store failure degrades to ``current`` with a warning: the call never raises.
    """
    if day_store is None or not callable(getattr(day_store, "get_json", None)):
        return current
    try:
        day = await _local_solar_day(tenant_id, parcel_id, now)
        key = _cwsi_day_key(tenant_id, parcel_id, zone_id, day)
        stored = await day_store.get_json(key)
        entries = list((stored or {}).get("results") or [])
        if current is not None:
            entries.append({"ts": now.timestamp(), "result": current.model_dump()})
            entries = entries[-_CWSI_DAY_MAX_RESULTS:]
            await day_store.set_json(key, {"results": entries}, _CWSI_DAY_TTL_S)
    except Exception as exc:  # noqa: BLE001 -- fail-safe: the current result still counts
        logger.warning(
            "CWSI day store unavailable tenant=%s parcel=%s zone=%s: %s", tenant_id, parcel_id, zone_id, exc,
        )
        return current
    parsed: list[CWSIResult] = []
    for entry in entries:
        try:
            parsed.append(CWSIResult.model_validate(entry["result"]))
        except Exception as exc:  # noqa: BLE001 -- one bad entry must not drop the day
            logger.warning("CWSI day store: malformed entry skipped key=%s: %s", key, exc)
    if not parsed:
        return current
    return _median_cwsi(parsed)


async def _ir_cwsi_from_baseline(
    readings, *, weather, phenology, stage, cultivar, tenant_id, parcel_id, now,
):
    """CWSI from IR readings and the published baseline; None (with a logged reason) when
    any input is missing or outside the baseline's validity. Never raises."""
    species = getattr(phenology, "species", None)
    try:
        return await _ir_cwsi_unguarded(
            readings, weather=weather, phenology=phenology, stage=stage, cultivar=cultivar,
            tenant_id=tenant_id, parcel_id=parcel_id, now=now,
        )
    except (ValueError, TypeError, AttributeError, ArithmeticError) as exc:
        logger.warning(
            "CWSI skipped: unusable inputs (%s) parcel=%s species=%s", exc, parcel_id, species,
        )
        return None


async def _ir_cwsi_unguarded(
    readings, *, weather, phenology, stage, cultivar, tenant_id, parcel_id, now,
):
    ref = getattr(phenology, "water_stress_reference", None)
    species = getattr(phenology, "species", None)
    if ref is None:
        logger.info(
            "CWSI skipped: no published baseline tenant=%s parcel=%s species=%s stage=%s",
            tenant_id, parcel_id, species, stage,
        )
        return None
    coords = await context_client._resolve_parcel_coords(parcel_id, tenant_id)
    if not coords:
        logger.info(
            "CWSI skipped: parcel longitude unavailable tenant=%s parcel=%s", tenant_id, parcel_id,
        )
        return None
    lon = coords[1]  # (lat, lon)
    now_h = solar_hour(now.timestamp(), lon)
    lat = coords[0]
    base = select_baseline(ref, stage, cultivar, now_h, lat, now.timestamp())
    if base is None:
        logger.info(
            "CWSI skipped: no published baseline valid now (outside window or latitude unusable) tenant=%s parcel=%s species=%s stage=%s",
            tenant_id, parcel_id, species, stage,
        )
        return None
    # ASSUMPTION: same plausible range as air temperature
    lo, hi = _AIR_TEMP_RANGE_C
    in_window = [
        r for r in readings
        if math.isfinite(r.value) and lo <= r.value <= hi
        and in_solar_window(base, solar_hour(r.ts, lon), lat, r.ts)
    ]
    if not in_window:
        logger.info(
            "CWSI skipped: no valid IR reading inside the baseline solar window tenant=%s parcel=%s baseline=%s",
            tenant_id, parcel_id, base.id,
        )
        return None
    reading_ts = max(r.ts for r in in_window)
    # Air and humidity of the same moment (spec §5.1, §14), chosen per variable: the
    # parcel's own open-field sensor, else an hourly WeatherObserved linked to the parcel
    # within an hour of the reading. A daily mean (weather-map, zone series), an
    # under-panel sensor or another parcel's station never pairs with a leaf reading.
    air = _instant_value(weather, "air_temp_c", reading_ts)
    rh = _instant_value(weather, "rh_pct", reading_ts)
    if air is None or rh is None:
        logger.info(
            "CWSI skipped: air not instantaneous tenant=%s parcel=%s air=%s rh=%s candidates=%s",
            tenant_id, parcel_id, air.source if air else None, rh.source if rh else None,
            {v: [c.source for c in cs] for v, cs in (weather.instantaneous or {}).items()},
        )
        return None
    result = cwsi_from_baseline(
        statistics.median(r.value for r in in_window),
        air.value,
        rh.value,
        base,
        now_h,
        lat_deg=lat,
        ts_unix=now.timestamp(),
        data_fidelity="onsite_calibrated",
        temp_source="leaf_temperature",
    )
    if result is None:
        logger.info(
            "CWSI skipped: outside baseline validity (solar hour, VPD range or minimum VPD, or UL<=NWSB)"
            " tenant=%s parcel=%s baseline=%s", tenant_id, parcel_id, base.id,
        )
        return None
    if base.valid.clear_sky:
        rs_value = _instant_value(weather, "solar_radiation_wm2", reading_ts)
        rs = rs_value.value if rs_value else None
        clear = sky_clear(rs, coords[0], lon, reading_ts, _PARCEL_ELEVATION_M)
        if clear is False:
            logger.info(
                "CWSI skipped: sky not clear (Rs=%.0f W/m2 below %.2f of clear-sky Rso) tenant=%s parcel=%s"
                " baseline=%s", rs, CLEAR_SKY_MIN_RS_RSO, tenant_id, parcel_id, base.id,
            )
            return None
        # ASSUMPTION: with the sky unknown only a raise is trusted: clouds lower Tc - Ta,
        # so a value below the stress onset may be overcast and falls back to the balance.
        if clear is None and result.cwsi < CWSI_CUTS["mild"]:
            logger.info(
                "CWSI skipped: sky unknown and CWSI %.2f below stress onset tenant=%s parcel=%s baseline=%s",
                result.cwsi, tenant_id, parcel_id, base.id,
            )
            return None
    return result


# A reading pairs with another variable only within this time (spec §5.1 "same moment").
_INSTANT_MAX_SKEW_S = 3600.0
# ASSUMPTION: parcel elevation unknown to crop-health; z = 0 m in FAO-56 eq. 37
# (Rso is underestimated by 2e-5*z/0.75, about 2.7 % at 1000 m: a slightly easier pass).
_PARCEL_ELEVATION_M = 0.0


def _instant_value(weather, var: str, reading_ts: float) -> InstantValue | None:
    """The first candidate of ``var`` usable with a leaf reading at ``reading_ts``, or None.

    Candidates come from ``weather.instantaneous`` (best first), never from the
    precedence-resolved snapshot: a fresh open-field parcel sensor (``iot_sensor``)
    qualifies; a WeatherObserved linked to the parcel (``regional_proxy``) only with an
    observation time within an hour of the reading.
    """
    for cand in (getattr(weather, "instantaneous", None) or {}).get(var, []):
        if not math.isfinite(cand.value):
            continue
        observed = cand.observed_ts
        within = (
            observed is not None and math.isfinite(observed)
            and abs(reading_ts - observed) <= _INSTANT_MAX_SKEW_S
        )
        if cand.source == "iot_sensor" and (observed is None or within):
            return cand
        if cand.source == "regional_proxy" and within:
            return cand
    return None


def _resolve_depletion_fraction(crop_context) -> float:
    """Resolve FAO-56 depletion fraction p from crop context.
    
    Uses EPPO code from BioOrchestrator crop context to look up species-specific
    p values from FAO-56 Table 22. Falls back to 0.50 (generic).
    """
    if crop_context and crop_context.crop and crop_context.crop.eppo:
        return _DEPLETION_FRACTION_P.get(crop_context.crop.eppo, 0.50)
    return 0.50


def attach_soil_suitability(assessment, crop_context) -> None:
    """Surface the committed crop's soil-suitability verdict (pure read — bioorch
    computed it in crop-context; we never recompute). Absent context → left None."""
    soil = getattr(crop_context, "soil", None) if crop_context else None
    suitability = getattr(soil, "suitability", None) if soil else None
    if suitability is not None and getattr(suitability, "verdict", None):
        assessment.soil_suitability = suitability


def _determine_overall_severity(assessment: CropHealthAssessment) -> Severity:
    """Determine overall severity from individual engine results.

    Strategy: worst-case (maximum severity) across all available signals.
    """
    severities: list[Severity] = []

    indicator = assessment.water_stress_indicator
    if indicator is None:
        indicator = resolve_indicator(assessment.cwsi, assessment.water_stress, None)
    # The level is the only water signal: the soil depletion in millimetres is shown as data
    # and no longer sets a severity of its own (it ignored how much water the soil holds).
    level_sev = severity_name(
        indicator.level, regime=assessment.irrigation_regime, stage=assessment.phenology_stage,
    )
    if level_sev is not None:
        severities.append(Severity(level_sev))

    if assessment.mds:
        severities.append(assessment.mds.severity)

    if not severities:
        return Severity.LOW

    # Worst-case ordering
    order = {Severity.LOW: 0, Severity.MEDIUM: 1, Severity.HIGH: 2, Severity.CRITICAL: 3}
    return max(severities, key=lambda s: order[s])


def thermal_stress_severity(thermal: ThermalStressResult | None) -> str | None:
    """Severity of a thermal stress for the composite index; None when there is none."""
    if thermal is None or thermal.condition == "no_stress":
        return None
    return thermal.severity


POST_MATURITY_STAGE = "post_maturity"
# ASSUMPTION: with no known season start the NDVI window looks back 240 days.
_NDVI_SEASON_FALLBACK_DAYS = 240


def _stage_at_or_after(stage_table, stage: str | None, gate: str) -> bool:
    """True when ``stage`` is ``gate`` or later in the stage table order (by GDD)."""
    stages = stage_table.stages if isinstance(stage_table, StageTable) else (stage_table or {})
    if stage is None or stage not in stages or gate not in stages:
        return False
    ordered = [name for name, _ in sorted(stages.items(), key=lambda kv: kv[1][0])]
    return ordered.index(stage) >= ordered.index(gate)


def _season_window_start(season_start: str | None, now: datetime) -> date:
    if season_start:
        try:
            return date.fromisoformat(str(season_start)[:10])
        except ValueError:
            logger.warning("post-maturity: bad season_start %r — using %d days back",
                           season_start, _NDVI_SEASON_FALLBACK_DAYS)
    return now.date() - timedelta(days=_NDVI_SEASON_FALLBACK_DAYS)


# The season series changes at most once per new scene: one Orion read per parcel/zone per day.
_NDVI_SERIES_TTL_S = 26 * 3600


async def _season_ndvi_series(
    cache, tenant_id: str, parcel_id: str, zone_urn: str | None, since: date, now: datetime,
) -> list[tuple[date, float]]:
    """``_fetch_ndvi_series`` cached in Redis per parcel/zone, day and window start.

    An empty series is not cached (it cannot be told from a failed read); any cache
    failure falls back to the Orion read.
    """
    usable = cache is not None and callable(getattr(cache, "get_json", None))
    key = (
        f"ndvi_series:{tenant_id}:{parcel_id}:{zone_urn or 'parcel'}:"
        f"{now.astimezone(timezone.utc).date().isoformat()}:{since.isoformat()}"
    )
    if usable:
        try:
            stored = await cache.get_json(key)
            if stored and isinstance(stored.get("series"), list):
                return [(date.fromisoformat(d), float(v)) for d, v in stored["series"]]
        except Exception as exc:  # noqa: BLE001 -- the cache is an optimisation only
            logger.warning("NDVI series cache unreadable key=%s: %s", key, exc)
    series = await _fetch_ndvi_series(tenant_id, parcel_id, zone_urn, since)
    if usable and series:
        try:
            await cache.set_json(
                key, {"series": [[d.isoformat(), v] for d, v in series]}, _NDVI_SERIES_TTL_S,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("NDVI series cache not written key=%s: %s", key, exc)
    return series


async def _resolve_stage_flags(
    ref, gdd_stage: str | None, stage_table, *, tenant_id: str, parcel_id: str,
    zone_urn: str | None, season_start: str | None, now: datetime, cache=None,
):
    """Stage flags for the level and where they came from (``"gdd"`` | ``"gdd_ndvi"`` | None).

    Post-maturity flags apply only when the reference carries them and a senescence
    rule, the GDD-derived stage is at or after the rule's gate stage, AND the NDVI
    season series confirms the end of season. GDD alone never declares it; no series
    or too few points keeps the normal stage flags (the alert stays).
    """
    if ref is None or gdd_stage is None:
        return None, None
    rule = ref.senescence
    post = ref.stages.get(POST_MATURITY_STAGE)
    if rule is not None and post is not None and _stage_at_or_after(stage_table, gdd_stage, rule.gate_stage):
        series = await _season_ndvi_series(
            cache, tenant_id, parcel_id, zone_urn, _season_window_start(season_start, now), now,
        )
        if end_of_season_reached(series, float(rule.end_fraction)) is True:
            return post, "gdd_ndvi"
    flags = ref.stages.get(gdd_stage)
    return flags, ("gdd" if flags is not None else None)


def _refresh_rollup_level(
    rollup: CropHealthAssessment,
    phenology,
    zone_results: list[CropHealthAssessment] | None = None,
    *,
    parcel_gdd: float | None = None,
    stage_table=None,
) -> None:
    """Re-resolve the water-stress level once the parcel-level Ks exists.

    Zones are assessed without the parcel's water stress, so the rollup's inherited
    indicator can be no_data. A sensor-CWSI level is already final; any other is
    resolved again from the rollup's Ks, and severity/action are updated before any
    event is emitted. A not_needed stage recomputes severity from scratch (no water alarm);
    otherwise the worse of the zone-derived severity and the new level wins.

    Post-maturity applies at parcel level only when EVERY zone that has a phase basis
    reports ``gdd_ndvi`` AND the parcel's own GDD stage passes the rule's gate; one
    confirming zone must not switch off the parcel's water alarm. Otherwise the
    parcel's GDD-stage flags apply (basis ``gdd``).
    """
    ref = getattr(phenology, "water_stress_reference", None) if phenology else None
    parcel_stage = (
        derive_stage_from_gdd(parcel_gdd, stage_table)
        if (parcel_gdd is not None and stage_table) else None
    )
    # Unanimity over ALL assessed zones: a zone with no phase basis blocks it too.
    bases = [z.water_stress_phase_basis for z in (zone_results or [rollup])]
    rule = ref.senescence if ref is not None else None
    post_flags = ref.stages.get(POST_MATURITY_STAGE) if ref is not None else None
    unanimous = bool(
        bases and all(b == "gdd_ndvi" for b in bases)
        and rule is not None and post_flags is not None
        and parcel_stage is not None
        and _stage_at_or_after(stage_table, parcel_stage, rule.gate_stage)
    )
    old = rollup.water_stress_indicator
    if old is not None and old.method == "cwsi_sensor":
        # Final, unless it was inherited from a zone's post-maturity that the parcel does not share.
        if not (rollup.water_stress_phase_basis == "gdd_ndvi" and not unanimous):
            return
    if unanimous:
        flags = post_flags
        rollup.water_stress_phase_basis = "gdd_ndvi"
    else:
        stage = parcel_stage
        if stage is None:
            stage = rollup.phenology_stage if rollup.gdd_accumulated is not None else None
        flags = ref.stages.get(stage) if (ref is not None and stage is not None) else None
        rollup.water_stress_phase_basis = "gdd" if flags is not None else None
        if parcel_stage is not None:
            rollup.phenology_stage = parcel_stage  # published stage agrees with the flags used
    rollup.water_stress_indicator = resolve_indicator(
        rollup.cwsi, rollup.water_stress, flags, reference=ref,
    )
    new_sev = _determine_overall_severity(rollup)
    if rollup.water_stress_indicator.level != "not_needed":
        new_sev = max(new_sev, rollup.overall_severity, key=_SEV_RANK.__getitem__)
    rollup.overall_severity = new_sev
    rollup.recommended_action = _determine_action(new_sev, rollup.irrigation_regime)


def _apply_parcel_balance_to_zones(
    zone_results: list[CropHealthAssessment], rollup: CropHealthAssessment, phenology,
) -> None:
    """Zones carry no Ks of their own: a zone with no level method (no CWSI) takes the
    parcel's balance level, resolved with the zone's own stage flags (method ``balance``).

    Severity and action of the zone follow the new level as on the rollup. No parcel
    Ks leaves the zones as they are (``no_data``).
    """
    ws = rollup.water_stress
    if ws is None or ws.index is None:
        return
    ref = getattr(phenology, "water_stress_reference", None) if phenology else None
    for z in zone_results:
        ind = z.water_stress_indicator
        if ind is not None and ind.method != "none":
            continue
        z.water_stress_indicator = resolve_indicator(
            None, ws, z.water_stress_stage_flags, reference=ref,
        )
        new_sev = _determine_overall_severity(z)
        if z.water_stress_indicator.level != "not_needed":
            new_sev = max(new_sev, z.overall_severity, key=_SEV_RANK.__getitem__)
        z.overall_severity = new_sev
        z.recommended_action = _determine_action(new_sev, z.irrigation_regime)


def _crop_requirements(rollup: CropHealthAssessment):
    """Irrigation need from the soil water balance; none in a stage that needs no water or on rainfed."""
    from app.schemas import CropRequirements

    irrigation_mm = None
    water_deficit_mm = None
    swb = rollup.soil_water_balance
    if swb:
        water_deficit_mm = swb.deficit_mm
        not_needed = (
            rollup.water_stress_indicator is not None
            and rollup.water_stress_indicator.level == "not_needed"
        )
        rainfed = rollup.irrigation_regime == "rainfed"
        if swb.stress_level in ("high", "critical") and not not_needed and not rainfed:
            irrigation_mm = water_deficit_mm
    return CropRequirements(irrigation_mm=irrigation_mm, water_deficit_mm=water_deficit_mm)


_SEV_RANK = {Severity.LOW: 0, Severity.MEDIUM: 1, Severity.HIGH: 2, Severity.CRITICAL: 3}


def _determine_action(severity: Severity, regime: str | None = None) -> RecommendedAction:
    """Map overall severity to recommended action; a rainfed parcel is never told to irrigate."""
    if regime == "rainfed":
        return RecommendedAction.NO_ACTION if severity == Severity.LOW else RecommendedAction.MONITOR
    return {
        Severity.LOW: RecommendedAction.NO_ACTION,
        Severity.MEDIUM: RecommendedAction.MONITOR,
        Severity.HIGH: RecommendedAction.IRRIGATE_SCHEDULED,
        Severity.CRITICAL: RecommendedAction.IRRIGATE_IMMEDIATE,
    }[severity]


# ── Root depth resolution ─────────────────────────────────────────────────

# bioorch says whether a crop is perennial; this list is for when it does not answer.
_PERENNIAL_EPPO = {
    "OLV", "OLEU", "VITIS", "PRMND", "PRMDO", "PRMPE", "CITRU",
    "PSTCI", "JUREG", "ACTDE", "PRNAR", "VITVI", "PRNDU",
}
_DEFAULT_ROOT_DEPTH_PERENNIAL = 800.0
_DEFAULT_ROOT_DEPTH_ANNUAL_INITIAL = 150.0
_DEFAULT_ROOT_DEPTH_ANNUAL_MAX = 800.0
_ROOT_GROWTH_RATE_PER_GDD = 0.7


def _resolve_root_depth(
    species: str, gdd: float | None, crop_context: any, kc: CropKc | None = None,
    season_start: date | None = None, day: date | None = None,
) -> float:
    """Root depth (mm) with ``gdd`` degree days accumulated, or by ``day`` without them.

    By date the root reaches its maximum when mid-season starts (FAO-56 chapter 8), on
    the same stage lengths as the crop coefficient.
    """
    if crop_context and hasattr(crop_context, 'phenology'):
        phen = crop_context.phenology
        if phen and hasattr(phen, 'root_depth_mm') and phen.root_depth_mm:
            return float(phen.root_depth_mm)
    species_upper = species.upper() if species else ""
    if (kc is not None and kc.perennial) or any(p in species_upper for p in _PERENNIAL_EPPO):
        return _DEFAULT_ROOT_DEPTH_PERENNIAL
    if gdd is not None and gdd >= 0:
        return min(_DEFAULT_ROOT_DEPTH_ANNUAL_MAX, _DEFAULT_ROOT_DEPTH_ANNUAL_INITIAL + _ROOT_GROWTH_RATE_PER_GDD * gdd)
    if kc is not None and kc.full_day and season_start is not None and day is not None:
        grown = min(1.0, max(0.0, ((day - season_start).days + 1) / kc.full_day))
        return _DEFAULT_ROOT_DEPTH_ANNUAL_INITIAL + grown * (
            _DEFAULT_ROOT_DEPTH_ANNUAL_MAX - _DEFAULT_ROOT_DEPTH_ANNUAL_INITIAL)
    return 300.0


def _root_by_day(
    species: str, gdd: float | None, gdd_by_day: dict[date, float],
    season_start: date | None, yesterday: date, kc: CropKc | None = None,
):
    """``day -> root depth (mm)`` for the daily balance, ending at the season's GDD.

    Before sowing the root is the initial one. A day without degree days keeps the
    root of the last day that has them; without any, the root grows evenly by date.
    """
    if gdd is None or season_start is None:
        return lambda day: _resolve_root_depth(species, gdd, None, kc, season_start, day)
    last = _resolve_root_depth(species, gdd, None, kc)
    first = _resolve_root_depth(species, 0.0, None, kc)
    known = sorted(gdd_by_day)
    span = (yesterday - season_start).days

    def root_on(day: date) -> float:
        if day >= yesterday:
            return last
        if day < season_start:
            return first
        if not known:
            return first + (last - first) * (day - season_start).days / span
        i = bisect_right(known, day)
        return _resolve_root_depth(species, gdd_by_day[known[i - 1]], None, kc) if i else first

    return root_on


_PARCEL_READING_MAX_AGE_S = 3600.0
# MDS results not stated because the day's window had a gap, since the process started.
_mds_not_covered = 0
# A fault is logged when it starts, then at most once per this interval per device: a gap stays
# inside the 24 h window for a day, and a one-minute sensor would otherwise log every reading.
MDS_NOT_COVERED_LOG_EVERY_S = 3600.0
# (tenant, device) -> [time of the last WARNING, results not stated since then without one].
# An entry lives while its device's window is at fault and is dropped once MDS is stated again.
_mds_fault_log: dict[tuple[str, str], list] = {}


def _mds_window_recovered(tenant_id, device_id) -> None:
    """MDS was stated again: the device's next fault is logged at once."""
    _mds_fault_log.pop((tenant_id, device_id), None)


def _log_mds_not_covered(readings, tenant_id, device_id, now: float) -> None:
    """A WARNING naming the window's fault (stale, too few, gap), never the readings themselves.

    Every result not stated is counted; the WARNING comes when the fault starts and then at
    most once per MDS_NOT_COVERED_LOG_EVERY_S per device, with how many were not logged.
    """
    global _mds_not_covered
    cov = window_coverage([r.ts for r in readings], span_s=MDS_SPAN_S, now=now)
    key = (tenant_id, device_id)
    if cov.ok:
        _mds_fault_log.pop(key, None)
        return
    _mds_not_covered += 1
    entry = _mds_fault_log.get(key)
    if entry is not None and now - entry[0] < MDS_NOT_COVERED_LOG_EVERY_S:
        entry[1] += 1
        return
    suppressed = entry[1] if entry is not None else 0
    _mds_fault_log[key] = [now, 0]

    def _s(v):
        return f"{v:.0f}" if v is not None else "-"

    logger.warning(
        "pipeline: MDS not stated, the day's window is stale or has a gap: tenant=%s device=%s "
        "reason=%s gap_s=%s age_s=%s not_logged_since_last=%d not_covered_total=%d",
        tenant_id, device_id, cov.reason, _s(cov.largest_gap_s), _s(cov.latest_age_s),
        suppressed, _mds_not_covered,
    )


# Optional water stress and zone rollup attributes: omitted from the payload when unknown,
# and the upsert is a merge, so a stale value from an earlier write must be deleted.
_WATER_STRESS_OPTIONAL_ATTRS = (
    "waterStressIndex", "waterStressObservedAt", "shadeFraction", "shadeObservedAt",
    "underPanelWaterStressIndex", "underPanelWaterStressFidelity",
    "underPanelWaterStressObservedAt",
    "waterStressLevel", "waterStressMethod", "waterStressPhaseNote",
    "waterStressReferenceSources", "waterStressPhaseBasis", "cwsiBaselineId",
    "cwsiValue", "vpdKpa", "cwsiDataFidelity", "cwsiTempSource",
    # A parcel re-assessed as rainfed (or with no known regime) must not keep an earlier need or regime.
    "irrigationMm", "irrigationRegime",
    # A crop without a coefficient must not keep the one of an earlier run.
    "kc",
    # Optional list attributes left out when empty (the broker refuses an empty array).
    "compactionRiskFactors",
    # A parcel assessed whole after a zonal run of the same day must not keep naming a zone.
    "nkz:worstZoneId", "nkz:worstZoneRank", "nkz:zoneSpread",
)
# Published together when the crop has a sourced stage table, the first one always.
_STAGE_ATTRS = ("phenologyStage", "gddAccumulated", "phenologyDeviation", "stageProgressPct")
# Published together with the soil water balance, the first one always.
_BALANCE_ATTRS = (
    "soilWaterMm", "soilAWCmm", "soilWaterRatio", "soilWaterConfidence", "soilStressLevel", "soilRAWmm",
    "depletionFractionP", "stressCoefficientKs", "actualETmm", "deepPercolationMm",
    "waterBalanceDeficit", "waterDeficitMm", "waterloggingRiskLevel", "waterloggingSaturationHours",
    "waterloggingExcessMm", "waterloggingDrainageRateMmH",
)
# The MDS attributes: a trunk-diameter run that states no MDS deletes them (see _mds_unstated).
_MDS_ATTRS = ("mdsSeverity", "mdsValue", "mdsRatio")
_AIR_TEMP_RANGE_C = (-50.0, 60.0)
_RH_RANGE_PCT = (0.0, 100.0)


async def _clear_stale_water_stress(
    entity: dict, tenant_id: str, *, zone: bool = False, stage_table=None, mds_unstated: bool = False,
) -> None:
    """Delete the optional attributes the payload omitted (best-effort).

    Orion merges on upsert, so an omitted attribute would keep its earlier value
    next to a newer fidelity. 404 (already absent) is success; any other failure
    is logged and never fails the publish. A ``zone`` entity only carries the balance and stage groups.
    An unread ``stage_table`` says nothing about the crop: the day's earlier stage stays.
    ``mds_unstated``: this trunk-diameter run stated no MDS, so the day's entity must not keep
    an earlier one next to a severity that no longer counts it. Only that run passes it: no
    other metric computes MDS. A failed MDS delete is an ERROR; the next such run repeats it.
    """
    optional = () if zone else _WATER_STRESS_OPTIONAL_ATTRS
    missing = [a for a in optional if a not in entity]
    groups = (_BALANCE_ATTRS,) if getattr(stage_table, "unread", False) else (_BALANCE_ATTRS, _STAGE_ATTRS)
    absent = [group for group in groups if group[0] not in entity]
    mds = list(_MDS_ATTRS) if mds_unstated else []  # an unstated MDS is never in the payload
    if not (missing or absent or mds) or not tenant_id:
        return
    try:
        from nkz_platform_sdk.orion import OrionClient

        settings = get_settings()
        client = OrionClient(
            tenant_id,
            base_url=settings.orion_ld_url,
            context_url=settings.orion_ld_context,
        )
    except Exception as exc:  # noqa: BLE001 -- must not fail the publish
        log = logger.error if mds else logger.warning
        log("pipeline: cannot clear stale water stress on %s (tenant=%s, mds_unstated=%s): %s",
            entity.get("id"), tenant_id, bool(mds), exc)
        return

    async def delete(attr: str, *, loud: bool = False) -> bool:
        """False only when the attribute was not there."""
        log = logger.error if loud else logger.warning
        try:
            await client.delete_entity_attr(entity["id"], attr)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return False
            log("pipeline: delete %s on %s failed (tenant=%s): %s", attr, entity.get("id"), tenant_id, exc)
        except Exception as exc:  # noqa: BLE001
            log("pipeline: delete %s on %s failed (tenant=%s): %s", attr, entity.get("id"), tenant_id, exc)
        return True

    try:
        # First: an earlier MDS left beside a severity that no longer counts it is a contradiction.
        for attr in mds:
            await delete(attr, loud=True)
        for attr in missing:
            await delete(attr)
        # Most entities without a group never had it: the first attribute tells.
        for group in absent:
            if await delete(group[0]):
                for attr in group[1:]:
                    if attr not in entity:
                        await delete(attr)
    finally:
        try:
            await client.close()
        except Exception:  # noqa: BLE001
            pass


def _mds_unstated(metric_type: str, sensor_context, assessment: CropHealthAssessment) -> bool:
    """This run judged the day's trunk-diameter window and stated no MDS.

    Only an open-field trunk-diameter run computes MDS; any other run leaves the day's MDS alone.
    """
    return (
        metric_type == MetricType.TRUNK_DIAMETER.value
        and sensor_context != UNDER_PANEL
        and assessment.mds is None
    )


async def _read_parcel_readings(
    redis_state, tenant_id: str, parcel_id: str, context: str, metric: str, now_ts: float
) -> list:
    """Fresh per-parcel readings; any Redis failure degrades to 'no readings'."""
    if redis_state is None:
        return []
    try:
        return list(
            await redis_state.get_parcel_readings(
                tenant_id, parcel_id, context, metric, _PARCEL_READING_MAX_AGE_S, now_ts
            )
        )
    except Exception as exc:  # noqa: BLE001 -- fail-safe: pipeline must still publish
        logger.warning("pipeline: parcel readings unavailable for %s/%s: %s", parcel_id, metric, exc)
        return []


async def _read_pooled(
    redis_state, tenant_id: str, parcel_id: str, metric: str, now_ts: float
) -> list:
    """Readings of a metric from both sensor contexts, pooled."""
    out: list = []
    for context in (UNDER_PANEL, OPEN_FIELD):
        out.extend(
            await _read_parcel_readings(redis_state, tenant_id, parcel_id, context, metric, now_ts)
        )
    return out


async def _read_daily_shade(redis_state, tenant_id: str, parcel_id: str, now_ts: float) -> float | None:
    """Daily shade fraction: today (UTC), else yesterday (UTC), else None."""
    return (await _read_daily_shade_obs(redis_state, tenant_id, parcel_id, now_ts))[0]


async def _read_daily_shade_obs(
    redis_state, tenant_id: str, parcel_id: str, now_ts: float
) -> tuple[float | None, datetime | None]:
    """Daily shade fraction (today, else yesterday, UTC) and its latest PAR sample time."""
    if redis_state is None:
        return None, None
    day = datetime.fromtimestamp(now_ts, tz=timezone.utc).date()
    for d in (day, day - timedelta(days=1)):
        day_str = d.strftime("%Y-%m-%d")
        try:
            shade = await redis_state.get_daily_shade(tenant_id, parcel_id, day_str)
        except Exception as exc:  # noqa: BLE001 -- fail-safe
            logger.warning("pipeline: daily shade unavailable for %s: %s", parcel_id, exc)
            return None, None
        if shade is None:
            continue
        observed = None
        try:
            ts = await redis_state.get_daily_shade_ts(tenant_id, parcel_id, day_str)
            if ts is not None and math.isfinite(ts):
                observed = datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception as exc:  # noqa: BLE001 -- the timestamp is optional
            logger.warning("pipeline: shade time unavailable for %s: %s", parcel_id, exc)
        return shade, observed
    return None, None


def _mean_in_range(readings: list, lo: float, hi: float) -> float | None:
    vals = [r.value for r in readings if math.isfinite(r.value) and lo <= r.value <= hi]
    return sum(vals) / len(vals) if vals else None


async def _air_rh_ctx(read, redis_state, tenant_id: str, parcel_id: str, now_ts: float) -> dict:
    """Mean air temperature / RH of the readings ``read(metric)`` returns, plus the open-field pyranometer."""
    ctx: dict = {}
    temp = _mean_in_range(await read(MetricType.AIR_TEMPERATURE.value), *_AIR_TEMP_RANGE_C)
    if temp is not None:
        ctx["air_temp_c"] = temp
    rh = _mean_in_range(await read(MetricType.RELATIVE_HUMIDITY.value), *_RH_RANGE_PCT)
    if rh is not None:
        ctx["rh_pct"] = rh
    ctx.update(await _open_field_pyranometer(redis_state, tenant_id, parcel_id, now_ts))
    return ctx


async def _sensor_air_ctx(redis_state, tenant_id: str, parcel_id: str, now_ts: float) -> dict:
    """Air temperature / RH from fresh parcel sensors, in the shape resolve_meteo_context expects."""
    async def read(metric: str) -> list:
        return await _read_pooled(redis_state, tenant_id, parcel_id, metric, now_ts)

    return await _air_rh_ctx(read, redis_state, tenant_id, parcel_id, now_ts)


async def _cwsi_sensor_ctx(redis_state, tenant_id: str, parcel_id: str, now_ts: float) -> dict:
    """Instantaneous air / RH / Rs for the open-field CWSI from the parcel's OPEN-FIELD sensors only.

    Under-panel air and humidity are a different microclimate and never pair with an
    open-field leaf reading (spec §14 R3); they stay pooled only in ``_sensor_air_ctx``.
    """
    async def read(metric: str) -> list:
        return await _read_parcel_readings(redis_state, tenant_id, parcel_id, OPEN_FIELD, metric, now_ts)

    return await _air_rh_ctx(read, redis_state, tenant_id, parcel_id, now_ts)


async def _open_field_pyranometer(redis_state, tenant_id: str, parcel_id: str, now_ts: float) -> dict:
    """The parcel's own open-field pyranometer (sky check of the CWSI), latest fresh reading."""
    ctx: dict = {}
    pyr = [
        r for r in await _read_parcel_readings(
            redis_state, tenant_id, parcel_id, OPEN_FIELD, MetricType.SOLAR_RADIATION.value, now_ts,
        )
        if r.unit_code in (None, _GHI_UNIT_CODE) and math.isfinite(r.value) and r.value >= 0
    ]
    if pyr:
        latest = max(pyr, key=lambda r: r.ts)
        ctx["solar_radiation_wm2"] = latest.value
        ctx["solar_radiation_wm2_observed_ts"] = latest.ts
    return ctx


async def _resolve_both_water_stress(
    redis_state,
    tenant_id: str,
    parcel_id: str,
    soil,
    depletion_p: float,
    swb,
    et0_fidelity: str,
    now_ts: float,
    shade_fraction: float | None,
    root_depth_mm: float,
    shade_observed_at: datetime | None = None,
) -> tuple[WaterStress, WaterStress | None]:
    """(open-field index, under-panel index or None when it has no value)."""
    args = (soil, depletion_p, swb, et0_fidelity, now_ts, shade_fraction, root_depth_mm, shade_observed_at)
    open_ws = await _resolve_water_stress(redis_state, tenant_id, parcel_id, OPEN_FIELD, *args)
    up_ws = await _resolve_water_stress(redis_state, tenant_id, parcel_id, UNDER_PANEL, *args)
    return open_ws, (up_ws if up_ws.index is not None else None)


async def _resolve_water_stress(
    redis_state,
    tenant_id: str,
    parcel_id: str,
    context: str,
    soil,
    depletion_p: float,
    swb,
    et0_fidelity: str,
    now_ts: float,
    shade_fraction: float | None,
    root_depth_mm: float,
    shade_observed_at: datetime | None = None,
) -> WaterStress:
    """Water stress index of one sensor context.

    ``context`` selects the soil-moisture owner. Open field keeps the model fallback;
    under panel is sensor-only (no model fallback). Probes correct the stored balance
    in ``correct_balance_state``, not here.
    """
    readings = await _read_parcel_readings(
        redis_state, tenant_id, parcel_id, context, "soilMoisture", now_ts
    )
    under_panel = context == UNDER_PANEL
    now = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    used = valid_theta_readings(readings, now_ts)
    try:
        ws = compute_water_stress(
            readings,
            soil,
            depletion_p,
            None if under_panel or swb is None else swb.stress_coefficient_ks,
            "unavailable" if under_panel else et0_fidelity,
            now,
            shade_fraction,
        )
    except Exception as exc:  # noqa: BLE001 -- fail-safe: no index rather than a wrong one
        logger.warning("pipeline: water stress failed for %s: %s", parcel_id, exc)
        ws = WaterStress(None, "unavailable", None, shade_fraction)
    if ws.shade_fraction is not None and shade_observed_at is not None:
        ws = dataclasses.replace(ws, shade_observed_at=shade_observed_at)

    logger.info(
        "water_stress: parcel=%s context=%s index=%s fidelity=%s readings=%d shade=%s",
        parcel_id, context, ws.index, ws.fidelity, len(used), shade_fraction,
    )
    return ws


def _awc_mm(soil, root_depth_mm: float) -> float:
    """Root-zone available water exactly as the balance engine computes it (p does not enter it)."""
    return balance_from_state(0.0, soil, root_depth_mm, 0.5).awc_mm


async def _correct_from_open_field(
    redis_state, tenant_id: str, parcel_id: str, soil, root_depth_mm: float, now_ts: float,
    zone_id: str | None = None,
    only_devices: set[str] | None = None,
    exclude_devices: set[str] | None = None,
) -> float | None:
    """Pull the stored balance toward fresh open-field probes; None when nothing was corrected.

    ``zone_id`` corrects that zone's state only, with the probes of ``only_devices``
    (the devices inside the zone); ``exclude_devices`` drops the probes already
    attributed to a zone. Without them the parcel's state is corrected, as before zones.
    """
    if redis_state is None:
        return None
    readings = await _read_parcel_readings(
        redis_state, tenant_id, parcel_id, OPEN_FIELD, "soilMoisture", now_ts
    )
    if only_devices is not None:
        readings = [r for r in readings if r.device_id in only_devices]
    if exclude_devices:
        readings = [r for r in readings if r.device_id not in exclude_devices]
    if not readings:
        return None
    corrected = await correct_balance_state(
        redis_state, tenant_id, parcel_id, readings, soil, root_depth_mm,
        _awc_mm(soil, root_depth_mm), now_ts,
        **({"zone_id": zone_id} if zone_id else {}),
    )
    if corrected is not None:
        logger.info(
            "daily_balance: %s/%s%s corrected by probes to %.2f mm",
            tenant_id, parcel_id, f"/{zone_id}" if zone_id else "", corrected,
        )
    return corrected


async def _resolve_crop_kc(
    species: str, season_start, gdd_by_day: dict[date, float], table, phenology,
    parcel_id: str, tenant_id: str, today: date,
) -> CropKc:
    """Each day's Kc for the parcel's crop, from bioorch's curve."""
    sowing = _cycle_day(season_start)
    site = await parcel_site.resolve_parcel_site(parcel_id, tenant_id)
    curve = await context_client.get_kc_curve(
        species, sowing, lat=site.lat, lon=site.lon, irrigation=site.regime)
    res = crop_kc(
        curve, sowing, gdd_by_day, table, today,
        phenology.kc if phenology else context_client._DEFAULT_PARAMS.kc,
    )
    if res.on is None:
        logger.warning("crop_kc: no coefficient tenant=%s parcel=%s species=%s reason=%s",
                       tenant_id, parcel_id, species, res.reason)
    return res


def _low_without_degree_days(kc: CropKc, gdd: float | None) -> CropKc:
    """Without the season's degree days the root grows by date: an estimate, so low confidence."""
    return kc if gdd is not None or kc.on is None else dataclasses.replace(kc, low=True)


def _cycle_day(raw) -> date | None:
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw)[:10]) if raw else None
    except ValueError:
        return None


def _with_kc_confidence(
    balance: SoilWaterBalanceResult | None, kc: CropKc
) -> SoilWaterBalanceResult | None:
    if balance is None or not (kc.low or kc.on is None):
        return balance
    return dataclasses.replace(balance, soil_moisture_confidence="low")


async def _stored_balance(
    redis_state, tenant_id: str, parcel_id: str, soil, root_depth_mm: float,
    depletion_p: float, today: date, zone_id: str | None = None,
) -> SoilWaterBalanceResult | None:
    """The stored daily state read as today's balance, without stepping it.

    Same rules as the daily step: a state older than the replay window is no
    balance, and one lagging yesterday has ``low`` confidence.
    """
    if redis_state is None:
        return None
    try:
        zone = {"zone_id": zone_id} if zone_id else {}
        state = await redis_state.get_balance_state(tenant_id, parcel_id, **zone)
        if state is None:
            # Until the first scheduled run writes the current format.
            state = legacy_as_state(
                await redis_state.get_legacy_balance_state(tenant_id, parcel_id, **zone), soil, root_depth_mm,
            )
    except StoreError as exc:
        logger.warning("daily_balance: state unreadable for %s/%s, no balance: %s", tenant_id, parcel_id, exc)
        return None
    if state is None:
        return None
    try:
        last = date.fromisoformat(state["date"])
        float(state["sw_mm"])
        for extra in STATE_EXTRAS:
            if not isinstance(state.get(extra), (int, float, type(None))):
                raise ValueError(f"{extra} is not a number")
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("daily_balance: malformed state for %s/%s, no balance: %s", tenant_id, parcel_id, exc)
        return None
    yesterday = today - timedelta(days=1)
    if last < yesterday - timedelta(days=SPINUP_DAYS):
        logger.info("daily_balance: state of %s/%s too old (%s), no balance", tenant_id, parcel_id, last)
        return None
    result = balance_from_stored(state, soil, root_depth_mm, depletion_p)
    if last < yesterday:
        logger.warning("daily_balance: state of %s/%s lags yesterday (%s)", tenant_id, parcel_id, last)
        result = dataclasses.replace(result, soil_moisture_confidence="low")
    return result


# The labels a zone input can carry; ``used`` fidelities outside it are not written.
_KNOWN_FIDELITIES = frozenset({"zone_specific", "parcel_inherited", "iot_sensor", "unavailable"})


# Sensor path: a parcel not assessed (or whose crop could not be read) is not read again on
# every reading. The run's own read is never cached.
_SENSOR_SKIP_TTL_S = 300
_sensor_crop_skip: TTLCache = TTLCache(maxsize=4096, ttl=_SENSOR_SKIP_TTL_S)


def _crop_context_for(crop_context, species: str):
    """bioorch's crop-context only when it is about the assessed crop (or names none)."""
    crop = getattr(crop_context, "crop", None) if crop_context is not None else None
    eppo = getattr(crop, "eppo", None)
    if eppo and eppo != "unknown" and eppo != species:
        logger.warning("pipeline: crop-context is about %s, the current cycle is %s — not used", eppo, species)
        return None
    return crop_context


async def trigger(
    entity_id: str,
    metric_type: str,
    redis_state: RedisState,
    parcel_id: str | None = None,
    tenant_id: str = "",
) -> CropHealthAssessment | None:
    """Execute the full inference pipeline.

    Called asynchronously when a FIWARE webhook delivers new sensor data.

    Flow:
    1. Identify the parcel associated with the sensor
    2. Fetch phenology params (cached, with fallback defaults)
    3. Fetch weather snapshot from TimescaleDB
    4. Read sensor data from Redis sliding window
    5. Execute relevant engine(s) based on metric_type
    6. Fuse results into CropHealthAssessment
    7. Publish to Orion-LD

    Args:
        entity_id: NGSI-LD device entity ID.
        metric_type: The metric that triggered this pipeline.
        redis_state: Redis client for sliding window access.
        parcel_id: If already known from webhook; else resolved from entity.
        tenant_id: Tenant ID for weather DB query.

    Returns:
        CropHealthAssessment if computed, None on error or when the parcel has no crop.
    """
    sensor_context: str | None = None
    if parcel_id:
        # Caller already knows the parcel: no owner lookup, open-field behaviour.
        effective_parcel = parcel_id
    else:
        # Cached lookup; without Redis fall back to the direct (uncached) resolve.
        if redis_state is not None:
            owner = await _cached_device_owner(entity_id, tenant_id, redis_state)
        else:
            owner = await _resolve_device_owner(entity_id, tenant_id)
        effective_parcel, sensor_context = owner if owner else (None, None)
    if not effective_parcel:
        logger.warning("Cannot resolve parcel for device %s — skipping", entity_id)
        return None

    # The same read as the scheduled run: species, variety and season start of the current cycle.
    # Nothing to assess without a crop growing, and an unreadable crop is not guessed. A parcel
    # skipped is not read again on every reading: the answer is kept for a while.
    skip_key = (tenant_id, effective_parcel)
    if skip_key in _sensor_crop_skip:
        return None
    try:
        current_crop = await context_client.read_current_crop(effective_parcel, tenant_id)
    except context_client.CropUnavailable as exc:
        logger.warning("pipeline: crop unreadable tenant=%s parcel=%s — not assessed: %s",
                       tenant_id, effective_parcel, exc)
        _sensor_crop_skip[skip_key] = "unavailable"
        return None
    except context_client.CropNotAssessed as exc:
        logger.info("pipeline: not assessed tenant=%s parcel=%s reason=%s",
                    tenant_id, effective_parcel, exc.reason)
        _sensor_crop_skip[skip_key] = exc.reason
        return None

    logger.info(
        "Pipeline triggered: entity=%s metric=%s parcel=%s",
        entity_id,
        metric_type,
        effective_parcel,
    )

    # ── 1. Fetch context ─────────────────────────────────────────────────
    # Management from BioOrchestrator crop-context (the crop itself comes from the cycle above)
    from app.services.context_client import get_crop_context as fetch_crop_context

    species = current_crop.species
    variety_name = current_crop.variety
    management = None
    crop_context = None

    try:
        crop_context = _crop_context_for(await fetch_crop_context(
            parcel_id=effective_parcel,
            tenant_id=tenant_id,
        ), species)
        if crop_context:
            management = crop_context.management
            if crop_context.season and crop_context.season.gdd_accumulated:
                gdd = crop_context.season.gdd_accumulated
    except Exception as exc:
        logger.warning("pipeline: crop_context fetch failed for parcel %s — using defaults: %s", effective_parcel, exc)

    # Full ordered stage table for the resolved species — shared with
    # _run_engines so the GDD-derived stage and phenology-progress deviation
    # are computed identically to the scheduled compute_assessment path.
    try:
        stage_table = await parcel_site.get_parcel_stage_table(species, effective_parcel, tenant_id)
    except Exception as exc:
        logger.warning("pipeline: get_phenology_stages failed for %s — empty table: %s", species, exc)
        stage_table = StageTable(unread=True)

    # GDD with resolved season start (field-op reality > AgriCrop plan > default)
    gdd = None
    gdd_by_day: dict[date, float] = {}
    season_start = current_crop.season_start
    try:
        gdd_base_temp = stage_table.base_temp if stage_table else 10.0
        gdd_upper_cutoff = stage_table.upper_cutoff if stage_table else None
        # No crop cycle in progress: no season to accumulate over.
        gdd_data = await _fetch_gdd(
            tenant_id, season_start, effective_parcel,
            base_temp=gdd_base_temp,
            upper_cutoff=gdd_upper_cutoff,
            **parcel_site.gdd_kwargs(stage_table),
        ) if season_start and stage_table else None
        if gdd_data and gdd_data.get("gdd_total"):
            gdd = float(gdd_data["gdd_total"])
        gdd_by_day = (gdd_data or {}).get("daily") or {}
    except Exception as exc:
        logger.warning("pipeline: GDD fetch failed for parcel %s — proceeding without GDD: %s", effective_parcel, exc)

    phenology = await get_phenology_params(species=species, gdd=gdd)
    # Rainfed or irrigated: set on every assessment BEFORE its severity is computed.
    irrigation_regime = await parcel_site.parcel_regime(effective_parcel, tenant_id)

    now_ts = _now_ts()
    air_sensor_ctx = await _sensor_air_ctx(redis_state, tenant_id, effective_parcel, now_ts)
    instant_ctx = await _cwsi_sensor_ctx(redis_state, tenant_id, effective_parcel, now_ts)
    meteo = await resolve_meteo_context(
        effective_parcel, tenant_id,
        sensor_ctx=air_sensor_ctx,
        instant_sensor_ctx=instant_ctx,
        weather_map_fn=_weather_map_meteo,
        regional_fn=_regional_meteo,
    )
    weather = _snapshot_from_meteo(meteo)
    daily_shade, shade_observed_at = await _read_daily_shade_obs(
        redis_state, tenant_id, effective_parcel, now_ts
    )
    et0_fidelity = meteo.fidelity.get("et0_mm", "unavailable")

    now = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    kc = _low_without_degree_days(await _resolve_crop_kc(
        species, season_start, gdd_by_day, stage_table, phenology, effective_parcel, tenant_id, now.date()), gdd)
    kc_value = kc.on(now.date() - timedelta(days=1)) if kc.on else None

    def _mk_assessment(zone: Zone | None) -> CropHealthAssessment:
        a = CropHealthAssessment(
            parcel_id=effective_parcel,
            assessed_at=now,
            irrigation_regime=irrigation_regime,
            phenology_source=crop_context.phenology_source if crop_context else "default",
            crop_species=species if species != "generic" else None,
            crop_name=species,
            variety_name=variety_name,
            season_start=season_start,
            phenology_stage=phenology.stage if phenology and stage_table else None,
            gdd_accumulated=gdd,
            kc=kc_value,
            management=management,
        )
        if zone is not None:
            a.zone_id = zone.zone_id
            a.zone_urn = zone.urn
            a.zone_geometry = zone.geometry
            a.zone_version = zone.zone_version
            a.zone_rank = zone.zone_rank
            a.zone_level = zone.zone_level
        return a

    # ── Soil properties (benefits 1+2) ───────────────────────────────────
    from app.services.context_client import get_soil_properties

    soil = await get_soil_properties(
        parcel_id=effective_parcel,
        tenant_id=tenant_id,
    )

    root_depth_mm = _resolve_root_depth(
        species, gdd, crop_context, kc, _cycle_day(season_start), now.date() - timedelta(days=1))
    soil = soil_for_root(soil, root_depth_mm)
    depletion_p = _resolve_depletion_fraction(crop_context)

    # The sensor path only reads the balance: the scheduled run steps it once per
    # closed day and applies the probe correction, so a day is never counted twice.
    # A crop without a coefficient has no balance: what is stored was computed with another Kc.
    parcel_balance = None
    if kc.on is not None or kc.reason == UNREACHABLE:
        parcel_balance = _with_kc_confidence(await _stored_balance(
            redis_state, tenant_id, effective_parcel, soil, root_depth_mm, depletion_p, now.date()
        ), kc)
    # The model index comes from the daily balance (daily weather-api inputs), not live ET0.
    model_fidelity = "parcel_weather" if parcel_balance else "unavailable"

    # ── Resolve zones (levels of the current AgriManagementZone zoning) ──────
    # Whole-parcel mode (no usable current zoning) is byte-identical to the legacy
    # behaviour: one parcel-level CropHealthAssessment, sensor engines + side-effects
    # via _run_engines(publish=True). The zonal branch only activates once zones
    # exist, attributing the device's window-engines (CWSI/MDS) to the device's
    # zone (point-in-polygon) and publishing per-zone + worst-zone rollup.
    parcel_geom = await context_client._resolve_parcel_geometry(effective_parcel, tenant_id)
    zones = await resolve_zones(effective_parcel, tenant_id, parcel_geom or {})
    if not is_whole_parcel(zones):
        # Same zone weather as the scheduled run; a failed crossing leaves the parcel's.
        await _cross_terrain_weather(zones, effective_parcel, tenant_id)

    if is_whole_parcel(zones):
        assessment = _mk_assessment(None)
        return await _run_engines(
            assessment,
            metric_type=metric_type,
            weather=weather,
            phenology=phenology,
            redis_state=redis_state,
            entity_id=entity_id,
            effective_parcel=effective_parcel,
            tenant_id=tenant_id,
            species=species,
            crop_context=crop_context,
            variety_name=variety_name,
            gdd=gdd,
            soil=soil,
            root_depth_mm=root_depth_mm,
            parcel_balance=parcel_balance,
            now=now,
            stage_table=stage_table,
            season_start=season_start,
            publish=True,
            daily_shade=daily_shade,
            shade_observed_at=shade_observed_at,
            et0_fidelity=model_fidelity,
            parcel_stress=True,
            sensor_context=sensor_context,
            day_store=redis_state,
        )

    # Zonal: the device's window-engines run for its zone; others sensorless.
    device_coords = await _resolve_device_coords(entity_id, tenant_id)
    if device_coords is None:
        logger.warning(
            "trigger: no coordinates for device %s — its window engines (CWSI/MDS) "
            "are not attributed to a zone this event (readings persisted in Redis)",
            entity_id,
        )

    zone_results: list[CropHealthAssessment] = []
    # The first zone whose engines read this device and finished: only it judged the window.
    sensor_result: CropHealthAssessment | None = None
    for z in zones:
        is_sensor = device_coords is not None and point_in_polygon(
            device_coords[0], device_coords[1], z.geometry
        )
        a = _mk_assessment(z)
        # Everything this path does not resolve per zone is the parcel's value; written
        # explicitly because the upsert merges and would keep the daily run's labels.
        used_fidelity: dict[str, str] = {}
        # The zone's weather source is the same as in the scheduled run (crossed terrain units).
        from app.services.zone_inputs import zone_meteo_ctx
        zone_ctx = zone_meteo_ctx(z, now)
        zone_meteo = await resolve_meteo_context(
            effective_parcel, tenant_id,
            sensor_ctx=air_sensor_ctx,
            instant_sensor_ctx=instant_ctx,
            zone_ctx=zone_ctx,
            weather_map_fn=_weather_map_meteo,
            regional_fn=_regional_meteo,
        )
        zone_weather = _snapshot_from_meteo(zone_meteo)
        try:
            await _run_engines(
                a,
                metric_type=metric_type if is_sensor else "",
                weather=zone_weather,
                phenology=phenology,
                redis_state=redis_state if is_sensor else None,
                entity_id=entity_id if is_sensor else effective_parcel,
                effective_parcel=effective_parcel,
                tenant_id=tenant_id,
                species=species,
                crop_context=crop_context,
                variety_name=variety_name,
                gdd=gdd,
                soil=soil,
                root_depth_mm=root_depth_mm,
                parcel_balance=parcel_balance,
                now=now,
                stage_table=stage_table,
                season_start=season_start,
                publish=False,
                daily_shade=daily_shade,
                shade_observed_at=shade_observed_at,
                et0_fidelity=et0_fidelity,
                sensor_context=sensor_context if is_sensor else None,
                fidelity_out=used_fidelity,
                day_store=redis_state,
            )
        except Exception as exc:
            logger.warning("trigger: zone %s failed for %s — skipped: %s", z.zone_id, effective_parcel, exc)
            continue
        a.input_fidelity = {
            "meteo": (
                "iot_sensor" if is_sensor and meteo.fidelity.get("air_temp_c") == "iot_sensor"
                else "zone_specific" if zone_ctx else "parcel_inherited"
            ),
            "gdd": "parcel_inherited",
            "ndvi": "parcel_inherited",
            "sar": "parcel_inherited",
            "soil": "parcel_inherited",
            "twi": "parcel_inherited",
            "balance": "parcel_inherited" if parcel_balance is not None else "unavailable",
            **{k: v for k, v in used_fidelity.items() if v in _KNOWN_FIDELITIES},
        }
        zone_results.append(a)
        if is_sensor and sensor_result is None:
            sensor_result = a

    if not zone_results:
        logger.warning("trigger: all zones failed for %s — no assessment", effective_parcel)
        return None

    rollup = _aggregate_rollup(effective_parcel, zone_results, zone_weights(zones))
    attach_soil_suitability(rollup, crop_context)
    # Water stress is parcel-level: computed once here, carried by the rollup only.
    rollup.water_stress, rollup.under_panel_water_stress = await _resolve_both_water_stress(
        redis_state, tenant_id, effective_parcel, soil, depletion_p,
        rollup.soil_water_balance, model_fidelity, now_ts, daily_shade, root_depth_mm,
        shade_observed_at,
    )
    _refresh_rollup_level(rollup, phenology, zone_results, parcel_gdd=gdd, stage_table=stage_table)
    _apply_parcel_balance_to_zones(zone_results, rollup, phenology)
    for a in zone_results:
        await _publish_assessment(a.to_zone_ngsi_ld(), tenant_id)
    rollup_entity = rollup.to_ngsi_ld()
    if await _publish_assessment(rollup_entity, tenant_id):
        await _clear_stale_water_stress(
            rollup_entity, tenant_id, stage_table=stage_table,
            mds_unstated=(
                sensor_result is not None and rollup.mds is None
                and _mds_unstated(metric_type, sensor_context, sensor_result)
            ),
        )
    # Preserve the sensor-path derived events + parent aggregation on the rollup.
    await _emit_assessment_side_effects(
        rollup, tenant_id, now, rollup.phenology_stage
    )
    return rollup


async def _run_engines(
    assessment: CropHealthAssessment,
    *,
    metric_type: str,
    weather,
    phenology,
    redis_state,
    entity_id: str,
    effective_parcel: str,
    tenant_id: str,
    species: str,
    crop_context,
    variety_name,
    gdd,
    soil,
    root_depth_mm: float,
    now: datetime,
    stage_table: StageTable | dict[str, tuple[float, float]] | None = None,
    publish: bool = True,
    daily_shade: float | None = None,
    shade_observed_at: datetime | None = None,
    et0_fidelity: str = "unavailable",
    parcel_stress: bool = False,
    sensor_context: str | None = None,
    parcel_balance: SoilWaterBalanceResult | None = None,
    zone_urn: str | None = None,
    fidelity_out: dict | None = None,
    wetness_class: str | None = None,
    season_start: str | None = None,
    day_store=None,
) -> CropHealthAssessment:
    """Shared engine-fusion core.

    Runs the biophysical/epidemiological engines against the pre-built
    ``assessment`` using the resolved context (weather snapshot, phenology
    params, soil, GDD, Redis sliding windows). Fuses results, classifies
    severity/action, publishes to Orion-LD, emits platform events and
    aggregates the parent parcel. Behaviour is identical to the legacy inline
    block in ``trigger`` — extracted verbatim so both the sensor path and the
    parcel-centric ``compute_assessment`` share one implementation.

    Sensorless callers pass ``entity_id == effective_parcel`` (no device);
    metric-gated branches simply do not fire, which is the intended degraded
    behaviour for a parcel with no IoT sensors.

    ``sensor_context == UNDER_PANEL`` means the triggering device sits under a
    panel: it feeds only the under-panel index (and shade), so the per-device
    leaf-temperature, trunk-diameter and soil pass-through branches are skipped.

    ``parcel_balance`` is the parcel's daily soil water balance (stepped once per
    closed day by the scheduled run); this function never steps it.

    ``day_store`` (Redis) keeps the day's sensor CWSI per parcel/zone and the day's
    NDVI season series; None disables both (no CWSI from earlier calls).
    """
    from_under_panel = sensor_context == UNDER_PANEL

    # ── 1b. Authoritative phenology stage (shared by BOTH write paths) ────
    # When GDD and the full ordered stage table are available, the current
    # stage is derived from GDD — deterministic regardless of which path
    # (sensor webhook vs scheduled compute) writes the daily-keyed entity.
    stage_table = {} if stage_table is None else stage_table
    # Only a GDD-derived stage may select a CWSI baseline; without GDD it stays None.
    gdd_stage: str | None = None
    if gdd is not None and stage_table:
        gdd_stage = derive_stage_from_gdd(gdd, stage_table)
        assessment.phenology_stage = gdd_stage

    # ── 2. Execute engines ───────────────────────────────────────────────

    # CWSI from a published VPD-dependent baseline (IR leaf-temperature sensor).
    # No water_stress_reference / baseline / RH / longitude -> no CWSI (Ks is the fallback).
    if (
        metric_type == MetricType.LEAF_TEMPERATURE.value
        and weather
        and weather.instantaneous.get("rh_pct")  # no instantaneous RH, no VPD, no CWSI
        and not from_under_panel
    ):
        readings = await redis_state.get_window(entity_id, "leafTemperature", hours=1)
        if readings:
            assessment.cwsi = await _ir_cwsi_from_baseline(
                readings,
                weather=weather,
                phenology=phenology,
                stage=gdd_stage,
                cultivar=variety_name,
                tenant_id=tenant_id,
                parcel_id=effective_parcel,
                now=now,
            )

    # The day's CWSI: this call's result joins the day's; a call without one reads the
    # day's median, so the level does not flip to the balance on the next webhook.
    assessment.cwsi = await _day_cwsi(
        day_store, tenant_id, effective_parcel, assessment.zone_id, now, assessment.cwsi,
    )

    # Satellite LST path: disabled in phase 1. Landsat LST has no per-pixel hourly
    # meteo or scene time, so a VPD-dependent baseline cannot be applied honestly.
    if assessment.cwsi is None:
        logger.debug(
            "CWSI satellite skipped: phase 2 (per-pixel hourly meteo and Landsat scene time)"
            " tenant=%s parcel=%s", tenant_id, effective_parcel,
        )

    # MDS (triggered by trunk diameter dendrómetro)
    if metric_type == MetricType.TRUNK_DIAMETER.value and not from_under_panel:
        readings = await redis_state.get_window(entity_id, "trunkDiameter", hours=MDS_FETCH_HOURS)
        now_s = time.time()  # the sliding window reads against the same clock
        assessment.mds = calculate_mds_from_readings(readings, mds_ref=phenology.mds_ref, now=now_s)
        if assessment.mds is None and readings and phenology.mds_ref is not None:
            _log_mds_not_covered(readings, tenant_id, entity_id, now_s)
        elif assessment.mds is not None:
            _mds_window_recovered(tenant_id, entity_id)

    # Soil water balance: the parcel's daily state, stepped by the scheduled run.
    swb = parcel_balance
    depletion_p = _resolve_depletion_fraction(crop_context)
    if swb is not None:
        assessment.soil_water_balance = swb
        assessment.soil_properties = soil if soil.has_data else None

        # Backward-compatible water_balance field: only with the day's real rain and ETc.
        if swb.day_flows_known:
            from app.schemas import WaterBalanceResult
            assessment.water_balance = WaterBalanceResult(
                balance_mm=round(swb.sw_mm - swb.awc_mm, 2),
                precip_mm=round(swb.inflow_mm, 2),
                etc_mm=round(swb.etc_mm, 2),
                kc=assessment.kc,
                deficit=swb.stress_level != "none",
            )

        # Waterlogging risk (uses excess from water balance)
        if swb.excess_mm > 0:
            from app.engines.waterlogging_risk import waterlogging_risk as wl_risk
            wlr = wl_risk(
                excess_mm=swb.excess_mm,
                ksat_mm_h=soil.ksat_mm_h,
                scs_group=soil.scs_hydrologic_group,
                wetness_class=wetness_class,
            )
            assessment.waterlogging_risk = wlr

    # Shade-aware water stress index (parcel-level; zones never carry it).
    if parcel_stress:
        (
            assessment.water_stress,
            assessment.under_panel_water_stress,
        ) = await _resolve_both_water_stress(
            redis_state, tenant_id, effective_parcel, soil, depletion_p, swb,
            et0_fidelity, _now_ts(), daily_shade, root_depth_mm, shade_observed_at,
        )

    # The single water-stress level: sensor CWSI, else the Ks index, else no_data;
    # the GDD stage's published flags may turn it into not_needed or add an RDI note.
    _ref = getattr(phenology, "water_stress_reference", None) if phenology else None
    _stage_flags, assessment.water_stress_phase_basis = await _resolve_stage_flags(
        _ref, gdd_stage, stage_table, tenant_id=tenant_id, parcel_id=effective_parcel,
        zone_urn=zone_urn, season_start=season_start or assessment.season_start, now=now,
        cache=day_store,
    )
    assessment.water_stress_stage_flags = _stage_flags
    assessment.water_stress_indicator = resolve_indicator(
        assessment.cwsi, assessment.water_stress, _stage_flags, reference=_ref,
    )

    # Thermal stress (triggered by leaf temperature or opportunistically with weather)
    if weather:
        try:
            from app.engines.thermal_stress import evaluate_thermal_stress
            leaf_temp = None
            if metric_type == MetricType.LEAF_TEMPERATURE.value:
                readings = await redis_state.get_window(entity_id, "leafTemperature", hours=1)
                if readings:
                    leaf_temp = readings[-1].value
            tr = evaluate_thermal_stress(
                leaf_temp=leaf_temp,
                air_temp=weather.temp_air,
                fidelity="onsite_uncalibrated" if leaf_temp is not None else "regional_proxy",
            )
            if tr is not None:
                assessment.thermal = ThermalStressResult(
                    condition=tr.condition,
                    severity=tr.severity,
                    data_fidelity=tr.data_fidelity,
                )
        except Exception as exc:
            logger.warning("pipeline: thermal stress evaluation failed for parcel %s — skipped: %s", effective_parcel, exc)

    # Vigor (opportunistic — fetches latest vegetation index for the parcel)
    ndvi_val = None
    try:
        from app.engines.vigor import evaluate_vigor
        ndvi_val, ndvi_fid = await _fetch_parcel_ndvi(effective_parcel, tenant_id, zone_urn)
        if fidelity_out is not None:
            fidelity_out["ndvi"] = ndvi_fid
        if ndvi_val is not None or assessment.cwsi is not None:
            cwsi_val = assessment.cwsi.cwsi if assessment.cwsi else None
            stage_name = phenology.stage if phenology else "vegetative"
            vr = evaluate_vigor(
                # NDVI only, as on the parcel path: the engine normalises every index
                # with the NDVI scale, so a zone's EVI/SAVI/GNDVI/NDRE would read falsely low.
                ndvi=ndvi_val,
                cwsi=cwsi_val,
                stage=stage_name,
                fidelity="onsite_uncalibrated" if ndvi_val is not None else "modeled_opendata",
            )
            assessment.vigor = VigorResultSchema(
                vigor_index=vr.vigor_index,
                growth_anomaly=vr.growth_anomaly,
                index_used=vr.index_used,
                condition=vr.condition,
                data_fidelity=vr.data_fidelity,
            )
    except Exception as exc:
        logger.warning("pipeline: vigor evaluation failed for parcel %s — skipped: %s", effective_parcel, exc)

    # ── 2.4 Soil sensor readings (pass-through, no engine) ────────────
    soil_ph_val = None
    soil_ec_val = None
    soil_moisture_val = None
    soil_temp_val = None

    if not from_under_panel and metric_type in (
        MetricType.SOIL_PH.value,
        MetricType.SOIL_EC.value,
        MetricType.SOIL_MOISTURE.value,
        MetricType.SOIL_TEMPERATURE.value,
    ):
        readings = await redis_state.get_window(entity_id, metric_type, hours=1)
        if readings:
            latest = readings[-1].value
            if metric_type == MetricType.SOIL_PH.value:
                soil_ph_val = latest
            elif metric_type == MetricType.SOIL_EC.value:
                soil_ec_val = latest
            elif metric_type == MetricType.SOIL_MOISTURE.value:
                soil_moisture_val = latest
            elif metric_type == MetricType.SOIL_TEMPERATURE.value:
                soil_temp_val = latest

    # ── 2.5 VHI/ASIS Engine (Agricultural Drought Early Warning) ────────
    try:
        from datetime import datetime as dt
        from app.engines.vhi_asis import evaluate_vhi
        from app.schemas import VHIResult as VHIResultSchema
        from app.services.landsat_lst_client import LandsatTirsClient
        from app.services.context_client import get_ndvi_climatology

        temp_actual = None
        temp_source = "none"
        fidelity = "none"

        if assessment.cwsi and assessment.cwsi.temp_canopy is not None:
            temp_actual = assessment.cwsi.temp_canopy
            temp_source = "iot_canopy"
            fidelity = "onsite_calibrated"
        elif soil_temp_val is not None:
            temp_actual = soil_temp_val
            temp_source = "iot_soil"
            fidelity = "onsite_calibrated"
        else:
            lst_val = await _fetch_parcel_lst(effective_parcel, tenant_id)
            if lst_val is not None:
                temp_actual = lst_val
                temp_source = "satellite_lst"
                fidelity = "modeled_opendata"
            elif weather and weather.temp_air is not None:
                temp_actual = weather.temp_air
                temp_source = "weather_proxy"
                fidelity = "regional_proxy"
            else:
                coords = await context_client._resolve_parcel_coords(
                    effective_parcel, tenant_id,
                )
                if coords:
                    tirs_client = LandsatTirsClient()
                    lst_direct = await tirs_client.get_latest_lst(coords[0], coords[1])
                    if lst_direct is not None:
                        temp_actual = lst_direct
                        temp_source = "landsat_tirs"
                        fidelity = "modeled_opendata"

        temp_min_hist = 10.0
        temp_max_hist = 45.0
        lst_climo_reliable = False

        # Resolve crop EPPO for filtered NDVI climatology
        eppo_for_climo = None
        if crop_context and crop_context.crop and crop_context.crop.eppo:
            eppo_for_climo = crop_context.crop.eppo

        current_month = dt.now(timezone.utc).month

        # LST climatology for TCI temperature bounds
        try:
            from app.services.context_client import get_lst_climatology
            lst_climo = await get_lst_climatology(
                parcel_id=effective_parcel,
                tenant_id=tenant_id,
                target_month=current_month,
            )
            if lst_climo.get("is_reliable") and lst_climo.get("lst_p05") is not None:
                temp_min_hist = lst_climo["lst_p05"]
                temp_max_hist = lst_climo["lst_p95"]
                lst_climo_reliable = True
                logger.info(
                    "LST climatology for %s: p05=%.1f p95=%.1f (n=%d)",
                    effective_parcel, temp_min_hist, temp_max_hist,
                    lst_climo.get("sample_count", 0),
                )
        except Exception as exc:
            logger.warning("LST climatology fetch failed: %s", exc)

        climo = await get_ndvi_climatology(
            parcel_id=effective_parcel,
            tenant_id=tenant_id,
            target_month=current_month,
            eppo_code=eppo_for_climo,
        )

        assessment.vhi_climatology_window = VHIClimatologyWindow(
            period_start=climo.get("period_start"),
            period_end=climo.get("period_end"),
            sample_count=climo["sample_count"],
            filter_criteria=climo["filter_criteria"],
            is_reliable=climo["is_reliable"],
            reason=climo.get("reason"),
            lst_climatology_reliable=lst_climo_reliable,
            lst_sample_count=lst_climo.get("sample_count", 0) if lst_climo_reliable else 0,
        )

        if climo["is_reliable"] and ndvi_val is not None:
            vr = evaluate_vhi(
                ndvi_actual=ndvi_val,
                ndvi_min=climo["ndvi_p05"],
                ndvi_max=climo["ndvi_p95"],
                temp_actual=temp_actual,
                temp_min=temp_min_hist,
                temp_max=temp_max_hist,
                temp_source=temp_source,
                fidelity=fidelity,
            )
            if vr.vhi is not None:
                assessment.vhi = VHIResultSchema(
                    vci=vr.vci,
                    tci=vr.tci,
                    vhi=vr.vhi,
                    asi_pct=vr.asi_pct,
                    tci_source=vr.tci_source,
                    data_fidelity=vr.data_fidelity,
                )
        else:
            logger.info(
                "VHI skipped for parcel %s: climatology unreliable (%s)",
                effective_parcel, climo.get("reason", "unknown"),
            )
    except Exception as e:
        logger.error("VHI engine failed: %s", e)

    # ── 2.6 Compound engines (after individual engines have results) ────
    stage_name = "vegetative"  # safe default for Redis event publishing
    
    # SAR Engine — precedence: satellite SMI > legacy heuristic
    try:
        from app.engines.sar_moisture import evaluate_sar_moisture
        from app.schemas import SARResult as SARResultSchema

        smi_val, smi_fid = await _fetch_parcel_smi(effective_parcel, tenant_id, zone_urn)
        sar_fid = smi_fid
        if smi_val is not None:
            assessment.sar = SARResultSchema(
                surface_moisture_index=round(smi_val, 4),
                data_fidelity="satellite_derived",
            )
        else:
            sar_backscatter, sar_fid = await _fetch_parcel_sar(effective_parcel, tenant_id, zone_urn)
            if sar_backscatter is not None:
                vv, vh = sar_backscatter
                sar_res = evaluate_sar_moisture(
                    species_eppo=species,
                    backscatter_vv=vv,
                    backscatter_vh=vh,
                    fidelity="modeled_opendata",
                )
                assessment.sar = SARResultSchema(
                    is_flooded=sar_res.is_flooded,
                    flood_stage=sar_res.flood_stage,
                    surface_moisture_index=sar_res.surface_moisture_index,
                    waterlogging_risk=sar_res.waterlogging_risk,
                    data_fidelity=sar_res.data_fidelity,
                )
        if fidelity_out is not None:
            fidelity_out["sar"] = sar_fid
    except Exception as e:
        logger.error("SAR engine failed: %s", e)

    try:
        from app.engines.composite import evaluate_composite_stress
        thermal_sev = thermal_stress_severity(assessment.thermal)
        vigor_idx = assessment.vigor.vigor_index if assessment.vigor else None
        mds_ratio_val = assessment.mds.ratio if assessment.mds else None
        wb_mm = assessment.water_balance.balance_mm if assessment.water_balance else None
        cwsi_val = assessment.cwsi.cwsi if assessment.cwsi else None
        stage_name = phenology.stage if phenology else "vegetative"
        # Build Ky map from crop-context if available
        ky_by_stage = None
        if crop_context and crop_context.phenology and crop_context.phenology.stage and crop_context.phenology.ky is not None:
            ky_by_stage = {crop_context.phenology.stage: crop_context.phenology.ky}
        assessment.composite_stress = evaluate_composite_stress(
            cwsi=cwsi_val, mds_ratio=mds_ratio_val, water_balance_mm=wb_mm,
            thermal_severity=thermal_sev, vigor_index=vigor_idx,
            stage=stage_name,
            ky_override=ky_by_stage,
            water_stress_index=assessment.water_stress.index if assessment.water_stress else None,
            rainfed=assessment.irrigation_regime == "rainfed",
            fidelity=assessment.cwsi.data_fidelity if assessment.cwsi else assessment.data_fidelity,
            water_not_needed=(
                assessment.water_stress_indicator is not None
                and assessment.water_stress_indicator.level == "not_needed"
            ),
        )
    except Exception as exc:
        logger.warning("pipeline: composite stress evaluation failed for parcel %s — skipped: %s", effective_parcel, exc)

    try:
        from app.engines.yield_gap import evaluate_yield_gap

        _cwsi = assessment.cwsi.cwsi if assessment.cwsi else None
        if _cwsi is not None:
            stage_name = phenology.stage if phenology else "vegetative"
            # Utilization % only: kg/ha come from bioorch's in-season forecast.
            assessment.yield_gap = evaluate_yield_gap(
                cwsi_by_stage={stage_name: _cwsi},
                ky_by_stage={stage_name: phenology.ky if phenology and hasattr(phenology, 'ky') else 0.45},
            )
    except Exception as e:
        logger.error("Yield gap evaluation failed: %s", e)

    try:
        from app.engines.phenology_progress import evaluate_phenology_progress
        if gdd is not None and stage_table:
            # Declared stage drives deviation (ahead/behind vs declared); fall
            # back to the GDD-derived stage when no declared stage is available.
            declared_stage = (
                phenology.stage if (phenology and phenology.stage)
                else derive_stage_from_gdd(gdd, stage_table)
            )
            assessment.phenology_progress = evaluate_phenology_progress(
                gdd_accumulated=gdd,
                current_stage=declared_stage,
                stage_gdd_thresholds=stage_table,
            )
    except Exception as exc:
        logger.warning("pipeline: phenology progress evaluation failed for parcel %s — skipped: %s", effective_parcel, exc)

    # WUE (after composite stress and yield gap, needs NDVI integral + irrigation data)
    try:
        from app.engines.wue import evaluate_wue
        # The NDVI of the vigour step above: one fetch per assessment.
        irrigation_mm = None
        irrigation_source = "none"
        try:
            irr_readings = await redis_state.get_window(entity_id, "irrigationVolume", hours=24)
            if irr_readings:
                irrigation_mm = sum(r.value for r in irr_readings)
                irrigation_source = "measured_flow"
        except Exception as exc:
            logger.warning("pipeline: WUE redis irrigationVolume read failed for entity %s — skipped: %s", entity_id, exc)
        if irrigation_source == "none":
            try:
                declared = await redis_state.get_latest(entity_id, "declaredIrrigation")
                if declared and declared.value:
                    irrigation_mm = declared.value
                    irrigation_source = "declared_volume"
            except Exception as exc:
                logger.warning("pipeline: WUE redis declaredIrrigation read failed for entity %s — skipped: %s", entity_id, exc)
        assessment.wue = evaluate_wue(
            ndvi_integrated=ndvi_val,
            irrigation_applied_mm=irrigation_mm,
            irrigation_source=irrigation_source,
            previous_wue=None,
            fidelity="onsite_uncalibrated" if irrigation_source == "measured_flow" else "regional_proxy",
        )
    except Exception as exc:
        logger.warning("pipeline: WUE evaluation failed for parcel %s — skipped: %s", effective_parcel, exc)

    # ── 2.7 Compaction Risk (cross-module, opportunistic) ────────
    try:
        from app.engines.compaction_risk import evaluate_compaction_risk
        from app.services.context_client import get_soil_susceptibility, get_multiyear_vigor_anomaly
        soil_susc = await get_soil_susceptibility(effective_parcel, tenant_id)
        # The soil module can return the key with no score: no score, no risk.
        if soil_susc and (soil_susc.get("overall_score") or 0) > 25:
            moisture_pct = soil_moisture_val
            sw_stress = (
                assessment.soil_water_balance.stress_level
                if hasattr(assessment, 'soil_water_balance')
                and assessment.soil_water_balance
                else None
            )
            # Phase 3: Multi-year vigor analysis
            multiyear = await get_multiyear_vigor_anomaly(
                effective_parcel, tenant_id, seasons=3
            )
            from app.schemas import CompactionRiskResult
            engine_result = evaluate_compaction_risk(
                soil_susceptibility_score=soil_susc["overall_score"],
                soil_susceptibility_class=soil_susc["overall_class"],
                soil_moisture_pct=moisture_pct,
                soil_moisture_stress=sw_stress,
                vigor_anomaly_multiyear=multiyear["avg_anomaly"] if multiyear else None,
                vigor_anomaly_years=multiyear["seasons_analyzed"] if multiyear else 0,
                traffic_intensity=None,          # Phase 4
                fidelity=assessment.data_fidelity if hasattr(assessment, 'data_fidelity') else "regional_proxy",
            )
            assessment.compaction_risk = CompactionRiskResult(
                risk_level=engine_result.risk_level,
                risk_score=engine_result.risk_score,
                susceptibility_score=engine_result.susceptibility_score,
                contributing_factors=engine_result.contributing_factors,
                moisture_warning=engine_result.moisture_warning,
                vigor_concern=engine_result.vigor_concern,
                traffic_exposure=engine_result.traffic_exposure,
                advisory=engine_result.advisory,
                requires_field_verification=engine_result.requires_field_verification,
                data_fidelity=engine_result.data_fidelity,
            )

            # Phase 4c: check for penetrometer ground truth
            from app.services.context_client import get_penetrometer_data
            penetrometer = await get_penetrometer_data(effective_parcel, tenant_id)
            if penetrometer and penetrometer.get("available"):
                assessment.compaction_risk.requires_field_verification = False
                assessment.compaction_risk.data_fidelity = "onsite_calibrated"
                assessment.compaction_risk.contributing_factors.append(
                    f"penetrometer_verified_{penetrometer['point_count']}p"
                )
    except Exception as exc:
        logger.warning("pipeline: compaction risk evaluation failed for parcel %s — skipped: %s", effective_parcel, exc)

    assessment.data_fidelity = _resolve_data_fidelity(assessment)

    # Soil physical properties — unconditional (not weather-dependent).
    if soil is not None and soil.has_data:
        assessment.soil_properties = soil

    # Soil sensor pass-through values
    assessment.soil_ph = (
        soil_ph_val
        if soil_ph_val is not None
        else (soil.ph if soil is not None and soil.has_data else None)
    )
    assessment.soil_ec = soil_ec_val
    assessment.soil_moisture_pct = soil_moisture_val
    assessment.soil_temperature_c = soil_temp_val

    # ── 3. Fuse and classify ─────────────────────────────────────────────
    assessment.overall_severity = _determine_overall_severity(assessment)
    assessment.recommended_action = _determine_action(
        assessment.overall_severity, assessment.irrigation_regime,
    )

    # ── 4. Publish ───────────────────────────────────────────────────────
    # When ``publish`` is False the caller (compute_assessment) owns the Orion
    # write via ``_publish_assessment`` — avoid double-publishing here.
    if publish:
        published = await publish_assessment(assessment, tenant_id)
        if published and parcel_stress:
            await _clear_stale_water_stress(
                assessment.to_ngsi_ld(), tenant_id, stage_table=stage_table,
                mds_unstated=_mds_unstated(metric_type, sensor_context, assessment),
            )
        if published:
            logger.info(
                "Assessment published: parcel=%s severity=%s action=%s",
                effective_parcel,
                assessment.overall_severity.value,
                assessment.recommended_action.value,
            )
        else:
            logger.warning("Failed to publish assessment for parcel=%s", effective_parcel)

    # ── 5/6. Event bus + parent aggregation (sensor-publish side-effects) ──
    # Skipped when ``publish`` is False; compute_assessment owns its own write
    # and emits no derived events for the daily snapshot path. The zonal sensor
    # rollup re-uses this helper so the webhook path keeps emitting them.
    if publish:
        await _emit_assessment_side_effects(
            assessment, tenant_id, now, stage_name if stage_table else None)

    return assessment


async def _emit_assessment_side_effects(
    assessment: CropHealthAssessment,
    tenant_id: str,
    now: datetime,
    stage_name: str | None,
) -> None:
    """Platform event-bus publish + parent-parcel composite aggregation.

    Extracted verbatim from the sensor-publish tail of ``_run_engines`` so the
    zonal sensor rollup can emit the same derived events. Best-effort: every
    failure is logged and swallowed (fail-safe).
    """
    effective_parcel = assessment.parcel_id
    # ── 5. Publish to platform event bus ─────────────────────────────
    # The single water-stress level travels with the events (additive keys).
    indicator = getattr(assessment, "water_stress_indicator", None)
    water_fields = {
        "water_stress_level": indicator.level if indicator else "no_data",
        "water_stress_method": indicator.method if indicator else "none",
        "water_stress_phase_note": indicator.phase_note if indicator else None,
    }
    try:
        event = {
            "event_type": "crop.assessment.completed",
            "tenant_id": tenant_id,
            "parcel_id": effective_parcel,
            "stage": stage_name,
            "cwsi": assessment.cwsi.cwsi if assessment.cwsi else None,
            "mds_severity": assessment.mds.severity.value if assessment.mds else None,
            "overall_severity": assessment.overall_severity.value,
            "recommended_action": assessment.recommended_action.value,
            "phenology_source": assessment.phenology_source,
            **water_fields,
            "timestamp": now.isoformat(),
        }
        await _publish_redis_event("crop:events", event)

        if assessment.overall_severity.value in ("HIGH", "CRITICAL"):
            breach = {
                "event_type": "crop.stress.breach",
                "tenant_id": tenant_id,
                "parcel_id": effective_parcel,
                "stage": stage_name,
                "overall_severity": assessment.overall_severity.value,
                "recommended_action": assessment.recommended_action.value,
                **water_fields,
                "timestamp": now.isoformat(),
            }
            await _publish_redis_event("crop:events", breach)
    except Exception as exc:
        logger.warning("pipeline: redis event publish failed for parcel %s — event dropped: %s", effective_parcel, exc)

    # ── 6. Aggregate parent parcel if this is a child (off by default) ──
    if not get_settings().parent_composite_enabled:
        return
    try:
        from nkz_platform_sdk.orion import OrionClient
        _settings = get_settings()
        _client = OrionClient(
            tenant_id,
            base_url=_settings.orion_ld_url,
            context_url=_settings.orion_ld_context,
        )
        try:
            _entity = await _client.get_entity(
                f"urn:ngsi-ld:AgriParcel:{effective_parcel}",
                options="keyValues",
            )
        finally:
            await _client.close()
        _parent = _entity.get("hasAgriParcel")
        if isinstance(_parent, dict):
            _parent_id = _parent.get("object")
        else:
            _parent_id = _parent
        if _parent_id and "AgriParcel" in str(_parent_id):
            await _aggregate_parent_composite(
                _parent_id, tenant_id, now,
            )
    except Exception as exc:
        logger.warning("pipeline: parent composite aggregation failed for parcel %s — skipped: %s", effective_parcel, exc)


async def _publish_assessment(entity: dict, tenant_id: str) -> bool:
    """Upsert an already-serialised CropHealthAssessment entity to Orion-LD.

    Thin wrapper around the SDK ``OrionClient.upsert_entities_batch`` so the
    parcel-centric path has a single monkeypatchable publish seam. Mirrors the
    fail-safe behaviour of ``fiware_publisher.publish_assessment``.
    """
    if not tenant_id:
        logger.warning("_publish_assessment called without tenant_id; skipping")
        return False
    try:
        from app.config import get_settings
        from nkz_platform_sdk.orion import OrionClient

        settings = get_settings()
        client = OrionClient(
            tenant_id,
            base_url=settings.orion_ld_url,
            context_url=settings.orion_ld_context,
        )
        try:
            result = await client.upsert_entities_batch([entity])
        finally:
            await client.close()
        errors = result.get("errors") or []
        if errors:
            logger.error("Orion-LD upsert errors for %s: %s", entity.get("id"), errors[:3])
            return False
        logger.info("Published CropHealthAssessment %s", entity.get("id"))
        return True
    except Exception as exc:  # noqa: BLE001 — fail-safe
        logger.error("_publish_assessment failed for %s: %s", entity.get("id"), exc)
        return False


async def _weather_map_meteo(parcel_id: str, tenant_id: str) -> dict:
    """Parcel-level meteo from the weather-map module (fail-safe {}).

    Live contract (verified 2026-06-20 against weather-map-backend:8080):
    - GET /api/weather-map/stats/{parcel_urn}?metrics=<csv>, X-Tenant-ID header required.
    - Valid metric names: temperature_avg, temperature_min, solar_radiation, eto,
      water_balance, frost_risk, soil_moisture. NO humidity metric exists.
    - Response: {"error"?, "metrics": {name: {"mean", "min", "max", ...}}, "parcel_id", ...}.
      When no COG tiles exist for the parcel: {"error": "No COG data available", "metrics": {}}.
    Maps: air_temp_c <- temperature_avg.mean ; et0_mm <- eto.mean. rh_pct is not
    available from weather-map (resolver leaves it to the regional/unavailable tier).
    """
    try:
        from app.config import get_settings
        settings = get_settings()
        if not settings.weather_map_url:
            return {}
        # weather-map resolves the parcel geometry from Orion by its full URN.
        parcel_urn = parcel_id if parcel_id.startswith("urn:") else f"urn:ngsi-ld:AgriParcel:{parcel_id}"
        # weather-map requires X-Tenant-ID and X-User-ID, and verifies the
        # tenant with the module signature (no user token).
        headers = {}
        if tenant_id:
            headers = {"X-Tenant-ID": tenant_id, "X-User-ID": "crop-health-worker"}
            secret = _hmac_secret()
            if secret:
                headers["X-Auth-Signature"] = generate_hmac_signature(secret, "", tenant_id)
            else:
                logger.warning("_weather_map_meteo: signing secret unset — request goes unsigned")
        async with __import__("httpx").AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{settings.weather_map_url}/api/weather-map/stats/{parcel_urn}",
                params={"metrics": "temperature_avg,eto"},
                headers=headers,
            )
            if resp.status_code != 200:
                return {}
            data = resp.json() or {}
    except Exception as exc:  # noqa: BLE001 — fail-safe
        logger.warning("_weather_map_meteo: failed for %s: %s", parcel_id, exc)
        return {}

    metrics = data.get("metrics") or {}  # empty when error/"No COG data available"

    def _mean(name: str):
        m = metrics.get(name)
        if isinstance(m, dict):
            v = m.get("mean", m.get("value"))
            if v is not None:
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None
        return None

    out: dict = {}
    air = _mean("temperature_avg")
    et0 = _mean("eto")
    if air is not None:
        out["air_temp_c"] = air
    if et0 is not None:
        out["et0_mm"] = et0
    return out


def _snapshot_from_meteo(meteo) -> WeatherSnapshot | None:
    """Weather for the engines from the resolved parcel meteo; None without air temperature."""
    if meteo.air_temp_c is None:
        return None
    return WeatherSnapshot(
        temp_air=meteo.air_temp_c,
        humidity_pct=meteo.rh_pct,
        precip_mm=0.0,
        eto_mm=meteo.et0_mm if meteo.et0_mm is not None else 0.0,
        radiation_wm2=getattr(meteo, "solar_radiation_wm2", None),
        fidelity=dict(getattr(meteo, "fidelity", {}) or {}),
        observed_at_ts=dict(getattr(meteo, "observed_at_ts", {}) or {}),
        instantaneous=dict(getattr(meteo, "instantaneous", {}) or {}),
    )


def _parse_observed_ts(value) -> float | None:
    """Epoch seconds from a keyValues ISO-8601 dateObserved (or NGSI DateTime); None if unusable."""
    if isinstance(value, dict):
        value = value.get("@value", value.get("value"))
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


async def _fetch_zone_daily(
    parcel_id: str, tenant_id: str, start: date, end: date
) -> dict[str, list[dict]]:
    """Daily per-zone weather series from weather-api ({zone_id: [rows]}, fail-safe {})."""
    try:
        settings = get_settings()
        secret = _hmac_secret()
        if not settings.weather_daily_url or not secret:
            logger.warning("_fetch_zone_daily: weather-api url or signing secret unset — no zone series")
            return {}
        short = parcel_id.split(":")[-1]
        headers = {
            "X-Tenant-ID": tenant_id,
            "X-User-ID": "crop-health-worker",
            "X-Auth-Signature": generate_hmac_signature(secret, "", tenant_id),
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{settings.weather_daily_url}/api/weather/parcel/{short}/zones/daily",
                params={"start": start.isoformat(), "end": end.isoformat()},
                headers=headers,
            )
            if resp.status_code != 200:
                logger.warning("_fetch_zone_daily: HTTP %s for %s", resp.status_code, parcel_id)
                return {}
            zones = (resp.json() or {}).get("zones")
            return zones if isinstance(zones, dict) else {}
    except Exception as exc:  # noqa: BLE001 — fail-safe
        logger.warning("_fetch_zone_daily: failed for %s: %s", parcel_id, exc)
        return {}


async def _regional_meteo(parcel_id: str, tenant_id: str) -> dict:
    """Regional fallback meteo from Orion WeatherObserved (fail-safe {}).

    Queries the latest WeatherObserved for this parcel via Orion-LD. Without one
    linked to the parcel it falls back to the tenant's latest; ``parcel_linked`` says
    which (the CWSI accepts only a linked observation; other users keep the fallback).
    Falls back to {} when no data exists or Orion is unreachable.
    """
    try:
        # NOTE: using raw httpx because OrionClient.query_entities does not
        # expose orderBy. The HTTP call uses canonical FIWARE headers
        # (NGSILD-Tenant + Link for context expansion) — same as SDK does.
        import httpx as _httpx
        from app.config import get_settings
        settings = get_settings()
        parcel_urn = parcel_id if parcel_id.startswith("urn:") else f"urn:ngsi-ld:AgriParcel:{parcel_id}"
        link_hdr = f'<{settings.orion_ld_context}>; rel="http://www.w3.org/ns/json-ld#context"; type="application/ld+json"'
        headers = {"NGSILD-Tenant": tenant_id, "Accept": "application/json", "Link": link_hdr}
        base = settings.orion_ld_url

        async with _httpx.AsyncClient(timeout=8.0) as cl:
            # Try finding by relationship first, ordered by most recent
            rel_q = f'(refAgriParcel=="{parcel_urn}"|hasAgriParcel=="{parcel_urn}")'
            resp = await cl.get(
                f"{base}/ngsi-ld/v1/entities",
                params={"type": "WeatherObserved", "q": rel_q,
                        "limit": 5, "options": "keyValues",
                        "orderBy": "!dateObserved", "local": "true"},
                headers=headers,
            )
            entities = resp.json() if resp.status_code == 200 else []
            linked = bool(entities)
            # Fallback: latest WeatherObserved in the tenant
            if not entities:
                resp = await cl.get(
                    f"{base}/ngsi-ld/v1/entities",
                    params={"type": "WeatherObserved",
                            "limit": 5, "options": "keyValues",
                            "orderBy": "!dateObserved", "local": "true"},
                    headers=headers,
                )
                entities = resp.json() if resp.status_code == 200 else []

        # Skip closed-day entities (dailySummary true): the water balance wants
        # the running station; keyValues makes dailySummary a bare bool (#1043).
        # Entities without the attribute are pre-migration running stations.
        entities = [e for e in entities if e.get("dailySummary") is not True]
        if not entities:
            return {}

        wo = entities[0]
        out: dict = {"parcel_linked": linked}
        # The platform context maps temperature/airTemperature (and
        # humidity/relativeHumidity) to one IRI; compaction picks either alias.
        temp = wo.get("temperature")
        if temp is None:
            temp = wo.get("airTemperature")
        if temp is not None:
            try:
                out["air_temp_c"] = float(temp)
            except (TypeError, ValueError):
                pass
        et0 = wo.get("et0")
        if et0 is not None:
            try:
                out["et0_mm"] = float(et0)
            except (TypeError, ValueError):
                pass
        rh = wo.get("relativeHumidity")
        if rh is None:
            rh = wo.get("humidity")
        if rh is not None:
            try:
                out["rh_pct"] = float(rh)
            except (TypeError, ValueError):
                pass
        precip = wo.get("precipitation")
        if precip is not None:
            try:
                out["precip_mm"] = float(precip)
            except (TypeError, ValueError):
                pass
        ghi = wo.get("solarRadiation")
        if ghi is not None:
            try:
                out["solar_radiation_wm2"] = float(ghi)
            except (TypeError, ValueError):
                pass
        observed = _parse_observed_ts(wo.get("dateObserved"))
        if observed is not None:
            out["observed_at_ts"] = observed
        return out
    except Exception as exc:  # noqa: BLE001 -- fail-safe
        logger.warning("_regional_meteo: failed for %s — %s", parcel_id, exc)
        return {}


# Severity ordering for the worst-zone rollup (fail-safe: parcel risk = its
# most-compromised zone). Keys are the Severity enum *values* (uppercase).
_SEV_ORDER = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}


def _sev_rank(assessment: CropHealthAssessment) -> int:
    sev = getattr(assessment.overall_severity, "value", assessment.overall_severity)
    return _SEV_ORDER.get(str(sev), 0)


async def _resolve_device_coords(entity_id: str, tenant_id: str) -> tuple[float, float] | None:
    """Best-effort (lon, lat) of the device/measurement, for zone attribution.

    Reads the entity's ``location`` (Point) from Orion-LD. Returns ``None`` when
    unavailable — the caller then leaves the device's window-engines unattributed
    for that event (zonal mode only; whole-parcel mode never calls this). Richer
    device-location resolution arrives with the QR/GPS onboarding flow.
    """
    try:
        from app.config import get_settings
        from nkz_platform_sdk.orion import OrionClient
        settings = get_settings()
        client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
        try:
            data = await client.get_entity(entity_id, options="keyValues")
        finally:
            await client.close()
        loc = data.get("location") if isinstance(data, dict) else None
        if isinstance(loc, dict):
            if loc.get("type") == "GeoProperty":
                loc = loc.get("value")
            if isinstance(loc, dict) and loc.get("type") == "Point":
                coords = loc.get("coordinates")
                if isinstance(coords, (list, tuple)) and len(coords) >= 2:
                    return (float(coords[0]), float(coords[1]))  # (lon, lat)
    except Exception as exc:
        logger.warning("_resolve_device_coords: failed for %s — None: %s", entity_id, exc)
    return None


_SENSOR_METRICS = {
    MetricType.AIR_TEMPERATURE.value: "air_temp_c",
    MetricType.RELATIVE_HUMIDITY.value: "rh_pct",
    MetricType.SOIL_MOISTURE.value: "soil_moisture",
    MetricType.LEAF_TEMPERATURE.value: "leaf_temp_c",
    MetricType.SOLAR_RADIATION.value: "solar_radiation_wm2",
}
_SENSOR_MAX_AGE_H = 24
_DEVICE_LIST_LIMIT = 1000
# Terrain units must cover at least this share of a zone for it to get zone weather.
_MIN_TERRAIN_COVERAGE = 0.5


def _device_point(device: dict) -> tuple[float, float] | None:
    loc = device.get("location")
    if isinstance(loc, dict) and loc.get("type") == "GeoProperty":
        loc = loc.get("value")
    if isinstance(loc, dict) and loc.get("type") == "Point":
        c = loc.get("coordinates")
        if isinstance(c, (list, tuple)) and len(c) >= 2:
            try:
                return float(c[0]), float(c[1])
            except (TypeError, ValueError):
                return None
    return None


def _controls_parcel(device: dict, parcel_urn: str) -> bool:
    ca = device.get("controlledAsset")
    if isinstance(ca, dict):
        ca = ca.get("object", ca.get("value"))
    items = ca if isinstance(ca, list) else [ca]
    for it in items:
        if isinstance(it, dict):
            it = it.get("object", it.get("value"))
        if it == parcel_urn:
            return True
    return False


def _is_open_field_sensor_of(device: dict, parcel_urn: str, inside: bool) -> bool:
    """Whether the device feeds this parcel's open-field meteo.

    Owned devices follow their owner: a parcel owner counts when it is this parcel,
    a solar-park owner (under-panel) never does. Devices with no stated owner count
    when they sit inside the parcel polygon.
    """
    link = device.get("controlledAsset")
    if parcel_link_targets(link):
        owner = owner_from_link(link)
        if owner is not None:
            context, owner_parcel, _park = owner
            return context == OPEN_FIELD and owner_parcel == parcel_urn
        # A link naming neither a park nor a parcel states no usable owner.
    else:
        for attr in ("hasAgriParcel", "refAgriParcel"):
            target = parcel_link_target(device.get(attr))
            if target:
                return target == parcel_urn
    return inside


async def _list_devices(tenant_id: str) -> list[dict]:
    """The tenant's Devices (one listing); ``[]`` on any failure."""
    try:
        from nkz_platform_sdk.orion import OrionClient

        settings = get_settings()
        client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
        try:
            return await client.query_entities(type="Device", options="keyValues", limit=_DEVICE_LIST_LIMIT) or []
        finally:
            await client.close()
    except Exception as exc:  # noqa: BLE001 -- fail-safe
        logger.warning("_list_devices: failed for %s — []: %s", tenant_id, exc)
        return []


def located_parcel_sensors(devices: list[dict], parcel_id: str, zones: list[Zone]) -> list[dict]:
    """Open-field sensors of the parcel with their position (no readings).

    A device is "inside" the parcel when it falls in any of its zones (they tile it).
    """
    parcel_urn = parcel_id if parcel_id.startswith("urn:") else f"urn:ngsi-ld:AgriParcel:{parcel_id}"
    out: list[dict] = []
    for dev in devices:
        pt = _device_point(dev)
        if pt is None:
            continue
        inside = any(point_in_polygon(pt[0], pt[1], z.geometry) for z in zones)
        if _is_open_field_sensor_of(dev, parcel_urn, inside):
            out.append({"device_id": dev.get("id"), "lon": pt[0], "lat": pt[1]})
    return out


async def _gather_parcel_sensors(
    parcel_id: str, tenant_id: str, *, redis_state=None, parcel_geometry: dict | None = None
) -> list[dict]:
    """Located sensor readings of the parcel, for per-zone consolidation.

    Devices of the tenant inside the parcel polygon, plus devices whose
    ``controlledAsset`` names the parcel. Each item carries the fresh (24 h)
    per-device Redis mean of each metric, flat under the meteo variable names
    (what ``consolidate_sensor_readings`` averages) and under ``readings``.
    Devices without a location get ``lon=lat=None`` and are not attributed to a
    zone. Fail-safe: any error returns ``[]``.
    """
    try:
        from nkz_platform_sdk.orion import OrionClient

        parcel_short = parcel_id.split(":")[-1] if parcel_id.startswith("urn:") else parcel_id
        parcel_urn = parcel_id if parcel_id.startswith("urn:") else f"urn:ngsi-ld:AgriParcel:{parcel_id}"
        if parcel_geometry is None:
            parcel_geometry = await context_client._resolve_parcel_geometry(parcel_short, tenant_id)
        if redis_state is None:
            from app.main import get_redis_state
            redis_state = get_redis_state()

        settings = get_settings()
        client = OrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.orion_ld_context)
        try:
            devices = await client.query_entities(type="Device", options="keyValues", limit=_DEVICE_LIST_LIMIT)
        finally:
            await client.close()
        if devices and len(devices) >= _DEVICE_LIST_LIMIT:
            logger.warning(
                "_gather_parcel_sensors: tenant %s has >= %d Devices; listing truncated, some sensors may be missing",
                tenant_id, _DEVICE_LIST_LIMIT,
            )

        out: list[dict] = []
        for dev in devices or []:
            dev_id = dev.get("id")
            if not dev_id:
                continue
            pt = _device_point(dev)
            inside = bool(pt and parcel_geometry and point_in_polygon(pt[0], pt[1], parcel_geometry))
            if not _is_open_field_sensor_of(dev, parcel_urn, inside):
                continue
            readings: dict[str, float] = {}
            for metric, name in _SENSOR_METRICS.items():
                if not reading_allowed(dev, metric):
                    log_ignored(tenant_id, dev_id, metric, effective_medium(dev, metric))
                    continue
                try:
                    pts = await redis_state.get_window(dev_id, metric, hours=_SENSOR_MAX_AGE_H)
                except Exception as exc:  # noqa: BLE001 — one metric must not sink the rest
                    logger.warning("_gather_parcel_sensors: window %s/%s failed: %s", dev_id, metric, exc)
                    continue
                vals = [p.value for p in pts if math.isfinite(p.value)]
                if vals:
                    readings[name] = sum(vals) / len(vals)
            out.append({
                "device_id": dev_id,
                "lon": pt[0] if pt else None,
                "lat": pt[1] if pt else None,
                "readings": readings,
                **readings,
            })
        return out
    except Exception as exc:  # noqa: BLE001 — fail-safe
        logger.warning("_gather_parcel_sensors: failed for %s — []: %s", parcel_id, exc)
        return []


async def _cross_terrain_weather(
    zones: list[Zone], parcel_id: str, tenant_id: str
) -> dict[str, dict[str, float]]:
    """Fill each zone's weather from the terrain units it overlaps.

    Returns the terrain-unit shares of the zones with enough coverage (those get
    crossed daily series); a zone without enough coverage keeps no zone weather.
    Fail-safe: any error gives no zone weather.
    """
    from app.services.terrain_meteo import apply_terrain_meteo, overlap_fractions

    try:
        units = await fetch_terrain_units(parcel_id, tenant_id)
        if not units:
            return {}

        def _cross() -> dict[str, dict[str, float]]:
            out: dict[str, dict[str, float]] = {}
            for z in zones:
                fr, covered, ha = overlap_fractions(z.geometry, units)
                apply_terrain_meteo(z, units, fr, covered, ha)
                if covered >= _MIN_TERRAIN_COVERAGE and fr:
                    out[z.zone_id] = fr
            return out

        return await asyncio.to_thread(_cross)
    except Exception as exc:  # noqa: BLE001 -- zone weather is optional, the parcel's is used
        logger.warning("_cross_terrain_weather: failed for %s, no zone weather: %s", parcel_id, exc)
        return {}


async def _assess_zone(
    zone: Zone,
    parcel_id: str,
    parcel_short: str,
    tenant_id: str,
    crop_ctx: dict,
    sensor_ctx: dict | None,
    whole: bool,
    parcel_balance: SoilWaterBalanceResult | None = None,
    zone_ctx: dict | None = None,
    gdd_delta: float = 0.0,
    input_fidelity: dict[str, str] | None = None,
    zone_soil: dict | None = None,
    zone_twi: dict | None = None,
    day_store=None,
) -> CropHealthAssessment:
    """Compute one zone's assessment, reusing the existing engine core.

    Crop/GDD/phenology are parcel-level (in ``crop_ctx``); meteo is resolved
    with this zone's (consolidated) ``sensor_ctx``. v1 reuses parcel-level
    NDVI/SAR/soil for every zone (no zonal raster source yet) — the engine core
    fetches those by ``effective_parcel``. ``publish=False`` so this function
    has no Orion/event/parent side-effects (the caller owns writes).
    """
    phenology = crop_ctx["phenology"]
    thresholds = crop_ctx["thresholds"]
    # Parcel GDD stays authoritative; the zone adds its topographic deviation.
    gdd = crop_ctx["gdd"]
    if gdd is not None:
        gdd = max(0.0, gdd + gdd_delta)
    species = crop_ctx["species"]
    variety_name = crop_ctx["variety_name"]
    now = crop_ctx["now"]

    meteo = await resolve_meteo_context(
        parcel_id, tenant_id,
        sensor_ctx=sensor_ctx,
        zone_ctx=zone_ctx,
        weather_map_fn=_weather_map_meteo,
        regional_fn=_regional_meteo,
    )

    weather = _snapshot_from_meteo(meteo)

    assessment = CropHealthAssessment(
        parcel_id=parcel_short,
        assessed_at=now,
        irrigation_regime=crop_ctx.get("irrigation_regime"),
        phenology_source="gdd_derived",
        crop_species=species,
        crop_name=species,
        variety_name=variety_name,
        gdd_accumulated=gdd,
        kc=crop_ctx["kc_value"],
        season_start=crop_ctx["season_start"],
        meteo_fidelity=meteo.dominant_fidelity,
        zone_id=None if whole else zone.zone_id,
        zone_urn=None if whole else zone.urn,
        zone_geometry=None if whole else zone.geometry,
        zone_version=None if whole else zone.zone_version,
        zone_rank=None if whole else zone.zone_rank,
        zone_level=None if whole else zone.zone_level,
    )
    if not whole and zone_twi:
        assessment.twi_mean = zone_twi.get("twiMean")
        assessment.wet_fraction = zone_twi.get("wetFraction")
        assessment.wetness_class = zone_twi.get("wetnessClass")
    used_fidelity: dict[str, str] = {}

    if gdd is not None and thresholds:
        assessment.phenology_stage = derive_stage_from_gdd(gdd, thresholds)
    elif phenology and thresholds:
        assessment.phenology_stage = phenology.stage

    await _run_engines(
        assessment,
        metric_type="",
        weather=weather,
        phenology=phenology,
        redis_state=None,
        entity_id=parcel_short,
        effective_parcel=parcel_short,
        tenant_id=tenant_id,
        species=species,
        crop_context=None,
        variety_name=variety_name,
        gdd=gdd,
        soil=_zone_soil_model(crop_ctx["soil"], None if whole else zone_soil, crop_ctx["root_depth_mm"]),
        root_depth_mm=crop_ctx["root_depth_mm"],
        parcel_balance=parcel_balance,
        now=now,
        stage_table=thresholds,
        publish=False,
        wetness_class=None if whole or not zone_twi else zone_twi.get("wetnessClass"),
        et0_fidelity=meteo.fidelity.get("et0_mm", "unavailable"),
        zone_urn=None if whole else zone.urn,
        fidelity_out=used_fidelity,
        day_store=day_store,
    )
    if not whole:
        # What the engines actually used overrides the optimistic defaults.
        assessment.input_fidelity = {**(input_fidelity or {}), **used_fidelity}
    return assessment


# Only these headline numbers are area-weighted. Ratios, levels, conditions and every
# other field stay the worst zone's by design (a mean of a category has no meaning).
_WEIGHTED_NUMERICS = (
    ("composite_stress", "composite_index"),
    ("cwsi", "cwsi"),
    ("vigor", "vigor_index"),
    ("soil_water_balance", "sw_mm"),
    ("soil_water_balance", "deficit_mm"),
    ("crop_requirements", "water_deficit_mm"),
)


def _weighted_mean(values: list[tuple[float, float]]) -> float | None:
    """Mean of ``(value, weight)`` pairs with the weights renormalised; None if empty."""
    if not values:
        return None
    total = sum(w for _, w in values)
    if total <= 0:
        return sum(v for v, _ in values) / len(values)
    return sum(v * w for v, w in values) / total


def _aggregate_rollup(
    parcel_short: str,
    zone_results: list[CropHealthAssessment],
    weights: dict[str, float] | None = None,
) -> CropHealthAssessment:
    """Parcel rollup of the zone assessments.

    Severity and recommended action come from the worst zone (fail-safe); the
    headline numerics (composite stress, CWSI, vigor, soil water, deficit) are
    the area-weighted mean over the zones that have the value. Every other field
    is the worst zone's. With a single zone the result is that zone, unchanged.
    Returns a copy with zone identity stripped so it serialises as the legacy
    parcel-level ``CropHealthAssessment`` (back-compat).
    """
    worst = max(zone_results, key=_sev_rank)
    rollup = worst.model_copy()
    if len(zone_results) > 1:
        w = weights or {}
        rollup = worst.model_copy(deep=True)
        for obj_name, attr in _WEIGHTED_NUMERICS:
            pairs = []
            for z in zone_results:
                obj = getattr(z, obj_name, None)
                v = getattr(obj, attr, None) if obj is not None else None
                if v is not None:
                    pairs.append((float(v), float(w.get(z.zone_id, 1.0))))
            mean = _weighted_mean(pairs)
            if mean is None:
                continue
            target = getattr(rollup, obj_name, None)
            if target is None:
                # The worst zone lacks the object: borrow it from the first zone that has it.
                donor = next((getattr(z, obj_name) for z in zone_results if getattr(z, obj_name, None) is not None), None)
                if donor is None:
                    continue
                target = donor.model_copy(deep=True)
                setattr(rollup, obj_name, target)
            setattr(target, attr, mean)
    stress = [
        z.composite_stress.composite_index for z in zone_results
        if z.composite_stress is not None and z.composite_stress.composite_index is not None
    ]
    if any(z.zone_id is not None for z in zone_results):
        rollup.worst_zone_id = worst.zone_id
        rollup.worst_zone_rank = worst.zone_rank
        rollup.zone_spread = (max(stress) - min(stress)) if len(stress) >= 2 else 0.0
    rollup.zone_id = None
    rollup.zone_urn = None
    rollup.zone_geometry = None
    rollup.zone_version = None
    rollup.zone_rank = None
    rollup.input_fidelity = None
    rollup.parcel_id = parcel_short
    return rollup


async def compute_assessment(
    parcel_id: str,
    tenant_id: str,
    *,
    sensor_ctx: dict | None = None,
) -> CropHealthAssessment | None:
    """Parcel assessment, synthesised per management ZONE — sensor-optional.

    Reads the parcel's assigned crop (parcel-level), resolves zones from the
    levels of its current ``AgriManagementZone`` zoning (fallback: one
    whole-parcel zone), and for
    each zone runs the engine core with that zone's (consolidated) meteo. Each
    zone publishes a ``CropHealthZoneAssessment``; the parcel rollup
    (worst zone) publishes the legacy ``CropHealthAssessment`` so existing
    consumers are untouched. Returns the rollup. The crop is the crop
    timeline's current cycle (``context_client.read_current_crop``).
    Raises ``CropUnavailable`` when the crop cannot be read, and
    ``CropNotAssessed`` (with its reason) when no crop is growing.

    In whole-parcel mode (no zones) behaviour is identical to the legacy
    parcel-level path: exactly one ``CropHealthAssessment`` write, no zone
    entities.
    """
    parcel_short = parcel_id.split(":")[-1] if parcel_id.startswith("urn:") else parcel_id
    # Species, variety and season start come from ONE cycle: the crop timeline's current one.
    try:
        crop = await context_client.read_current_crop(parcel_id, tenant_id)
    except context_client.CropNotAssessed as exc:
        logger.info("compute_assessment: not assessed tenant=%s parcel=%s reason=%s",
                    tenant_id, parcel_id, exc.reason)
        raise
    species = crop.species
    variety_name = crop.variety
    season_start = crop.season_start

    # Seasonal GDD (authoritative stage source) — uses crop-specific base_temp/upper_cutoff
    thresholds = await parcel_site.get_parcel_stage_table(species, parcel_id, tenant_id)
    if not thresholds:
        # No sourced base temperature for this crop: no degree days and no stage.
        gdd_data = {}
    elif season_start is None:
        # No crop cycle in progress (sowing still planned): nothing accumulated.
        gdd_data = {"gdd_total": 0.0}
    else:
        gdd_data = await _fetch_gdd(
            tenant_id, season_start, parcel_id,
            base_temp=thresholds.base_temp if thresholds else 10.0,
            upper_cutoff=thresholds.upper_cutoff if thresholds else None,
            **parcel_site.gdd_kwargs(thresholds),
        ) or {}
    gdd = gdd_data.get("gdd_total")
    if gdd is not None:
        gdd = float(gdd)

    # Phenology params (engine inputs: kc, mds_ref, stage thresholds)
    phenology = await get_phenology_params(species=species, gdd=gdd)

    now_ts = _now_ts()
    now = datetime.fromtimestamp(now_ts, tz=timezone.utc)

    # Soil + root depth for the water-balance engine (parcel-level).
    from app.services.context_client import get_soil_properties
    soil = await get_soil_properties(parcel_id=parcel_short, tenant_id=tenant_id)
    kc = _low_without_degree_days(await _resolve_crop_kc(
        species, season_start, gdd_data.get("daily") or {}, thresholds, phenology,
        parcel_short, tenant_id, now.date()), gdd)
    root_depth_mm = _resolve_root_depth(
        species, gdd, None, kc, _cycle_day(season_start), now.date() - timedelta(days=1))
    soil = soil_for_root(soil, root_depth_mm)

    # Crop context (cached 1h): the depletion fraction here, soil suitability below.
    crop_context_obj = _crop_context_for(await context_client.get_crop_context(
        parcel_id=parcel_id, tenant_id=tenant_id, gdd=gdd,
    ), species)
    depletion_p = _resolve_depletion_fraction(crop_context_obj)

    # Daily soil water balance: stepped here, once per closed day, before the zones.
    try:
        from app.main import get_redis_state

        redis_state = get_redis_state()
    except RuntimeError as exc:
        logger.warning("compute_assessment: no Redis for %s/%s, no daily balance: %s", tenant_id, parcel_short, exc)
        redis_state = None
    crop_ctx = {
        "species": species,
        "variety_name": variety_name,
        "season_start": season_start,
        "gdd": gdd,
        "phenology": phenology,
        "thresholds": thresholds,
        "soil": soil,
        "root_depth_mm": root_depth_mm,
        "kc": kc,
        "kc_value": kc.on(now.date() - timedelta(days=1)) if kc.on else None,
        "gdd_by_day": gdd_data.get("daily") or {},
        "now": now,
        # Rainfed or irrigated: every zone assessment carries it before its severity is computed.
        "irrigation_regime": await parcel_site.parcel_regime(parcel_short, tenant_id),
    }

    # Resolve zones (levels of the current AgriManagementZone zoning) or whole-parcel.
    parcel_geom = await context_client._resolve_parcel_geometry(parcel_short, tenant_id)
    zones = await resolve_zones(parcel_id, tenant_id, parcel_geom or {})
    whole = is_whole_parcel(zones)

    # Zone weather is crossed from the weather-map terrain units over each zone.
    fractions_by_zone = None if whole else await _cross_terrain_weather(zones, parcel_id, tenant_id)

    # Per-zone inputs: zone meteo + daily series (one request) and located sensors.
    from app.services.zone_inputs import gather_zone_inputs, zone_meteo_ctx
    inputs = await gather_zone_inputs(
        parcel_id, parcel_short, tenant_id, zones, season_start, now,
        fetch_daily=_fetch_zone_daily, gather_sensors=_gather_parcel_sensors,
        fractions_by_zone=fractions_by_zone,
    )

    from app.services.zonation import zone_weights
    from app.services.zone_gdd import zone_gdd_delta
    try:
        gdd_deltas = zone_gdd_delta(
            {zid: zi.weather_daily for zid, zi in inputs.items() if zi.weather_daily},
            zone_weights(zones),
            thresholds.base_temp if thresholds else 10.0,
            thresholds.upper_cutoff if thresholds and thresholds.upper_cutoff is not None
            else _DEFAULT_UPPER_CUTOFF,
            parcel_site.gdd_kwargs(thresholds).get("gdd_method", "legacy"),
        )
    except Exception as exc:  # noqa: BLE001 -- a bad series must not sink the assessment
        logger.warning("compute_assessment: zone GDD delta failed for %s, none applied: %s", parcel_short, exc)
        gdd_deltas = {}

    # Daily soil water balance: stepped here, once per closed day, before the zones.
    # Whole-parcel mode steps the parcel's own state; zones each step their own and
    # the parcel state becomes their area-weighted mean.
    parcel_balance = None
    zone_balances: dict[str, SoilWaterBalanceResult] = {}
    if whole:
        parcel_balance = await _scheduled_balance(
            redis_state, tenant_id, parcel_short, soil, root_depth_mm, depletion_p,
            kc, now.date(), now_ts, crop_ctx,
        )
    else:
        zone_balances = await _scheduled_zone_balances(
            parcel_id, parcel_short, tenant_id, zones, inputs, crop_ctx,
            redis_state=redis_state, depletion_p=depletion_p, now_ts=now_ts,
        )

    zone_results: list[CropHealthAssessment] = []
    for z in zones:
        zi = inputs.get(z.zone_id)
        # Whole-parcel mode keeps the caller's sensor context and no zone meteo, as before zones.
        zone_sensor_ctx = sensor_ctx if whole else ((zi.sensors if zi else None) or sensor_ctx)
        try:
            za = await _assess_zone(
                z, parcel_id, parcel_short, tenant_id, crop_ctx, zone_sensor_ctx, whole,
                parcel_balance=parcel_balance if whole else zone_balances.get(z.zone_id),
                zone_ctx=None if whole else zone_meteo_ctx(z, now),
                gdd_delta=gdd_deltas.get(z.zone_id, 0.0),
                input_fidelity=zi.fidelity if zi else None,
                zone_soil=zi.soil if zi else None,
                zone_twi=zi.twi if zi else None,
                day_store=redis_state,
            )
        except Exception as exc:  # best-effort per zone — one bad zone must not sink the rest
            logger.warning("compute_assessment: zone %s failed for %s — skipped: %s", z.zone_id, parcel_short, exc)
            continue
        zone_results.append(za)

    if not zone_results:
        logger.warning("compute_assessment: all zones failed for %s — no assessment", parcel_short)
        return None

    rollup = _aggregate_rollup(parcel_short, zone_results, zone_weights(zones))

    # Water stress is parcel-level: computed once here, carried by the rollup only.
    daily_shade, shade_observed_at = await _read_daily_shade_obs(
        redis_state, tenant_id, parcel_short, now_ts
    )
    rollup.water_stress, rollup.under_panel_water_stress = await _resolve_both_water_stress(
        redis_state, tenant_id, parcel_short, soil, depletion_p, rollup.soil_water_balance,
        "parcel_weather" if rollup.soil_water_balance else "unavailable",
        now_ts, daily_shade, root_depth_mm, shade_observed_at,
    )
    _refresh_rollup_level(
        rollup, phenology, zone_results,
        parcel_gdd=crop_ctx["gdd"], stage_table=crop_ctx["thresholds"],
    )
    if not whole:
        _apply_parcel_balance_to_zones(zone_results, rollup, phenology)
        for za in zone_results:
            zone_entity = za.to_zone_ngsi_ld()
            if await _publish_assessment(zone_entity, tenant_id):
                await _clear_stale_water_stress(
                    zone_entity, tenant_id, zone=True, stage_table=crop_ctx["thresholds"])

    # Irrigation need from the soil water balance (none in a stage that needs no water).
    rollup.crop_requirements = _crop_requirements(rollup)

    # Surface the committed crop's soil-suitability verdict on the scheduled path
    # too (same source as trigger(); cached 1h, circuit-breaker → None is safe).
    attach_soil_suitability(rollup, crop_context_obj)

    rollup_entity = rollup.to_ngsi_ld()
    if await _publish_assessment(rollup_entity, tenant_id):
        await _clear_stale_water_stress(rollup_entity, tenant_id, stage_table=crop_ctx["thresholds"])
    return rollup


def _cycle_inputs(crop_ctx: dict, kc: CropKc, today: date) -> dict:
    """What the balance needs to know of each day of the crop cycle."""
    season_start = _cycle_day(crop_ctx.get("season_start"))
    return {
        "season_start": season_start,
        "root_on": _root_by_day(
            crop_ctx["species"], crop_ctx["gdd"], crop_ctx["gdd_by_day"], season_start,
            today - timedelta(days=1), kc,
        ),
        "kc_on": kc.on,
    }


async def _scheduled_balance(
    redis_state, tenant_id: str, parcel_id: str, soil, root_depth_mm: float,
    depletion_p: float, kc: CropKc, today: date, now_ts: float, crop_ctx: dict,
) -> SoilWaterBalanceResult | None:
    """Step the stored balance to yesterday, then correct it with fresh open-field probes.

    Without a coefficient the state is not stepped: it stays as it is when bioorch did not
    answer, and there is no balance when the crop has none.
    """
    if redis_state is None:
        return None
    if kc.on is None:
        if kc.reason != UNREACHABLE:
            return None
        return _with_kc_confidence(await _stored_balance(
            redis_state, tenant_id, parcel_id, soil, root_depth_mm, depletion_p, today), kc)
    try:
        balance = await advance_daily_balance(
            redis_state, tenant_id, parcel_id,
            soil=soil, root_depth_mm=root_depth_mm, depletion_p=depletion_p,
            **_cycle_inputs(crop_ctx, kc, today), today=today,
            fetch=_fetch_daily_water, fetch_irrigation=_fetch_irrigation,
        )
    except Exception as exc:  # noqa: BLE001 -- fail-safe: no balance rather than no assessment
        logger.warning("daily_balance: step failed for %s/%s, no balance: %s", tenant_id, parcel_id, exc)
        return None
    if balance is None:
        return None
    # The correction refers to the same root depth as the balance it corrects.
    root = balance.root_depth_mm
    corrected = await _correct_from_open_field(redis_state, tenant_id, parcel_id, soil, root, now_ts)
    if corrected is not None:
        balance = _corrected_result(balance, corrected, soil, root, depletion_p)
    return _with_kc_confidence(balance, kc)


def _corrected_result(
    balance: SoilWaterBalanceResult, corrected: float, soil, root: float, depletion_p: float
) -> SoilWaterBalanceResult:
    """The balance with its water replaced by a probe-corrected value."""
    result = balance_from_state(corrected, soil, root, depletion_p, day_flows(balance))
    # The probe corrects the water left, not the day's drainage: keep its waterlogging input.
    result = dataclasses.replace(result, excess_mm=balance.excess_mm)
    if balance.soil_moisture_confidence == "low":
        # The probe corrects the water, not the lag of the stored day.
        result = dataclasses.replace(result, soil_moisture_confidence="low")
    return result


def _zone_eto_daily(weather_daily: list[dict]) -> dict[date, float]:
    """The zone's daily ET0 series as ``{day: mm}``; rows without a usable value are skipped."""
    out: dict[date, float] = {}
    for row in weather_daily or []:
        eto = row.get("eto")
        if isinstance(eto, bool) or not isinstance(eto, (int, float)):
            continue
        try:
            out[date.fromisoformat(str(row["date"])[:10])] = float(eto)
        except (KeyError, ValueError):
            continue
    return out


def _zone_soil_model(soil, zone_soil: dict | None, root_depth_mm: float):
    """The parcel soil with the zone's own FC/WP/Ksat/hydrologic group where given.

    FC and WP are the zone's root zone's when it has horizons.
    """
    if not zone_soil:
        return soil
    fc, wp = _zone_soil_values(zone_soil)
    soil = soil_with_overrides(soil, fc, wp)
    if fc is not None and zone_soil.get("horizons"):
        soil = soil_for_root(soil.model_copy(update={"horizons": zone_soil["horizons"]}), root_depth_mm)
    update = {}
    ksat = zone_soil.get("ksatSaturated")
    if isinstance(ksat, (int, float)) and not isinstance(ksat, bool) and ksat > 0:
        update["ksat_mm_h"] = float(ksat)
    grp = zone_soil.get("hydrologicGroup")
    if isinstance(grp, str) and grp in ("A", "B", "C", "D"):
        update["scs_hydrologic_group"] = grp
    return soil.model_copy(update=update) if update else soil


def _zone_soil_values(zone_soil: dict | None) -> tuple[float | None, float | None]:
    """Zone field capacity and wilting point when the zone has its own soil."""
    if not zone_soil:
        return None, None
    vals = []
    for key in ("fieldCapacity", "wiltingPoint"):
        v = zone_soil.get(key)
        vals.append(float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None)
    # A lone value would mix zone and parcel soil (AWC can go negative): both or the parcel's pair.
    if vals[0] is None or vals[1] is None:
        return None, None
    return vals[0], vals[1]


async def _write_weighted_parcel_state(
    redis_state, tenant_id: str, parcel_id: str, zone_states: dict[str, dict],
    balances: dict[str, SoilWaterBalanceResult], weights: dict[str, float],
) -> bool:
    """Parcel state = area-weighted mean of the zones' states (``source="zones_weighted"``).

    The date is the oldest zone's; the anchor is kept only when every zone shares its day.
    """
    from app.services.daily_balance import BALANCE_LOCK_TTL_S, _lock_key

    ids = [z for z in zone_states if z in balances]
    if not ids:
        return False
    total = sum(weights.get(z, 0.0) for z in ids)
    w = {z: (weights.get(z, 0.0) / total if total > 0 else 1.0 / len(ids)) for z in ids}

    def mean(values: dict[str, float | None]) -> float | None:
        if any(v is None for v in values.values()):
            return None
        return round(sum(w[z] * v for z, v in values.items()), 4)

    states = {z: zone_states[z] for z in ids}
    anchors = {states[z].get("anchor_date") for z in ids}
    anchored = len(anchors) == 1 and None not in anchors
    flows = {k: mean({z: states[z].get(k) for z in ids}) for k in DAY_FLOWS}
    key = _lock_key(tenant_id, parcel_id)
    if not await redis_state.try_lock(key, BALANCE_LOCK_TTL_S):
        logger.info("daily_balance: lock not acquired for %s/%s, parcel state not written", tenant_id, parcel_id)
        return False
    try:
        return await redis_state.set_balance_state(
            tenant_id, parcel_id,
            min(date.fromisoformat(states[z]["date"]) for z in ids).isoformat(),
            mean({z: float(states[z]["sw_mm"]) for z in ids}),
            root_depth_mm=mean({z: states[z].get("root_depth_mm") for z in ids}),
            sub_sw_mm=mean({z: states[z].get("sub_sw_mm") for z in ids}),
            sub_assumed=any(states[z].get("sub_assumed") for z in ids),
            sw_assumed=any(states[z].get("sw_assumed") for z in ids),
            anchor_date=anchors.pop() if anchored else None,
            anchor_sw_mm=mean({z: states[z].get("anchor_sw_mm") for z in ids}) if anchored else None,
            anchor_root_depth_mm=(
                mean({z: states[z].get("anchor_root_depth_mm") for z in ids}) if anchored else None
            ),
            anchor_sub_sw_mm=(
                mean({z: states[z].get("anchor_sub_sw_mm") for z in ids}) if anchored else None
            ),
            anchor_sub_assumed=any(states[z].get("anchor_sub_assumed") for z in ids) if anchored else None,
            anchor_sw_assumed=any(states[z].get("anchor_sw_assumed") for z in ids) if anchored else None,
            source="zones_weighted",
            **flows,
        )
    finally:
        await redis_state.unlock(key)


class _SharedSeries:
    """One upstream series request per parcel, shared by every zone's balance step.

    The zones step from different saved days, so a later call may ask for an earlier
    start: then the union is fetched again. Calls inside the held range are sliced
    from it (a failed fetch, ``None``, is held too: zones do not hammer a service that is down).
    """

    def __init__(self, fetch):
        self._fetch = fetch
        self._start: date | None = None
        self._end: date | None = None
        self._data: dict | None = None
        self.calls = 0

    async def __call__(self, tenant_id: str, parcel_id: str, start: date, end: date):
        held = self._start is not None
        if not held or start < self._start or end > self._end:
            lo = min(start, self._start) if held else start
            hi = max(end, self._end) if held else end
            self.calls += 1
            self._data = await self._fetch(tenant_id, parcel_id, lo, hi)
            self._start, self._end = lo, hi
        if self._data is None:
            return None
        lo_key, hi_key = start.isoformat(), end.isoformat()
        return {k: v for k, v in self._data.items() if lo_key <= k <= hi_key}


async def _scheduled_zone_balances(
    parcel_id: str, parcel_short: str, tenant_id: str, zones: list, inputs: dict,
    crop_ctx: dict, *, redis_state, depletion_p: float, now_ts: float,
) -> dict[str, SoilWaterBalanceResult]:
    """Step every zone's own balance, correct it with its probes, then write the parcel state.

    Rain, irrigation, Kc and root depth are the parcel's; ET0 and FC/WP are the zone's
    when it has them. Sets ``inputs[z].fidelity["balance"]``. Fail-safe per zone.
    """
    from app.services.zonation import zone_weights

    if redis_state is None:
        return {}
    kc: CropKc = crop_ctx["kc"]
    if kc.on is None and kc.reason != UNREACHABLE:
        return {}
    parcel_soil = crop_ctx["soil"]
    today = crop_ctx["now"].date()
    out: dict[str, SoilWaterBalanceResult] = {}
    zone_states: dict[str, dict] = {}
    # Probes inside a zone are that zone's; the rest (no location, or outside every
    # zone) are parcel-representative and correct every zone.
    located: set[str] = {
        d["device_id"] for zi in inputs.values() for d in zi.devices if d.get("device_id")
    }
    # Rain/ET0 and irrigation are the parcel's: one request each, however many zones.
    shared_daily = _SharedSeries(_fetch_daily_water)
    shared_irrigation = _SharedSeries(_fetch_irrigation)
    for z in zones:
        zi = inputs.get(z.zone_id)
        eto_daily = _zone_eto_daily(zi.weather_daily) if zi else {}
        # An inherited zone answer carries the parcel's own horizon: not zone soil.
        soil_is_zone_specific = bool(zi and zi.fidelity.get("soil") == "zone_specific")
        zone_specific = bool(eto_daily) or soil_is_zone_specific
        soil = _zone_soil_model(
            parcel_soil, zi.soil if soil_is_zone_specific else None, crop_ctx["root_depth_mm"],
        )
        if kc.on is None:
            stored = await _stored_balance(
                redis_state, tenant_id, parcel_short, soil, crop_ctx["root_depth_mm"], depletion_p, today,
                zone_id=z.zone_id,
            )
            if stored is not None:
                out[z.zone_id] = _with_kc_confidence(stored, kc)
            continue
        try:
            balance = await advance_daily_balance(
                redis_state, tenant_id, parcel_short,
                soil=soil, root_depth_mm=crop_ctx["root_depth_mm"], depletion_p=depletion_p,
                **_cycle_inputs(crop_ctx, kc, today), today=today,
                fetch=shared_daily, fetch_irrigation=shared_irrigation,
                zone_id=z.zone_id, zone_version=z.zone_version,
                eto_daily=eto_daily or None,
            )
        except Exception as exc:  # noqa: BLE001 -- fail-safe: no balance for this zone
            logger.warning(
                "daily_balance: step failed for %s/%s zone %s, no balance: %s",
                tenant_id, parcel_short, z.zone_id, exc,
            )
            continue
        if balance is None:
            continue
        device_ids = {d["device_id"] for d in (zi.devices if zi else []) if d.get("device_id")}
        corrected = None
        if device_ids:
            corrected = await _correct_from_open_field(
                redis_state, tenant_id, parcel_short, soil, balance.root_depth_mm, now_ts,
                zone_id=z.zone_id, only_devices=device_ids,
            )
        if corrected is None:
            corrected = await _correct_from_open_field(
                redis_state, tenant_id, parcel_short, soil, balance.root_depth_mm, now_ts,
                zone_id=z.zone_id, exclude_devices=located,
            )
        if corrected is not None:
            balance = _corrected_result(balance, corrected, soil, balance.root_depth_mm, depletion_p)
        if zi is not None:
            zi.fidelity["balance"] = (
                "iot_sensor" if corrected is not None
                else "zone_specific" if zone_specific else "parcel_inherited"
            )
        out[z.zone_id] = _with_kc_confidence(balance, kc)
        try:
            state = await redis_state.get_balance_state(tenant_id, parcel_short, zone_id=z.zone_id)
        except StoreError as exc:
            logger.warning(
                "daily_balance: zone state unreadable for %s/%s/%s: %s",
                tenant_id, parcel_short, z.zone_id, exc,
            )
            state = None
        if state is not None:
            zone_states[z.zone_id] = state

    try:
        if zone_states:
            await _write_weighted_parcel_state(
                redis_state, tenant_id, parcel_short, zone_states, out, zone_weights(zones)
            )
    except Exception as exc:  # noqa: BLE001 -- the zones' balances stand without the parcel state
        logger.warning("daily_balance: parcel state of %s/%s not written: %s", tenant_id, parcel_short, exc)
    return out


async def _build_sensor_ctx(entity_id: str, redis_state) -> dict:
    """Build a windowed sensor meteo context from the Redis sliding window.

    Returns aggregates keyed by ``MeteoContext`` variable names. Best-effort:
    missing/erroring windows are simply omitted (fail-safe {}).
    """
    if redis_state is None:
        return {}
    ctx: dict = {}

    async def _last(metric: str, hours: int = 1):
        try:
            readings = await redis_state.get_window(entity_id, metric, hours=hours)
            if readings:
                return readings[-1].value
        except Exception as exc:  # noqa: BLE001 — fail-safe
            logger.warning("_build_sensor_ctx: window read failed (%s): %s", metric, exc)
        return None

    leaf = await _last("leafTemperature", hours=1)
    if leaf is not None:
        ctx["leaf_temp_c"] = leaf
    air = await _last("airTemperature", hours=1)
    if air is not None:
        ctx["air_temp_c"] = air
    rh = await _last("relativeHumidity", hours=1)
    if rh is not None:
        ctx["rh_pct"] = rh
    return ctx


async def _aggregate_parent_composite(
    parent_parcel_id: str,
    tenant_id: str,
    trigger_time: datetime,
) -> None:
    """Recalculate parent parcel composite as area-weighted avg of children.

    Called after a child parcel's assessment is published.
    Queries Orion-LD for all child parcels (hasAgriParcel -> parent),
    fetches their latest CropHealthAssessment, and computes an
    area-weighted composite index for the parent.
    """
    try:
        from app.config import get_settings as _gs
        from nkz_platform_sdk.orion import OrionClient

        settings = _gs()

        client = OrionClient(
            tenant_id,
            base_url=settings.orion_ld_url,
            context_url=settings.orion_ld_context,
        )
        try:
            # Find all child parcels
            children = await client.query_entities(
                type="AgriParcel",
                q=f'(hasAgriParcel=="{parent_parcel_id}"|refAgriParcel=="{parent_parcel_id}")',
                limit=20,
                options="keyValues",
            )
            if not isinstance(children, list) or len(children) < 2:
                return

            # Fetch latest assessment per child, accumulate weighted composite
            weighted_sum = 0.0
            total_area = 0.0
            count = 0
            dominant = "none"

            for child in children:
                child_id = child["id"]
                child_area_raw = child.get("area")
                if isinstance(child_area_raw, dict):
                    child_area = child_area_raw.get("value", 0)
                else:
                    child_area = child_area_raw or 0
                if not child_area:
                    continue
                total_area += child_area

                try:
                    child_assessments = await client.query_entities(
                        type="CropHealthAssessment",
                        q=f'(hasAgriParcel=="{child_id}"|refAgriParcel=="{child_id}")',
                        limit=1,
                        options="keyValues",
                    )
                except Exception as e:
                    logger.warning(
                        "aggregate: child %s assessment query failed: %s",
                        child_id, e,
                    )
                    continue
                if isinstance(child_assessments, list) and child_assessments:
                    ca = child_assessments[0]
                    csi = ca.get("compositeStressIndex")
                    if isinstance(csi, dict):
                        csi = csi.get("value")
                    dom = ca.get("dominantStressor")
                    if isinstance(dom, dict):
                        dom = dom.get("value", "none")
                    if csi is not None:
                        weighted_sum += float(csi) * child_area
                        count += 1
                        if dom and dom != "none":
                            dominant = dom

            if count == 0 or total_area == 0:
                return

            parent_composite = round(weighted_sum / total_area, 1)

            # Upsert parent aggregated assessment
            parent_id_short = parent_parcel_id.split(":")[-1]
            assessment_id = (
                f"urn:ngsi-ld:CropHealthAssessment:{tenant_id}:"
                f"{parent_id_short}:aggregated"
            )
            body = {
                "id": assessment_id,
                "type": "CropHealthAssessment",
                "hasAgriParcel": {
                    "type": "Relationship",
                    "object": parent_parcel_id,
                },
                "assessedAt": {
                    "type": "Property",
                    "value": trigger_time.isoformat(),
                },
                "compositeStressIndex": {
                    "type": "Property",
                    "value": parent_composite,
                },
                "dominantStressor": {
                    "type": "Property",
                    "value": dominant if dominant != "none" else "aggregated",
                },
                "dataFidelity": {
                    "type": "Property",
                    "value": "aggregated_children",
                },
                "phenologySource": {
                    "type": "Property",
                    "value": f"aggregated_from_{count}_children",
                },
            }

            result = await client.upsert_entities_batch([body])
            if result.get("errors"):
                logger.warning(
                    "Parent composite upsert partial failure for %s: %s",
                    parent_parcel_id, result["errors"][:3],
                )
            else:
                logger.info(
                    "Parent parcel %s composite aggregated from %d children: %.1f",
                    parent_parcel_id, count, parent_composite,
                )
        finally:
            await client.close()

    except Exception as exc:
        logger.warning(
            "Failed to aggregate parent composite for %s: %s",
            parent_parcel_id, exc,
        )


async def _publish_redis_event(stream: str, event: dict) -> None:
    """Publish an event to Redis Streams (best-effort)."""
    try:
        import redis.asyncio as aioredis
        from app.config import get_settings
        _s = get_settings()
        r = aioredis.Redis.from_url(_s.redis_url, password=_s.redis_password or None)
        payload = __import__("json").dumps(event)
        await r.xadd(stream, {"payload": payload}, maxlen=1000)
        await r.aclose()
    except Exception as exc:
        logger.warning("_publish_redis_event: failed to publish to stream %s — dropped: %s", stream, exc)


# weather-api's parcel daily series: one request covers at most this many days.
_DAILY_MAX_DAYS = 400
# A season total from a series missing more than this share of days would
# understate it; same coverage rule as the platform's other season totals.
_SEASON_MIN_COVERAGE = 0.9
# Tmax cap when the crop declares none (the season GDD has always used 30 °C).
_DEFAULT_UPPER_CUTOFF = 30.0
# weather-api fills missing days from Open-Meteo with a 25 s budget.
_DAILY_TIMEOUT_S = 40.0
# httpx and the SDK limit each phase, not the request. Both inputs of the balance are read under its
# lock, so together they stay well below BALANCE_LOCK_TTL_S.
_DAILY_DEADLINE_S = 60.0
_IRRIGATION_DEADLINE_S = 30.0


def _utc_today() -> date:
    return datetime.now(timezone.utc).date()


def _hmac_secret() -> str:
    return sdk_auth.HMAC_SECRET


async def _fetch_gdd(
    tenant_id: str,
    season_start: str,
    parcel_id: str,
    base_temp: float = 10.0,
    upper_cutoff: float | None = None,
    gdd_method: str | None = None,
) -> dict | None:
    """Season GDD from weather-api's parcel daily series, or None.

    Closed days from ``season_start`` to yesterday; weather-api fills the days
    the parcel's own series lacks from Open-Meteo and sums the GDD with the
    crop's base and Tmax cap. The call is signed like the gateway's
    (weather-api requires it). None when the series does not cover the season.
    ``gdd_method`` (only the cereal calendar's ``aquacrop_m3``) is sent as such,
    and the answer must echo it: a service that ignored it summed another GDD.

    Returns ``{"gdd_total": float, "days_count": int, "daily": {day: total so far}}``.
    """
    settings = get_settings()
    secret = _hmac_secret()
    if not settings.weather_daily_url or not secret:
        logger.warning("_fetch_gdd: weather-api url or signing secret unset — no season GDD")
        return None
    try:
        start = date.fromisoformat(str(season_start)[:10])
    except ValueError:
        logger.warning("_fetch_gdd: bad season_start %r for parcel %s", season_start, parcel_id)
        return None
    end = _utc_today() - timedelta(days=1)
    if start > end:
        return {"gdd_total": 0.0, "days_count": 0}
    n_days = (end - start).days + 1
    if n_days > _DAILY_MAX_DAYS:
        logger.warning("_fetch_gdd: season of %d days from %s exceeds the daily range — no season GDD",
                       n_days, start)
        return None

    params = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "fill": "open_meteo",
        "base_temp": str(base_temp),
        "upper_cutoff": str(upper_cutoff if upper_cutoff is not None else _DEFAULT_UPPER_CUTOFF),
    }
    if gdd_method:
        params["gdd_method"] = gdd_method
    headers = {
        "X-Tenant-ID": tenant_id,
        "X-Auth-Signature": generate_hmac_signature(secret, "", tenant_id),
    }
    short = parcel_id.split(":")[-1]
    try:
        async with httpx.AsyncClient(timeout=_DAILY_TIMEOUT_S) as client:
            resp = await client.get(
                f"{settings.weather_daily_url}/api/weather/parcel/{short}/daily",
                params=params,
                headers=headers,
            )
        if resp.status_code != 200:
            logger.warning("_fetch_gdd: HTTP %d for tenant %s parcel=%s", resp.status_code, tenant_id, parcel_id)
            return None
        body = resp.json() or {}
        totals = body.get("totals") or {}
    except Exception as exc:  # noqa: BLE001 — an assessment never fails on its GDD
        logger.warning("_fetch_gdd: failed for tenant %s parcel=%s — no season GDD: %s", tenant_id, parcel_id, exc)
        return None
    if gdd_method and body.get("gdd_method") != gdd_method:
        logger.warning("_fetch_gdd: weather-api did not echo gdd_method=%s for tenant %s parcel=%s — no season GDD",
                       gdd_method, tenant_id, parcel_id)
        return None

    gdd = totals.get("gdd")
    counted = (totals.get("days_counted") or {}).get("gdd") or 0
    if gdd is None or counted < _SEASON_MIN_COVERAGE * n_days:
        logger.warning("_fetch_gdd: series covers %d of %d season days for parcel=%s — no season GDD",
                       counted, n_days, parcel_id)
        return None
    return {
        "gdd_total": float(gdd), "days_count": int(counted),
        "daily": _running_gdd(body.get("days"), base_temp, float(params["upper_cutoff"]), gdd_method),
    }


def _running_gdd(
    days: list[dict] | None, base_temp: float, upper_cutoff: float, gdd_method: str | None
) -> dict[date, float]:
    """Degree days accumulated by the end of each day that has both temperatures."""
    from app.services.zone_gdd import _daily_gdd

    out: dict[date, float] = {}
    total = 0.0
    for row in sorted(days or [], key=lambda r: str(r.get("date"))):
        value = _daily_gdd(
            {"tMin": row.get("tmin_c"), "tMax": row.get("tmax_c")},
            base_temp, upper_cutoff, gdd_method or "legacy",
        )
        if value is None:
            continue
        total += value
        out[date.fromisoformat(str(row["date"])[:10])] = total
    return out


async def _fetch_daily_water(
    tenant_id: str,
    parcel_id: str,
    start: date,
    end: date,
) -> dict[str, tuple[float | None, float | None]] | None:
    """Daily rain and ET0 from weather-api's parcel daily series, or None.

    ``{"YYYY-MM-DD": (precip_mm, et0_mm)}`` for each returned day; a missing
    value stays None so the caller can stop stepping at that day. Signed like
    ``_fetch_gdd``; weather-api fills the parcel's gaps from Open-Meteo.
    """
    settings = get_settings()
    secret = _hmac_secret()
    if not settings.weather_daily_url or not secret:
        logger.warning("_fetch_daily_water: weather-api url or signing secret unset — no daily water data")
        return None
    params = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "fill": "open_meteo",
    }
    headers = {
        "X-Tenant-ID": tenant_id,
        "X-Auth-Signature": generate_hmac_signature(secret, "", tenant_id),
    }
    short = parcel_id.split(":")[-1]
    try:
        async with asyncio.timeout(_DAILY_DEADLINE_S), httpx.AsyncClient(timeout=_DAILY_TIMEOUT_S) as client:
            resp = await client.get(
                f"{settings.weather_daily_url}/api/weather/parcel/{short}/daily",
                params=params,
                headers=headers,
            )
        if resp.status_code != 200:
            logger.warning("_fetch_daily_water: HTTP %d for tenant %s parcel=%s",
                           resp.status_code, tenant_id, parcel_id)
            return None
        days = (resp.json() or {}).get("days") or []
        return {
            str(d["date"])[:10]: (d.get("precip_mm"), d.get("et0_mm"))
            for d in days
        }
    except Exception as exc:  # noqa: BLE001 — the balance keeps its previous state on any failure
        logger.warning("_fetch_daily_water: failed for tenant %s parcel=%s — no daily water data: %s",
                       tenant_id, parcel_id, exc)
        return None


_IRRIGATION_PAGE = 1000


def _irrigation_day(raw) -> date | None:
    """UTC date of a keyValues DateTime (ISO string or ``{"@value": ...}``), or None."""
    if isinstance(raw, dict):
        raw = raw.get("@value", raw.get("value"))
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.date()


async def _fetch_irrigation(
    tenant_id: str,
    parcel_id: str,
    start: date,
    end: date,
) -> dict[str, float] | None:
    """Completed irrigation per UTC day (mm) from field-operations, or None.

    ``{"YYYY-MM-DD": mm}`` for days in [start, end] (days without irrigation
    are absent). None on any Orion error so the caller keeps its previous
    state rather than stepping a dry day. Operations without a usable dose or
    date are skipped with a warning.
    """
    from nkz_platform_sdk.orion import OrionClient

    settings = get_settings()
    urn = parcel_id if parcel_id.startswith("urn:") else f"urn:ngsi-ld:AgriParcel:{parcel_id}"
    # Orion compares a DateTime only through its @value, as a string: a day of
    # margin on each side keeps timestamps with offsets inside the window, and
    # the exact UTC day is checked below.
    lo = (start - timedelta(days=1)).isoformat()
    hi = (end + timedelta(days=2)).isoformat()
    window = "|".join(
        f'({attr}[@value]>="{lo}";{attr}[@value]<"{hi}")' for attr in ("endedAt", "startedAt")
    )
    q = f'operationType=="irrigation";status=="completed";hasAgriParcel=="{urn}";({window})'
    client = OrionClient(
        tenant_id,
        base_url=settings.orion_ld_url,
        context_url=settings.orion_ld_context,
    )
    ops: list[dict] = []
    try:
        async with asyncio.timeout(_IRRIGATION_DEADLINE_S):
            offset = 0
            while True:
                page = await client.query_entities(
                    type="AgriParcelOperation", q=q, limit=_IRRIGATION_PAGE,
                    offset=offset, options="keyValues",
                )
                page = page or []
                ops.extend(o for o in page if isinstance(o, dict))
                if len(page) < _IRRIGATION_PAGE:
                    break
                offset += _IRRIGATION_PAGE
    except Exception as exc:  # noqa: BLE001 — the balance keeps its previous state on any failure
        logger.warning("_fetch_irrigation: failed for tenant %s parcel=%s — no irrigation data: %s",
                       tenant_id, parcel_id, exc)
        return None
    finally:
        try:
            await client.close()
        except Exception:  # noqa: BLE001
            pass

    out: dict[str, float] = {}
    for op in ops:
        op_id = op.get("id")
        dose = op.get("waterPerHectare")
        if isinstance(dose, dict):
            dose = dose.get("value")
        if isinstance(dose, bool) or not isinstance(dose, (int, float)) \
                or not math.isfinite(dose) or dose <= 0:
            logger.warning("_fetch_irrigation: operation %s of tenant %s parcel=%s has no usable dose — skipped",
                           op_id, tenant_id, parcel_id)
            continue
        day = _irrigation_day(op.get("endedAt")) or _irrigation_day(op.get("startedAt"))
        if day is None:
            logger.warning("_fetch_irrigation: operation %s of tenant %s parcel=%s has no usable date — skipped",
                           op_id, tenant_id, parcel_id)
            continue
        if day < start or day > end:
            continue
        key = day.isoformat()
        out[key] = out.get(key, 0.0) + dose / 10_000.0
    return out


async def _fetch_parcel_lst(parcel_id: str, tenant_id: str) -> float | None:
    """Latest land surface temperature (°C) of the parcel, from Landsat or CLMS."""
    result = await _fetch_parcel_lst_with_date(parcel_id, tenant_id)
    return result[0] if result else None


async def _fetch_parcel_lst_with_date(
    parcel_id: str, tenant_id: str,
) -> tuple[float, str] | None:
    """Latest LST (°C) and its sensing day (YYYY-MM-DD); the newer of the two LST families."""
    try:
        obs = await eo_reader.observations(tenant_id, parcel_id=parcel_id)
        o = eo_reader.newest(obs, families=eo_reader.LST_FAMILIES, require={eo_reader.LST})
        if o is not None:
            lst = eo_reader.number(o, eo_reader.LST)
            if lst is not None:
                return lst, o.sensing_day.isoformat()
    except Exception as exc:
        logger.warning("_fetch_parcel_lst_with_date: failed tenant=%s parcel=%s: %s", tenant_id, parcel_id, exc)
    return None


ZONE_PRODUCT_MAX_AGE_DAYS = 20


async def _zone_value(
    tenant_id: str, zone_urn: str, families, require: set[str],
):
    """Newest zone observation carrying ``require``, sensed within ZONE_PRODUCT_MAX_AGE_DAYS."""
    since = datetime.now(timezone.utc).date() - timedelta(days=ZONE_PRODUCT_MAX_AGE_DAYS)
    obs = await eo_reader.observations(tenant_id, zone_urn=zone_urn)
    return eo_reader.newest(obs, families=families, require=require, since=since)


async def _fetch_parcel_ndvi(
    parcel_id: str, tenant_id: str, zone_urn: str | None = None,
) -> tuple[float | None, str]:
    """Latest NDVI mean as ``(value, fidelity)``.

    With ``zone_urn``: the zone's own observation sensed within 20 days
    (``zone_specific``); otherwise the parcel's (``parcel_inherited``); nothing
    found -> ``(None, "unavailable")``. Single-scene optical only (``s2-indices``).
    """
    if zone_urn:
        try:
            o = await _zone_value(tenant_id, zone_urn, eo_reader.NDVI_FAMILIES, {eo_reader.NDVI})
            v = eo_reader.number(o, eo_reader.NDVI) if o is not None else None
            if v is not None:
                return v, "zone_specific"
        except Exception as exc:
            logger.warning("_fetch_parcel_ndvi: tenant=%s zone %s failed, using parcel: %s", tenant_id, zone_urn, exc)
    try:
        obs = await eo_reader.observations(tenant_id, parcel_id=parcel_id)
        o = eo_reader.newest(obs, families=eo_reader.NDVI_FAMILIES, require={eo_reader.NDVI})
        v = eo_reader.number(o, eo_reader.NDVI) if o is not None else None
        if v is not None:
            return v, "parcel_inherited"
    except Exception as exc:
        logger.warning("_fetch_parcel_ndvi: failed tenant=%s parcel=%s — returning None: %s", tenant_id, parcel_id, exc)
    return None, "unavailable"


async def _fetch_ndvi_series(
    tenant_id: str, parcel_id: str, zone_urn: str | None, since: date,
) -> list[tuple[date, float]]:
    """Season NDVI series ``[(sensing day, mean)]``, oldest first; ``[]`` on any failure.

    With ``zone_urn`` only that zone's own observations are read (no parcel fallback: a
    parcel series must not confirm a zone's end of season).
    """
    try:
        if zone_urn:
            obs = await eo_reader.observations(tenant_id, zone_urn=zone_urn)
        else:
            obs = await eo_reader.observations(tenant_id, parcel_id=parcel_id)
    except Exception as exc:
        logger.warning("_fetch_ndvi_series: failed tenant=%s parcel=%s zone=%s: %s", tenant_id, parcel_id, zone_urn, exc)
        return []
    out: list[tuple[date, float]] = []  # duplicates per date are resolved by the engine (max NDVI)
    for o in eo_reader.pick(obs, families=eo_reader.NDVI_FAMILIES, require={eo_reader.NDVI}, since=since):
        v = eo_reader.number(o, eo_reader.NDVI)
        if v is not None:
            out.append((o.sensing_day, v))
    return out


async def _fetch_parcel_smi(
    parcel_id: str, tenant_id: str, zone_urn: str | None = None,
) -> tuple[float | None, str]:
    """Latest Sentinel-1 soil moisture index (0–1) as ``(value, fidelity)``."""
    if zone_urn:
        try:
            o = await _zone_value(tenant_id, zone_urn, eo_reader.SMI_FAMILIES, {eo_reader.SMI})
            v = eo_reader.number(o, eo_reader.SMI) if o is not None else None
            if v is not None:
                return v, "zone_specific"
        except Exception as exc:
            logger.warning("_fetch_parcel_smi: tenant=%s zone %s failed, using parcel: %s", tenant_id, zone_urn, exc)
    try:
        obs = await eo_reader.observations(tenant_id, parcel_id=parcel_id)
        o = eo_reader.newest(obs, families=eo_reader.SMI_FAMILIES, require={eo_reader.SMI})
        v = eo_reader.number(o, eo_reader.SMI) if o is not None else None
        if v is not None:
            return v, "parcel_inherited"
    except Exception as exc:
        logger.warning("_fetch_parcel_smi: failed tenant=%s parcel=%s: %s", tenant_id, parcel_id, exc)
    return None, "unavailable"


def _backscatter(o) -> tuple[float, float] | None:
    vv = eo_reader.number(o, eo_reader.VV) if o is not None else None
    vh = eo_reader.number(o, eo_reader.VH) if o is not None else None
    return (vv, vh) if vv is not None and vh is not None else None


async def _fetch_parcel_sar(
    parcel_id: str, tenant_id: str, zone_urn: str | None = None,
) -> tuple[tuple[float, float] | None, str]:
    """Latest Sentinel-1 backscatter ``((VV, VH), fidelity)``.

    Zone observation (within 20 days) -> ``zone_specific``; else the parcel's ->
    ``parcel_inherited``; none -> ``(None, "unavailable")``.
    """
    both = {eo_reader.VV, eo_reader.VH}
    if zone_urn:
        try:
            pair = _backscatter(await _zone_value(tenant_id, zone_urn, eo_reader.SAR_FAMILIES, both))
            if pair is not None:
                return pair, "zone_specific"
        except Exception as exc:
            logger.warning("_fetch_parcel_sar: tenant=%s zone %s failed, using parcel: %s", tenant_id, zone_urn, exc)
    try:
        obs = await eo_reader.observations(tenant_id, parcel_id=parcel_id)
        pair = _backscatter(eo_reader.newest(obs, families=eo_reader.SAR_FAMILIES, require=both))
        if pair is not None:
            return pair, "parcel_inherited"
    except Exception as exc:
        logger.warning("_fetch_parcel_sar: failed tenant=%s parcel=%s — returning None: %s", tenant_id, parcel_id, exc)
    return None, "unavailable"


def _resolve_data_fidelity(assessment: CropHealthAssessment) -> str:
    """Determine the minimum data fidelity from available inputs."""
    levels = []
    if assessment.cwsi:
        levels.append("onsite_uncalibrated")  # CWSI requires IR sensor
    if assessment.mds:
        levels.append("onsite_uncalibrated")  # MDS requires dendrometer
    if assessment.water_balance:
        levels.append("regional_proxy")  # weather API
    if assessment.thermal:
        levels.append(assessment.thermal.data_fidelity)
    if assessment.vigor:
        levels.append(assessment.vigor.data_fidelity)

    priority = ["onsite_calibrated", "onsite_uncalibrated", "local_proxy",
                "regional_proxy", "modeled_opendata"]
    if not levels:
        return "modeled_opendata"
    # Return the lowest fidelity (highest index in priority list)
    for p in reversed(priority):
        if p in levels:
            return p
    return "mixed"


_DEVICE_PARCEL_TTL_S = 3600
_GHI_TTL_S = 300
_SHADE_MAX_AGE_S = 3600.0
# GHI only pairs with a PAR reading when the station observation is this close in time.
_GHI_MAX_SKEW_S = 90 * 60.0
# UN/CEFACT code for W/m2; a pyranometer reading in any other unit is not trusted as GHI.
_GHI_UNIT_CODE = "D54"
# Physical ceiling for PAR (umol/m2/s); full sun is ~2000-2200.
_PAR_MAX = 3000.0


async def _cached_device_owner(
    device_id: str, tenant_id: str, redis_state: RedisState
) -> tuple[str, str] | None:
    """(parcel_id, context) for a device, cached. Unresolvable owner -> None."""
    key = f"devowner:{tenant_id}:{device_id}"
    try:
        cached = await redis_state.get_json(key)
    except StoreError:
        cached = None
    if cached and cached.get("parcel_id") and cached.get("context") in (UNDER_PANEL, OPEN_FIELD):
        return cached["parcel_id"], cached["context"]
    owner = await _resolve_device_owner(device_id, tenant_id)
    if owner:
        await redis_state.set_json(
            key, {"parcel_id": owner[0], "context": owner[1]}, _DEVICE_PARCEL_TTL_S
        )
    return owner


async def _cached_ghi(
    parcel_id: str, tenant_id: str, redis_state: RedisState
) -> tuple[float | None, float | None]:
    """(GHI W/m2, observation epoch time).

    The parcel's own open-field pyranometer wins when fresh; otherwise the regional
    WeatherObserved value, cached 300 s. The pyranometer is read before the cache so
    a cached regional value never hides it.
    """
    now = _now_ts()
    # Parcel readings are at most _PARCEL_READING_MAX_AGE_S old, inside _GHI_MAX_SKEW_S.
    fresh = [
        r
        for r in await _read_parcel_readings(
            redis_state, tenant_id, parcel_id, OPEN_FIELD, MetricType.SOLAR_RADIATION.value, now
        )
        if r.unit_code in (None, _GHI_UNIT_CODE) and math.isfinite(r.value)
    ]
    if fresh:
        best = max(fresh, key=lambda r: r.ts)
        return best.value, best.ts
    key = f"ghi:{tenant_id}:{parcel_id}"
    try:
        cached = await redis_state.get_json(key)
    except StoreError:
        cached = None
    if cached is not None:
        return cached.get("ghi"), cached.get("observed_at_ts")
    meteo = await _regional_meteo(parcel_id, tenant_id)
    ghi = meteo.get("solar_radiation_wm2")
    observed = meteo.get("observed_at_ts")
    await redis_state.set_json(key, {"ghi": ghi, "observed_at_ts": observed}, _GHI_TTL_S)
    return ghi, observed


def _now_ts() -> float:
    return datetime.now(timezone.utc).timestamp()


async def record_parcel_reading(
    device_id: str,
    metric: str,
    ts: float,
    value: float,
    unit_code: str | None,
    tenant_id: str,
    redis_state: RedisState,
) -> str | None:
    """Keep the latest reading per device under its parcel; feed the shade sums.

    Returns the parcel id, or None when the device has no parcel link or the
    reading cannot be recorded. Never raises: it runs in a background queue
    ahead of ``trigger``, and an exception here would abort that trigger.
    """
    try:
        owner = await _cached_device_owner(device_id, tenant_id, redis_state)
        if not owner:
            logger.warning("record_parcel_reading: device %s has no parcel link — dropped", device_id)
            return None
        parcel_id, context = owner
        if metric == MetricType.SOLAR_RADIATION.value and context != OPEN_FIELD:
            # A park pyranometer rotates with the panels: never an open-sky reference.
            logger.debug(
                "record_parcel_reading: %s solarRadiation from device %s dropped", context, device_id
            )
            return parcel_id
        await redis_state.set_parcel_reading(tenant_id, parcel_id, context, metric, device_id, ts, value, unit_code)
        if metric == MetricType.PAR.value and context == UNDER_PANEL:
            await _add_shade_sample(parcel_id, ts, value, tenant_id, redis_state)
        return parcel_id
    except Exception as exc:  # noqa: BLE001 — must not abort the queued trigger
        logger.warning("record_parcel_reading: failed for device %s metric %s: %s", device_id, metric, exc)
        return None


async def _add_shade_sample(
    parcel_id: str, ts: float, par_under: float, tenant_id: str, redis_state: RedisState
) -> None:
    if not math.isfinite(par_under) or not 0.0 <= par_under <= _PAR_MAX:
        logger.warning(
            "shade: implausible PAR %s for parcel %s ignored (valid 0..%d)",
            par_under, parcel_id, int(_PAR_MAX),
        )
        return
    now = _now_ts()
    # Only readings near "now" pair with the current GHI and belong to today's sums.
    if ts - now > MAX_FUTURE_SKEW_S or now - ts > _SHADE_MAX_AGE_S:
        return
    ghi, ghi_ts = await _cached_ghi(parcel_id, tenant_id, redis_state)
    # No GHI, or sun down: no open-sky reference, so no sample (never assume daylight).
    if ghi is None or not math.isfinite(ghi) or ghi < MIN_GHI_WM2:
        return
    # The open-sky reference must be contemporary with the PAR reading.
    if ghi_ts is None or not math.isfinite(ghi_ts) or abs(ts - ghi_ts) > _GHI_MAX_SKEW_S:
        return
    day = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    await redis_state.add_shade_sample(tenant_id, parcel_id, day, par_under, PAR_PER_GHI * ghi, ts)


async def _resolve_parcel_from_device(device_id: str, tenant_id: str) -> str | None:
    """Parcel id of a device (see ``_resolve_device_owner``), or None."""
    owner = await _resolve_device_owner(device_id, tenant_id)
    return owner[0] if owner else None


async def _resolve_device_owner(device_id: str, tenant_id: str) -> tuple[str, str] | None:
    """Resolve (parcel_id, context) from a device's ``controlledAsset`` link.

    There is no id convention to fall back on: a `DeviceMeasurement` id ends in
    the measured property, and a `Device` id ends in the device's own external
    id — neither carries the parcel. Parsing one would return the tenant and the
    pipeline would compute against a parcel that does not exist. The link is a
    broker hop, so take the hop.

    ``hasAgriParcel``/``refAgriParcel`` stay as fallbacks for devices provisioned
    before the cutover and mean ``open_field``. The first ``controlledAsset``
    entry is the owner: a solar park means ``under_panel`` (parcel read from the
    entity itself or, if only the park is listed, from the park's
    ``hasAgriParcel``); a parcel means ``open_field``; anything else is ignored.
    Returns None when the owner cannot be resolved — the caller skips rather
    than guessing.
    """
    if not device_id or not tenant_id:
        return None

    device = await _read_entity(device_id, tenant_id, "device")
    if device is None:
        return None
    # An empty link states no owner: fall through to the legacy attributes.
    if parcel_link_targets(device.get("controlledAsset")):
        owner = owner_from_link(device.get("controlledAsset"))
        if owner is None:
            return None
        context, parcel_urn, park_urn = owner
        if parcel_urn is None:
            parcel_urn = await _parcel_of_park(park_urn, tenant_id)
            if not parcel_urn:
                logger.warning("Park %s of device %s has no parcel link", park_urn, device_id)
                return None
        # Same normalisation the rest of the module uses (sources.py builds
        # its parcel map this way, and _resolve_parcel_coords rebuilds the
        # URN from it): strip the prefix, keep any tenant segment.
        return parcel_urn.replace(PARCEL_PREFIX, ""), context
    for attr in ("hasAgriParcel", "refAgriParcel"):
        target = parcel_link_target(device.get(attr))
        if target.startswith(PARCEL_PREFIX):
            return target.replace(PARCEL_PREFIX, ""), OPEN_FIELD
    return None


async def _parcel_of_park(park_urn: str, tenant_id: str) -> str | None:
    """The parcel URN a solar park points at, or None (unreadable or unlinked)."""
    park = await _read_entity(park_urn, tenant_id, "park")
    if park is None:
        return None
    target = parcel_link_target(park.get("hasAgriParcel") or park.get("refAgriParcel"))
    return target if target.startswith(PARCEL_PREFIX) else None


async def _read_entity(entity_id: str, tenant_id: str, kind: str) -> dict | None:
    """One entity from the broker, or None when unreadable (an unreachable entity is not a parcel)."""
    from app.config import get_settings
    from nkz_platform_sdk.orion import OrionClient

    settings = get_settings()
    client = OrionClient(
        tenant_id,
        base_url=settings.orion_ld_url,
        context_url=settings.orion_ld_context,
    )
    try:
        entity = await client.get_entity(entity_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Cannot read %s %s to resolve its parcel: %s", kind, entity_id, exc)
        return None
    finally:
        try:
            await client.close()
        except Exception:  # noqa: BLE001
            pass
    return entity if isinstance(entity, dict) else None
