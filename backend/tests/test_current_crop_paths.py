"""The scheduled run and the sensor path assess the same crop: one read of the current cycle each."""
import pytest

from app.api import phenology, setup
from app.schemas import StageTable
from app.services import context_client, pipeline
from tests.test_pipeline_under_panel_stress import PARCEL, FakeRedis, _setup, _trigger, soil_reading
from tests.test_scheduled_daily_balance import URN, _setup_scheduled


def _current(monkeypatch, species="PIBSX", season_start=None):
    calls = []

    async def _read(parcel_id, tenant_id=""):
        calls.append((parcel_id, tenant_id))
        return context_client.CurrentCrop(species, "Astronaute", season_start, "annual")

    monkeypatch.setattr(context_client, "read_current_crop", _read)
    return calls


@pytest.mark.asyncio
async def test_sensor_path_assesses_the_current_cycle_not_the_crop_context(monkeypatch):
    published, _ = _setup(monkeypatch, eppo="TRZAX")  # bioorch's crop-context says wheat
    calls = _current(monkeypatch)
    await _trigger(FakeRedis(readings={"soilMoisture": [soil_reading(15.0)]}))
    a = published["assessments"][-1]
    assert (a.crop_species, a.crop_name, a.variety_name) == ("PIBSX", "PIBSX", "Astronaute")
    assert calls == [(PARCEL, "tenant-a")]


@pytest.mark.asyncio
async def test_scheduled_run_assesses_the_same_current_cycle(monkeypatch):
    _setup_scheduled(monkeypatch, FakeRedis())
    calls = _current(monkeypatch)
    out = await pipeline.compute_assessment(URN, "tenant-a")
    assert (out.crop_species, out.variety_name) == ("PIBSX", "Astronaute")
    assert calls == [(URN, "tenant-a")]


@pytest.mark.asyncio
async def test_scheduled_run_counts_why_parcels_are_not_assessed(monkeypatch):
    async def _parcels(tenant_id, cursor, batch_size):
        return ["urn:ngsi-ld:AgriParcel:a", "urn:ngsi-ld:AgriParcel:b", "urn:ngsi-ld:AgriParcel:c"], None

    async def _compute(parcel_id, tenant_id):
        raise context_client.CropNotAssessed("fallow" if parcel_id.endswith(("a", "b")) else "not_sown")

    monkeypatch.setattr(setup, "_list_active_crop_parcels", _parcels)
    monkeypatch.setattr(setup, "compute_assessment", _compute)
    monkeypatch.setattr(setup, "INTERNAL_SECRET", "s")

    class _Req:
        headers = {"X-Internal-Service-Secret": "s"}
        client = None

    out = await setup.run_scheduled_assessments(_Req(), setup.ScheduledRunRequest(tenant_id="tenant-a"))
    assert (out["written"], out["errors"]) == (0, [])
    assert out["not_assessed"] == {"fallow": 2, "not_sown": 1}


@pytest.mark.asyncio
async def test_phenology_sync_says_why_a_parcel_is_not_assessed(monkeypatch):
    async def _compute(parcel_id, tenant_id):
        raise context_client.CropNotAssessed("season_ended")

    monkeypatch.setattr(phenology, "compute_assessment", _compute)

    class _Req:
        class state:
            tenant_id = "tenant-a"

    out = await phenology.phenology_status_sync("p1", _Req())
    assert out == {"status": "no_crop", "reason": "season_ended", "parcelId": "p1"}


def _gdd_recorder(monkeypatch):
    seen = []

    async def _gdd(tenant_id, season_start, parcel_id, **kw):
        seen.append(season_start)
        return {"gdd_total": 120.0}

    monkeypatch.setattr(pipeline, "_fetch_gdd", _gdd)
    return seen


@pytest.mark.asyncio
async def test_both_paths_accumulate_gdd_from_the_cycle_start(monkeypatch):
    async def stages(*a, **k):
        return StageTable(stages={"emergence": (0.0, 90.0)})

    _setup_scheduled(monkeypatch, FakeRedis())
    monkeypatch.setattr(context_client, "get_phenology_stages", stages)
    _current(monkeypatch, season_start="2026-11-10")
    seen = _gdd_recorder(monkeypatch)
    await pipeline.compute_assessment(URN, "tenant-a")
    _setup(monkeypatch)
    monkeypatch.setattr(context_client, "get_phenology_stages", stages)
    _current(monkeypatch, season_start="2026-11-10")
    seen_sensor = _gdd_recorder(monkeypatch)
    await _trigger(FakeRedis(readings={"soilMoisture": [soil_reading(15.0)]}))
    assert seen == ["2026-11-10"] and seen_sensor == ["2026-11-10"]


def test_a_crop_context_about_another_crop_is_not_used():
    import types

    ctx = types.SimpleNamespace(crop=types.SimpleNamespace(eppo="TRZAX", name="wheat"))
    assert pipeline._crop_context_for(ctx, "PIBSX") is None
    assert pipeline._crop_context_for(ctx, "TRZAX") is ctx
    unknown = types.SimpleNamespace(crop=types.SimpleNamespace(eppo="unknown", name=None))
    assert pipeline._crop_context_for(unknown, "PIBSX") is unknown
    assert pipeline._crop_context_for(None, "PIBSX") is None


@pytest.mark.asyncio
async def test_sensor_readings_on_a_parcel_not_assessed_read_the_timeline_once(monkeypatch):
    published, _ = _setup(monkeypatch)
    calls = []

    async def _read(parcel_id, tenant_id=""):
        calls.append(parcel_id)
        raise context_client.CropNotAssessed("fallow")

    monkeypatch.setattr(context_client, "read_current_crop", _read)
    pipeline._sensor_crop_skip.clear()
    for _ in range(3):
        assert await _trigger(FakeRedis(readings={"soilMoisture": [soil_reading(15.0)]})) is None
    assert len(calls) == 1 and published["assessments"] == []
