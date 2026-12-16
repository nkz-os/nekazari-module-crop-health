"""Daily FAO-56 soil water bucket: one step per closed day, corrected by probes.

The state in Redis is ``{"date", "sw_mm"}`` plus the last day's flows, the root
depth, the water below the roots (``sub_sw_mm``) and an anchor (the same water and
root depth at the end of an older day). When the roots grow they take their share
of the water below them, and when they shrink (another crop) they leave theirs
there; drainage from the root zone refills it. Without a state the whole crop
cycle is rebuilt from sowing; if its weather has gaps, the state of the previous
format is used instead, keeping its share of available water. Each scheduled run replays from the anchor
to yesterday with the latest rain, ET0 and irrigation, so late records reach the
balance, then moves the anchor to the latest stepped day <= yesterday - 7. A probe
correction becomes the anchor, so the replay never undoes it. A replay stopped by a
gap on an already-stepped day steps on from the saved day and keeps the anchor.
Only the scheduled run writes the state (step, then correction), each under a
short lock, and the saved date never moves backwards.
"""
from __future__ import annotations

import dataclasses
import logging
from datetime import date, timedelta

from app.engines.soil_water_balance import SoilWaterBalanceResult, soil_water_balance
from app.engines.subsoil import MAX_ROOT_DEPTH_MM, drain_into_subsoil, move_root
from app.engines.under_panel_stress import valid_theta_readings
from app.services.redis_state import StoreError
from app.services.soil_profile import soil_for_root

logger = logging.getLogger(__name__)

SPINUP_DAYS = 30
REPLAY_DAYS = 7
# A rebuild starts with an assumed water: far enough back for the rain to decide, not the assumption.
# How old a saved state may be is SPINUP_DAYS, not this.
REBUILD_MIN_DAYS = 90
REBUILD_MAX_DAYS = 400  # weather-api's longest daily range
BALANCE_LOCK_TTL_S = 120
# The day's flows saved with the state: all four, or the read-back has none.
DAY_FLOWS = ("precip_mm", "etc_mm", "actual_et_mm", "deep_percolation_mm")
# Everything a correction must carry over unchanged.
STATE_EXTRAS = DAY_FLOWS + ("root_depth_mm", "sub_sw_mm", "sub_assumed")


@dataclasses.dataclass(frozen=True)
class Stores:
    """Available water (mm) at the end of a day, above and below the root depth."""

    sw_mm: float
    sub_sw_mm: float
    root_depth_mm: float
    # The water below the roots is an assumption until rain has filled it once.
    sub_assumed: bool
    # Assumed water is in the root zone: at a cold start, or when the roots reach it. Cleared when rain fills it.
    sw_assumed: bool = False


def _root_awc(soil, root_depth_mm: float) -> float:
    s = soil_for_root(soil, root_depth_mm)
    return max(0.0, (s.field_capacity - s.wilting_point) * root_depth_mm)


def _sub_awc(soil, root_depth_mm: float) -> float:
    """Capacity between the roots and the maximum root depth."""
    if root_depth_mm >= MAX_ROOT_DEPTH_MM:
        return 0.0
    return max(0.0, _root_awc(soil, MAX_ROOT_DEPTH_MM) - _root_awc(soil, root_depth_mm))


def _same_share_below(sw_mm: float, soil, root_depth_mm: float) -> Stores:
    """Stores whose subsoil is as full as the root zone: an assumption."""
    awc, sub_awc = _root_awc(soil, root_depth_mm), _sub_awc(soil, root_depth_mm)
    share = min(1.0, max(0.0, sw_mm / awc)) if awc > 0 else 0.0
    return Stores(sw_mm, share * sub_awc, root_depth_mm, sub_assumed=sub_awc > 0)


def legacy_as_state(state: dict | None, soil, default_root_mm: float) -> dict | None:
    """The previous format's state in the current one; None when there is none to use."""
    converted = _from_legacy(state, soil, default_root_mm)
    if converted is None:
        return None
    day, stores = converted
    return {
        "date": day.isoformat(), **{k: state.get(k) for k in DAY_FLOWS},
        "sw_mm": stores.sw_mm, "root_depth_mm": stores.root_depth_mm,
        "sub_sw_mm": stores.sub_sw_mm, "sub_assumed": stores.sub_assumed, "sw_assumed": True,
    }


def rebuild_start(season_start: date | None, yesterday: date) -> date:
    """First day of a rebuild: sowing, at least REBUILD_MIN_DAYS and at most the daily range."""
    start = yesterday - timedelta(days=REBUILD_MIN_DAYS - 1)
    if season_start is not None:
        start = min(start, season_start)
    return max(start, yesterday - timedelta(days=REBUILD_MAX_DAYS - 1))


def _lock_key(tenant_id: str, parcel_id: str, zone_id: str | None = None) -> str:
    base = f"swd-lock:{tenant_id}:{parcel_id}"
    return f"{base}:{zone_id}" if zone_id else base


def soil_with_overrides(soil, fc: float | None, wp: float | None):
    """The soil with a zone's own field capacity / wilting point where given.

    The parcel's horizons do not describe that soil and are dropped.
    """
    update: dict = {}
    if fc is not None:
        update["field_capacity"] = fc
    if wp is not None:
        update["wilting_point"] = wp
    if not update:
        return soil
    return soil.model_copy(update={**update, "horizons": (), "root_zone_complete": True})


def _zone_kwargs(zone_id: str | None) -> dict:
    """Extra Redis arguments for a zone's state; none for the parcel's (as before zones)."""
    return {"zone_id": zone_id} if zone_id else {}


def step_day(
    sw_prev: float | None,
    precip_mm: float,
    et0_mm: float,
    kc: float,
    soil,
    root_depth_mm: float,
    depletion_p: float,
    irrigation_mm: float = 0.0,
) -> SoilWaterBalanceResult:
    """One closed day; ``sw_prev=None`` is the engine cold start."""
    soil = soil_for_root(soil, root_depth_mm)
    return soil_water_balance(
        sw_yesterday=sw_prev,
        precip_mm=precip_mm,
        irrigation_mm=irrigation_mm,
        etc_mm=et0_mm * kc,
        fc=soil.field_capacity,
        wp=soil.wilting_point,
        root_depth_mm=root_depth_mm,
        depletion_fraction_p=depletion_p,
        eto_mm=et0_mm,
        kc=kc,
    )


def balance_from_state(
    sw_mm: float,
    soil,
    root_depth_mm: float,
    depletion_p: float,
    flows: dict | None = None,
) -> SoilWaterBalanceResult:
    """The stored state read as a balance: Ks and stress from it, without stepping.

    Inflow, ETc, ETa and percolation (= excess) are the saved day's when all four
    are in ``flows``; otherwise they are unknown (``day_flows_known=False``),
    never a 0 mm read as real.
    """
    soil = soil_for_root(soil, root_depth_mm)
    result = soil_water_balance(
        sw_yesterday=sw_mm,
        precip_mm=0.0,
        irrigation_mm=0.0,
        etc_mm=0.0,
        fc=soil.field_capacity,
        wp=soil.wilting_point,
        root_depth_mm=root_depth_mm,
        depletion_fraction_p=depletion_p,
    )
    if not flows or any(flows.get(k) is None for k in DAY_FLOWS):
        return dataclasses.replace(result, day_flows_known=False)
    percolation = round(flows["deep_percolation_mm"], 2)
    return dataclasses.replace(
        result,
        inflow_mm=round(flows["precip_mm"], 2),
        etc_mm=round(flows["etc_mm"], 2),
        actual_et_mm=round(flows["actual_et_mm"], 2),
        deep_percolation_mm=percolation,
        excess_mm=percolation,  # the engine's excess is the percolation
    )


def day_flows(result: SoilWaterBalanceResult) -> dict | None:
    """The day's flows of a balance, in the state's keys; None when unknown."""
    if not result.day_flows_known:
        return None
    return {
        "precip_mm": result.inflow_mm,
        "etc_mm": result.etc_mm,
        "actual_et_mm": result.actual_et_mm,
        "deep_percolation_mm": result.deep_percolation_mm,
    }


def balance_from_stored(
    state: dict, soil, root_depth_mm: float, depletion_p: float
) -> SoilWaterBalanceResult:
    """A stored state read as a balance.

    The water refers to the root depth it was saved with; ``root_depth_mm`` (the
    caller's) applies only to a state saved without one.
    """
    saved_root = state.get("root_depth_mm")
    if isinstance(saved_root, (int, float)) and saved_root > 0:
        root_depth_mm = float(saved_root)
    result = balance_from_state(state["sw_mm"], soil, root_depth_mm, depletion_p, state)
    return _with_confidence(result, soil, state.get("sw_assumed") is True)


def _with_confidence(result: SoilWaterBalanceResult, soil, sw_assumed: bool) -> SoilWaterBalanceResult:
    """Low when the water or the soil under it rests on an assumption."""
    if sw_assumed or not soil_for_root(soil, result.root_depth_mm).root_zone_complete:
        return _low(result)
    return result


def _low(result: SoilWaterBalanceResult) -> SoilWaterBalanceResult:
    return dataclasses.replace(result, soil_moisture_confidence="low")


def _positive(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


def _stores(state: dict, soil, default_root_mm: float, prefix: str = "") -> Stores:
    """The state's (or, with ``prefix="anchor_"``, its anchor's) water and root depth.

    A state saved without the water below the roots gets the same share there.
    """
    sw = float(state[f"{prefix}sw_mm"])
    root = _positive(state.get(f"{prefix}root_depth_mm")) or default_root_mm
    sub = state.get(f"{prefix}sub_sw_mm")
    if isinstance(sub, bool) or not isinstance(sub, (int, float)):
        return _same_share_below(sw, soil, root)
    return Stores(
        sw, float(sub), root,
        sub_assumed=state.get(f"{prefix}sub_assumed") is True,
        sw_assumed=state.get(f"{prefix}sw_assumed") is True,
    )


def _anchor(
    state: dict | None, soil, default_root_mm: float, tenant_id: str, parcel_id: str
) -> tuple[date, Stores] | None:
    """The state's anchor (day and water); None when absent or malformed."""
    if not state or state.get("anchor_date") is None:
        return None
    sw = state.get("anchor_sw_mm")
    try:
        day = date.fromisoformat(state["anchor_date"])
        if isinstance(sw, bool) or not isinstance(sw, (int, float)):
            raise ValueError("anchor_sw_mm is not a number")
    except (TypeError, ValueError) as exc:
        logger.warning("daily_balance: malformed anchor for %s/%s, ignored: %s", tenant_id, parcel_id, exc)
        return None
    return day, _stores(state, soil, default_root_mm, "anchor_")


def _step_stores(
    before: Stores | None, root_depth_mm: float, soil, precip_mm: float, et0_mm: float,
    kc: float, depletion_p: float, irrigation_mm: float,
) -> tuple[SoilWaterBalanceResult, Stores]:
    """One closed day with the roots at ``root_depth_mm``; ``before=None`` is a cold start."""
    awc, sub_awc = _root_awc(soil, root_depth_mm), _sub_awc(soil, root_depth_mm)
    if before is None:
        # The engine starts at half of the available water; the subsoil does too.
        sw, sub, sub_assumed, sw_assumed = None, 0.5 * sub_awc, sub_awc > 0, True
    else:
        sw, sub = move_root(
            before.sw_mm, before.sub_sw_mm,
            _root_awc(soil, before.root_depth_mm), _sub_awc(soil, before.root_depth_mm), awc,
        )
        sub_assumed = before.sub_assumed
        sw_assumed = before.sw_assumed or (sub_assumed and root_depth_mm > before.root_depth_mm)
    result = step_day(
        sw, precip_mm, et0_mm, kc, soil, root_depth_mm, depletion_p, irrigation_mm=irrigation_mm,
    )
    # Drainage out of the root zone stays the day's deep percolation, as FAO-56 defines it.
    sub, _ = drain_into_subsoil(result.deep_percolation_mm, sub, sub_awc)
    if sub >= sub_awc:
        sub_assumed = False
    if result.deep_percolation_mm > 0:
        sw_assumed = False  # full: what was there before no longer matters
    return result, Stores(result.sw_mm, sub, root_depth_mm, sub_assumed, sw_assumed)


def _from_legacy(state: dict | None, soil, default_root_mm: float) -> tuple[date, Stores] | None:
    """The previous format's water as the same share of the available water.

    It was computed with the first horizon alone.
    """
    if not state:
        return None
    try:
        day, sw = date.fromisoformat(state["date"]), float(state["sw_mm"])
    except (KeyError, TypeError, ValueError):
        return None
    root = _positive(state.get("root_depth_mm")) or default_root_mm
    fc, wp = soil.field_capacity, soil.wilting_point
    if soil.horizons:
        fc, wp = soil.horizons[0].fc, soil.horizons[0].wp
    old_awc = (fc - wp) * root
    if old_awc <= 0:
        return None
    share = min(1.0, max(0.0, sw / old_awc))
    stores = _same_share_below(share * _root_awc(soil, root), soil, root)
    return day, dataclasses.replace(stores, sw_assumed=True)


async def advance_daily_balance(
    redis_state,
    tenant_id: str,
    parcel_id: str,
    *,
    soil,
    root_depth_mm: float,
    root_on,
    depletion_p: float,
    kc_on,
    today: date,
    fetch,
    fetch_irrigation=None,
    zone_id: str | None = None,
    zone_version: str | None = None,
    eto_daily: dict[date, float] | None = None,
    season_start: date | None = None,
) -> SoilWaterBalanceResult | None:
    """Replay the stored balance from its anchor up to yesterday; None when nothing trustworthy exists.

    ``root_on(day)`` and ``kc_on(day)`` give each day's root depth (mm) and crop
    coefficient; ``root_depth_mm`` is today's, for a state saved without one.
    Without a usable state the balance is rebuilt from ``season_start``.

    ``fetch_irrigation=None`` means no irrigation source (every day 0 mm).

    With ``zone_id`` the state is the zone's own and ``soil`` the zone's. ``eto_daily``
    replaces the parcel ET0 on the days it has; rain, irrigation, Kc and root depth
    stay the parcel's. A stored ``zone_version`` different from
    ``zone_version`` (the zone changed) restarts from the parcel's state.
    """
    zkw = _zone_kwargs(zone_id)
    key = _lock_key(tenant_id, parcel_id, zone_id)
    acquired = await redis_state.try_lock(key, BALANCE_LOCK_TTL_S)
    if not acquired:
        logger.info(
            "daily_balance: lock not acquired (%s) for %s/%s, skipping", acquired, tenant_id, parcel_id
        )
        return None
    try:
        try:
            state = await redis_state.get_balance_state(tenant_id, parcel_id, **zkw)
            if zone_id and (state is None or state.get("zone_version") != zone_version):
                reason = "zone_state_missing" if state is None else "zone_version_changed"
                logger.info(
                    "daily_balance: reason=%s tenant=%s parcel=%s zone=%s stored=%s received=%s",
                    reason, tenant_id, parcel_id, zone_id,
                    None if state is None else state.get("zone_version"), zone_version,
                )
                parcel_state = await redis_state.get_balance_state(tenant_id, parcel_id)
                if parcel_state is None:
                    logger.info(
                        "daily_balance: reason=%s fallback=fresh tenant=%s parcel=%s zone=%s",
                        reason, tenant_id, parcel_id, zone_id,
                    )
                # No parcel state: the old zone state is dropped too (fresh anchor).
                state = parcel_state
        except StoreError as exc:
            logger.warning(
                "daily_balance: state unreadable for %s/%s, skipping: %s", tenant_id, parcel_id, exc
            )
            return None

        yesterday = today - timedelta(days=1)
        window_start = yesterday - timedelta(days=SPINUP_DAYS)
        state_result = None
        state_day = None
        if state is not None and date.fromisoformat(state["date"]) >= window_start:
            # Only a state inside the replay window may stand in for today's balance.
            state_result = balance_from_stored(state, soil, root_depth_mm, depletion_p)
            state_day = date.fromisoformat(state["date"])

        # Replay base: the anchor, else the state itself (saved before anchors), else a rebuild.
        anchor = _anchor(state, soil, root_depth_mm, tenant_id, parcel_id)
        if anchor is not None and anchor[0] >= window_start:
            base = anchor
        elif state_day is not None:
            base = (state_day, _stores(state, soil, root_depth_mm))
        else:
            base = None
        legacy = None
        if base is not None:
            start, stores = base[0] + timedelta(days=1), base[1]
        else:
            start, stores = rebuild_start(season_start, yesterday), None
            try:
                old = await redis_state.get_legacy_balance_state(tenant_id, parcel_id, **zkw)
            except StoreError as exc:
                logger.warning("daily_balance: previous state unreadable for %s/%s: %s", tenant_id, parcel_id, exc)
                old = None
            if old is None or not zone_id or old.get("zone_version") == zone_version:
                legacy = _from_legacy(old, soil, root_depth_mm)
            if legacy is not None and legacy[0] < window_start:
                legacy = None
            if legacy is not None:
                state_result = _low(balance_from_state(
                    legacy[1].sw_mm, soil, legacy[1].root_depth_mm, depletion_p))

        if start > yesterday:
            return state_result

        daily = await fetch(tenant_id, parcel_id, start, yesterday)
        if daily is not None and eto_daily:
            daily = dict(daily)
            for day, eto in eto_daily.items():
                row = daily.get(day.isoformat())
                if row is not None and row[0] is not None:
                    daily[day.isoformat()] = (row[0], eto)
        if daily is None:
            logger.warning(
                "daily_balance: weather unavailable for %s/%s, keeping previous state",
                tenant_id, parcel_id,
            )
            return _low(state_result) if state_result is not None else None
        irrigation = {}
        if fetch_irrigation is not None:
            irrigation = await fetch_irrigation(tenant_id, parcel_id, start, yesterday)
            if irrigation is None:
                logger.warning(
                    "daily_balance: irrigation unavailable for %s/%s, keeping previous state",
                    tenant_id, parcel_id,
                )
                return _low(state_result) if state_result is not None else None

        anchor_limit = yesterday - timedelta(days=REPLAY_DAYS)

        def step_from(day: date, stores: Stores | None):
            """Step from ``day`` to yesterday; stops at the first day without rain or ET0."""
            result = last_day = anchor = gap = None
            while day <= yesterday:
                precip, et0 = daily.get(day.isoformat(), (None, None))
                if precip is None or et0 is None:
                    logger.warning(
                        "daily_balance: no rain/ET0 for %s/%s on %s, stepping stopped",
                        tenant_id, parcel_id, day.isoformat(),
                    )
                    gap = day
                    break
                result, stores = _step_stores(
                    stores, root_on(day), soil, precip, et0, kc_on(day), depletion_p,
                    irrigation.get(day.isoformat(), 0.0),
                )
                last_day = day
                if day <= anchor_limit:
                    anchor = (day, stores)
                day += timedelta(days=1)
            return result, last_day, anchor, gap, stores

        result, last_day, stepped_anchor, gap, end = step_from(start, stores)
        if legacy is not None and gap is not None:
            logger.warning(
                "daily_balance: rebuild of %s/%s stopped at %s, stepping on from the previous state of %s",
                tenant_id, parcel_id, gap.isoformat(), legacy[0].isoformat(),
            )
            result = step_from(legacy[0] + timedelta(days=1), legacy[1])[0]
            # Not saved: a saved state would end the rebuild, which is tried again on the next run.
            return _low(result if result is not None else state_result)
        new_anchor = stepped_anchor or base
        if state_day is not None and gap is not None and gap <= state_day:
            # A gap on an old, already-stepped day: never move the state backwards; step on
            # from the saved day and keep the anchor so the next run retries the replay.
            logger.warning(
                "daily_balance: replay of %s/%s stopped at %s before the saved %s, stepping on from the saved day",
                tenant_id, parcel_id, gap.isoformat(), state_day.isoformat(),
            )
            result, last_day, _, _, end = step_from(
                state_day + timedelta(days=1), _stores(state, soil, root_depth_mm))
            new_anchor = base

        if result is None:
            return _low(state_result) if state_result is not None else None

        if last_day < window_start:
            return None  # a rebuild cut long ago says nothing about today; tried again on the next run
        if new_anchor is None:
            # A rebuild that stopped before any day was a week old: its last day.
            new_anchor = (last_day, end)
        await redis_state.set_balance_state(
            tenant_id, parcel_id, last_day.isoformat(), result.sw_mm,
            root_depth_mm=end.root_depth_mm, sub_sw_mm=end.sub_sw_mm,
            sub_assumed=end.sub_assumed, sw_assumed=end.sw_assumed, **day_flows(result),
            anchor_date=new_anchor[0].isoformat(), anchor_sw_mm=new_anchor[1].sw_mm,
            anchor_root_depth_mm=new_anchor[1].root_depth_mm,
            anchor_sub_sw_mm=new_anchor[1].sub_sw_mm,
            anchor_sub_assumed=new_anchor[1].sub_assumed, anchor_sw_assumed=new_anchor[1].sw_assumed,
            **zkw, **({"zone_version": zone_version} if zone_id else {}),
        )
        result = _with_confidence(result, soil, end.sw_assumed)
        return _low(result) if last_day < yesterday else result
    finally:
        await redis_state.unlock(key)


async def correct_balance_state(
    redis_state,
    tenant_id: str,
    parcel_id: str,
    readings: list,
    soil,
    root_depth_mm: float,
    awc_mm: float,
    now_ts: float,
    zone_id: str | None = None,
) -> float | None:
    """Pull the stored water toward the probe mean; the state date is unchanged.

    With ``zone_id`` it corrects that zone's state only.

    The corrected water becomes the anchor, so the next replay starts from it.
    """
    used = valid_theta_readings(readings, now_ts)
    if not used:
        return None
    theta = sum(t for _, t in used) / len(used)
    wp = soil_for_root(soil, root_depth_mm).wilting_point
    sw = min(max((theta - wp) * root_depth_mm, 0.0), awc_mm)

    key = _lock_key(tenant_id, parcel_id, zone_id)
    zkw = _zone_kwargs(zone_id)
    if not await redis_state.try_lock(key, BALANCE_LOCK_TTL_S):
        return None
    try:
        try:
            state = await redis_state.get_balance_state(tenant_id, parcel_id, **zkw)
        except StoreError as exc:
            logger.warning(
                "daily_balance: state unreadable for %s/%s, no correction: %s", tenant_id, parcel_id, exc
            )
            return None
        if state is None:
            return None
        await redis_state.set_balance_state(
            tenant_id, parcel_id, state["date"], sw,
            **{k: state.get(k) for k in STATE_EXTRAS},
            anchor_date=state["date"], anchor_sw_mm=sw, anchor_root_depth_mm=root_depth_mm,
            anchor_sub_sw_mm=state.get("sub_sw_mm"), anchor_sub_assumed=state.get("sub_assumed"),
            **zkw, **({"zone_version": state.get("zone_version")} if zone_id else {}),
        )
        return sw
    finally:
        await redis_state.unlock(key)
