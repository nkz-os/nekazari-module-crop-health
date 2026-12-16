"""The stored balance when the roots grow or shrink, and its first run on the new state."""
from datetime import date, timedelta

import pytest

from app.engines.root_zone import SoilHorizon
from app.schemas import SoilProperties
from app.services.daily_balance import advance_daily_balance, correct_balance_state, rebuild_start
from app.services.redis_state import ParcelReading, RedisState
from app.services.soil_profile import soil_for_root

SOIL = SoilProperties(field_capacity=0.27, wilting_point=0.12)  # 0.15 mm per mm
LAYERED = SoilProperties(horizons=(SoilHorizon(0, 30, 0.30, 0.10), SoilHorizon(30, 100, 0.40, 0.25)))
TODAY = date(2026, 12, 16)
YESTERDAY = TODAY - timedelta(days=1)


class Store:
    def __init__(self, state=None, legacy=None):
        self.state, self.legacy, self.writes = state, legacy, 0

    async def get_balance_state(self, tenant_id, parcel_id, zone_id=None):
        return self.state

    async def get_legacy_balance_state(self, tenant_id, parcel_id, zone_id=None):
        return self.legacy

    async def set_balance_state(self, tenant_id, parcel_id, day, sw_mm, **extras):
        self.writes += 1
        self.state = {"date": day, "sw_mm": sw_mm, **{k: v for k, v in extras.items() if v is not None}}
        return True

    async def try_lock(self, key, ttl_s):
        return True

    async def unlock(self, key):
        return None


def weather(rain=0.0, et0=0.0, missing=(), days=None):
    async def fetch(tenant_id, parcel_id, start, end):
        fetch.calls.append((start, end))
        out, d = {}, start
        while d <= end:
            out[d.isoformat()] = (None, None) if d in missing else (days or {}).get(d, (rain, et0))
            d += timedelta(days=1)
        return out

    fetch.calls = []
    return fetch


async def no_weather(tenant_id, parcel_id, start, end):
    return None


def saved(sw, root, sub, day=YESTERDAY - timedelta(days=1), **extra):
    return {"date": day.isoformat(), "sw_mm": sw, "root_depth_mm": root, "sub_sw_mm": sub, **extra}


async def advance(store, fetch, root_on, soil=SOIL, kc_on=lambda day: 1.0, **kw):
    return await advance_daily_balance(
        store, "tenant-a", "p-1", soil=soil, root_depth_mm=root_on(YESTERDAY), root_on=root_on,
        kc_on=kc_on, depletion_p=0.5, today=TODAY, fetch=fetch, **kw)


@pytest.mark.asyncio
async def test_growing_roots_bring_the_water_of_the_soil_they_reach():
    # 300 mm full (45 mm); the subsoil (75 mm of capacity) is full too.
    store = Store(saved(45.0, 300.0, 75.0))
    res = await advance(store, weather(), lambda d: 600.0)
    assert (res.sw_mm, res.awc_mm, res.stress_level) == (pytest.approx(90.0), pytest.approx(90.0), "none")
    assert store.state["sub_sw_mm"] == pytest.approx(30.0)


@pytest.mark.asyncio
async def test_growing_into_dry_soil_shows_the_real_stress():
    res = await advance(Store(saved(30.0, 300.0, 0.0)), weather(), lambda d: 600.0)
    assert (res.sw_mm, res.stress_level) == (pytest.approx(30.0), "moderate")


@pytest.mark.asyncio
async def test_shrinking_roots_give_no_false_excess():
    store = Store(saved(90.0, 600.0, 30.0))
    res = await advance(store, weather(), lambda d: 200.0)
    assert (res.sw_mm, res.excess_mm, res.deep_percolation_mm) == (pytest.approx(30.0), 0.0, 0.0)
    assert store.state["sub_sw_mm"] == pytest.approx(90.0)


@pytest.mark.asyncio
async def test_mass_is_closed_while_roots_grow_and_rain_drains():
    start = YESTERDAY - timedelta(days=6)
    store = Store(saved(40.0, 300.0, 20.0, day=start - timedelta(days=1)))
    await advance(store, weather(rain=8.0), lambda d: 300.0 + 20.0 * (d - start).days)
    assert store.state["sw_mm"] + store.state["sub_sw_mm"] == pytest.approx(60.0 + 7 * 8.0, abs=0.1)


@pytest.mark.asyncio
async def test_repeating_the_replay_does_not_add_the_new_layer_twice():
    root_on = lambda d: 300.0 + 5.0 * (d - date(2026, 12, 1)).days  # noqa: E731
    store = Store(saved(40.0, root_on(date(2026, 12, 5)), 60.0, day=date(2026, 12, 5)))
    first = await advance(store, weather(et0=1.0), root_on)
    again = await advance(store, weather(et0=1.0), root_on)
    assert again.sw_mm == pytest.approx(first.sw_mm, abs=0.05)


@pytest.mark.asyncio
async def test_layers_are_read_at_the_root_of_each_day():
    store = Store(saved(60.0, 300.0, 75.0))
    res = await advance(store, weather(), lambda d: 500.0, soil=LAYERED)
    assert res.awc_mm == pytest.approx(0.20 * 300 + 0.15 * 200)


@pytest.mark.asyncio
async def test_confidence_is_low_while_assumed_water_is_in_the_roots():
    cold = Store()
    grown = await advance(cold, weather(et0=1.0), lambda d: 300.0 + (d - date(2026, 11, 1)).days)
    assert grown.soil_moisture_confidence == "low"
    still = await advance(Store(), weather(et0=1.0), lambda d: 300.0)
    assert still.soil_moisture_confidence == "low"
    for root_on in (lambda d: 300.0, lambda d: 300.0 + (d - date(2026, 11, 1)).days):
        wet = await advance(Store(), weather(rain=20.0), root_on)
        assert wet.soil_moisture_confidence == "medium"


def test_rebuild_starts_at_sowing_and_at_least_ninety_days_back():
    assert rebuild_start(date(2026, 8, 20), YESTERDAY) == date(2026, 8, 20)
    assert rebuild_start(date(2026, 12, 12), YESTERDAY) == YESTERDAY - timedelta(days=89)
    assert rebuild_start(None, YESTERDAY) == YESTERDAY - timedelta(days=89)
    assert rebuild_start(date(2020, 1, 1), YESTERDAY) == YESTERDAY - timedelta(days=399)


@pytest.mark.asyncio
async def test_first_run_rebuilds_the_cycle_in_one_request_with_each_days_root_and_kc():
    sowing = date(2026, 9, 1)
    kcs, roots = [], []

    def kc_on(d):
        kcs.append(d)
        return 0.7

    def root_on(d):
        roots.append(d)
        return 150.0 + 2.0 * (d - sowing).days

    store, fetch = Store(legacy={"date": YESTERDAY.isoformat(), "sw_mm": 1.0, "root_depth_mm": 262.0}), weather(1.0, 1.0)
    res = await advance(store, fetch, root_on, kc_on=kc_on, season_start=sowing)
    assert fetch.calls == [(sowing, YESTERDAY)]
    assert kcs[0] == sowing and len(set(kcs)) == 106 and set(kcs) <= set(roots)
    assert res.sw_mm > 1.0  # the old state's water is not used


@pytest.mark.asyncio
async def test_a_rebuild_equals_stepping_day_by_day():
    sowing = date(2026, 11, 10)
    root_on = lambda d: 150.0 + 3.0 * max(0, (d - sowing).days)  # noqa: E731
    series = weather(days={sowing + timedelta(days=i): (float(i % 5), 1.5) for i in range(60)})
    whole = Store()
    await advance(whole, series, root_on, season_start=sowing)
    daily = Store()
    for i in range(5, -1, -1):
        day = TODAY - timedelta(days=i)
        await advance_daily_balance(
            daily, "tenant-a", "p-1", soil=SOIL, root_depth_mm=root_on(day), root_on=root_on,
            kc_on=lambda d: 1.0, depletion_p=0.5, today=day, fetch=series, season_start=sowing)
    for key in ("date", "root_depth_mm", "anchor_date"):
        assert whole.state[key] == daily.state[key]
    for key in ("sw_mm", "sub_sw_mm", "anchor_sw_mm", "anchor_sub_sw_mm"):
        assert whole.state[key] == pytest.approx(daily.state[key], abs=0.02)


LEGACY = {"date": (YESTERDAY - timedelta(days=2)).isoformat(), "sw_mm": 10.0, "root_depth_mm": 500.0}


@pytest.mark.asyncio
async def test_missing_days_fall_back_to_the_old_state_keeping_its_level():
    store = Store(legacy=dict(LEGACY))
    fetch = weather(missing=(YESTERDAY - timedelta(days=10),))
    res = await advance(store, fetch, lambda d: 500.0, soil=soil_for_root(LAYERED, 500.0))
    # 10 of 100 mm with the first horizon alone -> 10 % of the root zone's 90 mm.
    assert (res.sw_mm, res.sw_ratio) == (pytest.approx(9.0), pytest.approx(0.1))
    assert res.soil_moisture_confidence == "low"
    # Nothing is saved: a saved state would end the rebuild, which is tried again the next night.
    assert store.writes == 0 and store.legacy == LEGACY
    again = await advance(store, weather(), lambda d: 500.0, soil=soil_for_root(LAYERED, 500.0))
    assert again.sw_ratio == pytest.approx(0.5) and store.writes == 1


@pytest.mark.asyncio
async def test_no_weather_on_the_first_run_reads_the_old_state_and_writes_nothing():
    store = Store(legacy=dict(LEGACY))
    res = await advance(store, no_weather, lambda d: 300.0)
    assert res.sw_ratio == pytest.approx(10 / 75, abs=1e-3) and res.soil_moisture_confidence == "low"
    assert store.writes == 0


@pytest.mark.asyncio
async def test_missing_days_without_an_old_state_save_what_was_stepped():
    store = Store()
    res = await advance(store, weather(missing=(YESTERDAY,)), lambda d: 300.0)
    assert store.state["date"] == (YESTERDAY - timedelta(days=1)).isoformat()
    assert res.soil_moisture_confidence == "low"


@pytest.mark.asyncio
async def test_a_rebuild_cut_long_ago_is_not_todays_balance():
    store = Store()
    assert await advance(store, weather(missing=(YESTERDAY - timedelta(days=40),)), lambda d: 300.0) is None
    assert store.writes == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("age,used", [(30, True), (31, False)])
async def test_the_longer_rebuild_does_not_make_an_old_state_valid(age, used):
    old = saved(1.0, 300.0, 0.0, day=YESTERDAY - timedelta(days=age))
    fetch = weather()
    res = await advance(Store(dict(old)), fetch, lambda d: 300.0)
    assert fetch.calls[0][0] == (YESTERDAY - timedelta(days=age - 1 if used else 89))
    assert (res.sw_mm == pytest.approx(1.0)) is used
    failed = await advance(Store(dict(old)), no_weather, lambda d: 300.0)
    assert (failed is not None) is used


@pytest.mark.asyncio
async def test_a_probe_replaces_the_root_water_and_keeps_the_subsoil():
    store = Store(saved(30.0, 300.0, 50.0, sub_assumed=True, sw_assumed=True))
    now = 1_800_000_000.0
    reading = ParcelReading(device_id="d-1", ts=now - 60, value=20.0, unit_code="P1")
    await correct_balance_state(store, "tenant-a", "p-1", [reading], SOIL, 300.0, 45.0, now)
    s = store.state
    assert (s["sw_mm"], s["sub_sw_mm"], s["anchor_sub_sw_mm"]) == (pytest.approx(24.0), 50.0, 50.0)
    assert s["sub_assumed"] is True and not s.get("sw_assumed")


def test_the_new_state_has_its_own_key():
    assert RedisState.balance_key("t", "p", "z") != RedisState.legacy_balance_key("t", "p", "z")
    assert RedisState.legacy_balance_key("t", "p") == "swd:t:p"
    assert RedisState.legacy_balance_key("t", "p", "z") == "swd:t:p:z"
