"""A crop without a sourced stage table: no degree days and no stage, and a root that grows by date."""
from datetime import date, timedelta

import pytest

from app.schemas import StageTable
from app.services import context_client, pipeline, weekly_report
from app.services.crop_kc import CropKc, crop_kc
from tests.test_pipeline_under_panel_stress import STATE, FakeRedis, _entity, _setup, _trigger
from tests.test_scheduled_daily_balance import TENANT, URN, YDAY, _rollup_entity, _setup_scheduled
from tests.test_scheduled_daily_balance import FakeRedis as ScheduledRedis

SOWING = date(2026, 12, 1)
CURVE = {"available": True, "perennial": False, "confidence": "low", "kcBeforeSowing": 0.4, "thermal": None,
         "days": {"points": [[0, 0.4], [60, 0.4], [100, 1.15], [140, 1.15], [180, 0.5]]}}


def test_the_curve_says_when_the_crop_is_full_grown_and_whether_it_is_perennial():
    kc = crop_kc(CURVE, SOWING, {}, None, date(2026, 12, 16), 0.85)
    assert (kc.full_day, kc.perennial) == (100.0, False)
    assert crop_kc({"perennial": True, "available": False}, None, {}, None, SOWING, 0.85).perennial


def test_the_root_grows_by_date_to_the_start_of_mid_season():
    kc = CropKc(lambda d: 0.4, full_day=100.0)
    root_on = pipeline._root_by_day("PIBSX", None, {}, SOWING, date(2027, 5, 1), kc)
    assert root_on(SOWING - timedelta(days=5)) == 150.0
    assert root_on(SOWING + timedelta(days=49)) == pytest.approx(150.0 + 650.0 / 2)
    assert root_on(SOWING + timedelta(days=99)) == root_on(date(2027, 5, 1)) == 800.0


def test_degree_days_win_over_the_date():
    kc = CropKc(lambda d: 0.4, full_day=100.0)
    assert pipeline._resolve_root_depth("TRZAX", 100.0, None, kc, SOWING, SOWING) == pytest.approx(220.0)


@pytest.mark.parametrize("species,kc", [
    ("MEDSA", CropKc(lambda d: 0.85, perennial=True)), ("VITVI", None), ("PRNDU", None), ("OLVEU", None)])
def test_a_perennial_has_its_full_root(species, kc):
    root_on = pipeline._root_by_day(species, 10.0, {SOWING: 1.0}, SOWING, date(2026, 12, 15), kc)
    assert {root_on(SOWING), root_on(date(2026, 12, 15))} == {800.0}


async def _sensor_run(monkeypatch, table, gdd):
    published, _ = _setup(monkeypatch)

    async def crop(parcel_id, tenant_id):
        return context_client.CurrentCrop(species="VICSA", variety=None, season_start="2026-06-01", lifecycle="annual")

    async def stages(*a, **k):
        return table

    async def season(*a, **k):
        asked.append(a)
        return gdd

    asked = []
    monkeypatch.setattr(context_client, "read_current_crop", crop)
    monkeypatch.setattr(context_client, "get_phenology_stages", stages)
    monkeypatch.setattr(pipeline, "_fetch_gdd", season)

    async def emit(assessment, tenant_id, now, stage_name):
        published["event_stage"] = stage_name

    monkeypatch.setattr(pipeline, "_emit_assessment_side_effects", emit)
    await _trigger(FakeRedis(state=dict(STATE)))
    return _entity(published), {a for _, a in published["deletes"]}, asked, published["event_stage"]


@pytest.mark.asyncio
async def test_neither_degree_days_nor_stage_are_published_and_the_old_ones_go(monkeypatch):
    entity, deleted, asked, event_stage = await _sensor_run(monkeypatch, StageTable(), {"gdd_total": 50.0, "daily": {}})
    assert not asked and event_stage is None
    assert entity["seasonStart"]["value"] == "2026-06-01"
    assert entity["soilWaterConfidence"]["value"] == "low"
    assert not set(pipeline._STAGE_ATTRS) & set(entity)
    assert set(pipeline._STAGE_ATTRS) <= deleted


@pytest.mark.asyncio
async def test_a_sourced_table_keeps_both(monkeypatch):
    table = StageTable(stages={"emergence": (0.0, 90.0), "vegetative": (90.0, 520.0)}, base_temp=4.0)
    entity, deleted, _, event_stage = await _sensor_run(monkeypatch, table, {"gdd_total": 50.0, "daily": {}})
    assert entity["gddAccumulated"]["value"] == 50.0 and entity["phenologyStage"]["value"] == "emergence"
    assert event_stage and not set(pipeline._STAGE_ATTRS) & deleted


@pytest.mark.asyncio
async def test_the_scheduled_run_neither_asks_nor_publishes_them_and_the_root_follows_the_date(monkeypatch):
    redis = ScheduledRedis()
    published, _ = _setup_scheduled(monkeypatch, redis)

    async def crop(parcel_id, tenant_id):
        return context_client.CurrentCrop(
            species="VICSA", variety=None, season_start=(YDAY - timedelta(days=49)).isoformat(), lifecycle="annual")

    async def stages(*a, **k):
        return StageTable()

    async def season(*a, **k):
        raise AssertionError("no degree days without a sourced base temperature")

    async def kc(*a, **k):
        return CropKc(lambda day: 0.4, full_day=100.0)  # a medium confidence curve

    monkeypatch.setattr(context_client, "read_current_crop", crop)
    monkeypatch.setattr(context_client, "get_phenology_stages", stages)
    monkeypatch.setattr(pipeline, "_fetch_gdd", season)
    monkeypatch.setattr(pipeline, "_resolve_crop_kc", kc)
    await pipeline.compute_assessment(URN, TENANT)
    assert not set(pipeline._STAGE_ATTRS) & set(_rollup_entity(published))
    assert _rollup_entity(published)["soilWaterConfidence"]["value"] == "low"
    assert redis.state["root_depth_mm"] == pytest.approx(150.0 + 650.0 / 2)


@pytest.mark.asyncio
async def test_the_weekly_report_gives_no_degree_days(monkeypatch):
    async def none(*a, **k):
        return None

    async def stages(*a, **k):
        return StageTable()

    monkeypatch.setattr(context_client, "get_crop_context", none)
    monkeypatch.setattr(context_client, "get_phenology_stages", stages)
    base, cutoff = await weekly_report._base_temp("t", "p1")
    week = date(2026, 12, 14)
    days = [{"date": (week - timedelta(days=i)).isoformat(), "kind": "closed", "precip_mm": 1.0, "et0_mm": 1.0,
             "tmin_c": 5.0, "tmax_c": 15.0} for i in range(1, 8)]
    keys = {m["key"] for m in weekly_report._figures_from_days(
        days, base_temp=base, upper_cutoff=cutoff, today=week, week_start=week)}
    assert keys == {"rain_mm", "et0_mm"}
    assert "gdd" in {m["key"] for m in weekly_report._figures_from_days(
        days, base_temp=4.0, upper_cutoff=26.0, today=week, week_start=week)}


def test_a_root_by_date_is_low_confidence():
    kc = CropKc(lambda d: 0.4, full_day=100.0)
    assert pipeline._low_without_degree_days(kc, None).low
    assert not pipeline._low_without_degree_days(kc, 0.0).low


@pytest.mark.asyncio
async def test_an_unreadable_table_keeps_what_the_day_had(monkeypatch):
    entity, deleted, asked, event_stage = await _sensor_run(
        monkeypatch, StageTable(unread=True), {"gdd_total": 50.0, "daily": {}})
    assert not asked and event_stage is None
    assert not set(pipeline._STAGE_ATTRS) & (set(entity) | deleted)
    assert "seasonStart" in entity


@pytest.mark.asyncio
@pytest.mark.parametrize("zone", [False, True])
@pytest.mark.parametrize("unread", [False, True])
async def test_only_a_read_table_clears_the_stage(monkeypatch, zone, unread):
    deleted = []

    class Orion:
        def __init__(self, *a, **k):
            pass

        async def delete_entity_attr(self, entity_id, attr):
            deleted.append(attr)

        async def close(self):
            pass

    monkeypatch.setattr("nkz_platform_sdk.orion.OrionClient", Orion)
    await pipeline._clear_stale_water_stress({"id": "x"}, "t", zone=zone, stage_table=StageTable(unread=unread))
    assert bool(set(pipeline._STAGE_ATTRS) & set(deleted)) is not unread
    assert set(pipeline._BALANCE_ATTRS) <= set(deleted)
