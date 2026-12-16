"""Both assessment paths read the day's Kc on the curve, and drop what a missing Kc leaves stale."""
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from app.schemas import SoilProperties
from app.services import context_client, pipeline
from app.services.crop_kc import UNREACHABLE, CropKc
from app.services.zone_inputs import ZoneInputs
from app.services.zonation import Zone
from tests.test_pipeline_under_panel_stress import STATE, FakeRedis, _entity, _setup, _trigger
from tests.test_zone_balance import ZoneFakeRedis, _rows

FLAT = {"available": True, "reason": None, "perennial": False, "confidence": "medium", "kcBeforeSowing": 0.4,
        "days": {"points": [[0, 0.4], [400, 0.4]]}, "thermal": None}
NONE = {"available": False, "reason": "no_stage_lengths", "perennial": False}
# An annual crop without degree days: a constant 300 mm root.
CYCLE = {"species": "TRZDU", "gdd": None, "gdd_by_day": {}, "season_start": None}
SOIL = SoilProperties(field_capacity=0.30, wilting_point=0.10)
TODAY = date(2026, 12, 16)
YESTERDAY = TODAY - timedelta(days=1)


def _curve(monkeypatch, answer):
    asked = []

    async def get(species, sowing, **site):
        asked.append((species, sowing))
        return answer

    monkeypatch.setattr(context_client, "get_kc_curve", get)
    return asked


async def _sensor_run(monkeypatch, answer):
    published, _ = _setup(monkeypatch)

    async def crop(parcel_id, tenant_id):
        return context_client.CurrentCrop(species="TRZDU", variety=None, season_start="2026-06-01", lifecycle="annual")

    async def gdd(*a, **k):
        return None

    monkeypatch.setattr(context_client, "read_current_crop", crop)
    monkeypatch.setattr(pipeline, "_fetch_gdd", gdd)
    asked = _curve(monkeypatch, answer)
    await _trigger(FakeRedis(state=dict(STATE)))
    assert asked == [("TRZDU", date(2026, 6, 1))]
    return _entity(published), [a for _, a in published["deletes"]]


@pytest.mark.asyncio
async def test_the_sensor_path_publishes_the_curves_kc(monkeypatch):
    entity, deleted = await _sensor_run(monkeypatch, FLAT)
    assert entity["kc"]["value"] == 0.4 and entity["soilWaterMm"]["value"] == 40.0
    assert "kc" not in deleted and not set(pipeline._BALANCE_ATTRS) & set(deleted)


@pytest.mark.asyncio
async def test_a_crop_without_a_curve_loses_balance_and_kc_also_in_the_broker(monkeypatch):
    entity, deleted = await _sensor_run(monkeypatch, NONE)
    assert not {"kc", *pipeline._BALANCE_ATTRS} & set(entity)
    assert {"kc", *pipeline._BALANCE_ATTRS} <= set(deleted)


@pytest.mark.asyncio
async def test_without_answer_the_stored_balance_stays_and_is_low_confidence(monkeypatch):
    entity, deleted = await _sensor_run(monkeypatch, None)
    assert entity["soilWaterMm"]["value"] == 40.0 and entity["soilWaterConfidence"]["value"] == "low"
    assert "kc" not in entity and "kc" in deleted


# ── Scheduled run ──────────────────────────────────────────────────────────

def _weather(monkeypatch):
    async def daily(tenant, parcel, start, end):
        n = (end - start).days + 1
        return {(start + timedelta(days=i)).isoformat(): (0.0, 2.0) for i in range(n)}

    async def irrigation(*a):
        return {}

    monkeypatch.setattr(pipeline, "_fetch_daily_water", daily)
    monkeypatch.setattr(pipeline, "_fetch_irrigation", irrigation)


async def _whole(redis, kc):
    return await pipeline._scheduled_balance(redis, "t", "p1", SOIL, 300.0, 0.5, kc, TODAY, 0.0, CYCLE)


@pytest.mark.asyncio
async def test_each_day_is_stepped_with_its_own_kc(monkeypatch):
    _weather(monkeypatch)
    redis = ZoneFakeRedis()
    await redis.set_balance_state("t", "p1", (TODAY - timedelta(days=3)).isoformat(), 60.0, root_depth_mm=300.0)
    res = await _whole(redis, CropKc({TODAY - timedelta(days=2): 0.5, YESTERDAY: 1.0}.__getitem__))
    assert res.sw_mm == pytest.approx(60.0 - 2.0 * 0.5 - 2.0 * 1.0)
    assert res.soil_moisture_confidence != "low"


@pytest.mark.asyncio
async def test_a_low_confidence_kc_makes_the_balance_low(monkeypatch):
    _weather(monkeypatch)
    redis = ZoneFakeRedis()
    await redis.set_balance_state("t", "p1", (TODAY - timedelta(days=2)).isoformat(), 60.0, root_depth_mm=300.0)
    assert (await _whole(redis, CropKc(lambda d: 0.4, low=True))).soil_moisture_confidence == "low"


def _zonal():
    zones = [Zone(z, {}, zone_version="v1", area_ha=1.0) for z in ("zA", "zB")]
    inputs = {z.zone_id: ZoneInputs(zone=z, weather={}, weather_daily=_rows(2.0), sensors={},
                                    fidelity={"balance": "unavailable"}) for z in zones}
    return zones, inputs


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,kept", [(UNREACHABLE, True), ("no_stage_lengths", False)])
async def test_without_kc_nothing_is_stepped_nor_lost(monkeypatch, reason, kept):
    _weather(monkeypatch)
    redis = ZoneFakeRedis()
    day = (TODAY - timedelta(days=3)).isoformat()
    for zone in ({}, {"zone_id": "zA", "zone_version": "v1"}):
        await redis.set_balance_state("t", "p1", day, 33.0, root_depth_mm=300.0, **zone)
    before = {k: dict(v) for k, v in redis.store.items()}
    kc = CropKc(None, reason=reason)

    whole = await _whole(redis, kc)
    zones, inputs = _zonal()
    by_zone = await pipeline._scheduled_zone_balances(
        "urn:p1", "p1", "t", zones, inputs,
        {**CYCLE, "soil": SOIL, "root_depth_mm": 300.0, "kc": kc, "now": datetime(2026, 12, 16, tzinfo=timezone.utc)},
        redis_state=redis, depletion_p=0.5, now_ts=0.0)

    assert redis.store == before
    if kept:
        assert (whole.sw_mm, whole.soil_moisture_confidence) == (33.0, "low")
        assert {z: b.sw_mm for z, b in by_zone.items()} == {"zA": 33.0}
    else:
        assert whole is None and by_zone == {}


# ── Stale attributes of a zone ─────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("entity,status,expected", [
    ({"id": "z", "phenologyStage": {}}, None, pipeline._BALANCE_ATTRS),
    ({"id": "z"}, 404, (pipeline._BALANCE_ATTRS[0], pipeline._STAGE_ATTRS[0])),  # it never had them: one request each
    ({"id": "z", "soilWaterMm": {}, "phenologyStage": {}}, None, ()),
    ({"id": "z", "soilWaterMm": {}}, None, pipeline._STAGE_ATTRS),
])
async def test_a_zone_only_drops_the_groups_it_has_lost(monkeypatch, entity, status, expected):
    deleted = []

    class Client:
        def __init__(self, *a, **k): pass
        async def close(self): pass

        async def delete_entity_attr(self, entity_id, attr):
            deleted.append(attr)
            if status:
                req = httpx.Request("DELETE", "http://o")
                raise httpx.HTTPStatusError("e", request=req, response=httpx.Response(status, request=req))

    monkeypatch.setattr("nkz_platform_sdk.orion.OrionClient", Client)
    await pipeline._clear_stale_water_stress(entity, "t", zone=True)
    assert deleted == list(expected)
