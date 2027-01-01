"""Task 6 — sensor webhook (`trigger`) does a deterministic full multi-zone
recompute that PRESERVES the device-window engines (CWSI/MDS) by attributing
them to the device's zone, while whole-parcel mode stays byte-identical to the
legacy behaviour. The engine core is mocked as a recorder so the test asserts
the WIRING (which zone gets redis_state + metric_type), not engine internals.
"""
import types

import pytest

from app.services import pipeline
from tests.crop_fakes import crop_unreadable, no_crop_to_assess, use_current_crop
from app.services.zonation import Zone
from app.schemas import Severity, MetricType


_Z0 = {"type": "Polygon", "coordinates": [[[0, 0], [0, 10], [10, 10], [10, 0], [0, 0]]]}
_Z1 = {"type": "Polygon", "coordinates": [[[10, 0], [10, 10], [20, 10], [20, 0], [10, 0]]]}


class _Redis:
    async def get_legacy_balance_state(self, *a, **k):
        return None

    async def get_balance_state(self, *a, **k):
        return None


def _patch_trigger(monkeypatch, *, zones, device_coords):
    async def _none(*a, **k):
        return None

    async def _stages(species):
        from app.schemas import StageTable
        return StageTable(stages={"vegetative": (90.0, 520.0)})

    async def _gdd(*a, **k):
        return {"gdd_total": 300.0}

    async def _params(*a, **k):
        return types.SimpleNamespace(stage="vegetative", kc=1.0, mds_ref=100.0, ky=0.45)

    async def _coords(*a, **k):
        return (43.0, -2.0)

    async def _wm_meteo(*a, **k):
        return {"air_temp_c": 21.0, "et0_mm": 4.0}

    async def _regional_meteo(*a, **k):
        return {"rh_pct": 55.0}

    async def _soil(*a, **k):
        from app.schemas import SoilProperties

        return SoilProperties()

    async def _geom(*a, **k):
        return _Z0

    async def _zones(*a, **k):
        return zones

    async def _devcoords(*a, **k):
        return device_coords

    monkeypatch.setattr(pipeline.context_client, "get_crop_context", _none, raising=False)
    monkeypatch.setattr(pipeline.context_client, "get_phenology_stages", _stages)
    use_current_crop(monkeypatch)
    monkeypatch.setattr(pipeline.context_client, "_resolve_parcel_coords", _coords, raising=False)
    monkeypatch.setattr(pipeline.context_client, "get_soil_properties", _soil, raising=False)
    monkeypatch.setattr(pipeline.context_client, "_resolve_parcel_geometry", _geom, raising=False)
    monkeypatch.setattr(pipeline, "_fetch_gdd", _gdd, raising=False)
    monkeypatch.setattr(pipeline, "get_phenology_params", _params, raising=False)
    monkeypatch.setattr(pipeline, "_weather_map_meteo", _wm_meteo)
    monkeypatch.setattr(pipeline, "_regional_meteo", _regional_meteo)
    monkeypatch.setattr(pipeline, "resolve_zones", _zones, raising=False)
    monkeypatch.setattr(pipeline, "_resolve_device_coords", _devcoords, raising=False)

    calls = []

    async def _fake_run(assessment, **kw):
        sensor = kw.get("redis_state") is not None
        calls.append({
            "zone_id": assessment.zone_id,
            "metric_type": kw.get("metric_type"),
            "sensor": sensor,
            "publish": kw.get("publish"),
            "weather": kw.get("weather"),
        })
        assessment.overall_severity = Severity.HIGH if sensor else Severity.LOW
        return assessment

    published = []

    async def _pub(entity, tid):
        published.append(entity)
        return True

    monkeypatch.setattr(pipeline, "_run_engines", _fake_run, raising=False)
    monkeypatch.setattr(pipeline, "_publish_assessment", _pub, raising=False)
    monkeypatch.setattr(pipeline, "_emit_assessment_side_effects", _none, raising=False)
    return calls, published


@pytest.mark.asyncio
async def test_whole_parcel_unchanged_keeps_sensor_path(monkeypatch):
    calls, published = _patch_trigger(monkeypatch, zones=[Zone("parcel", _Z0)], device_coords=(5, 5))
    out = await pipeline.trigger(
        entity_id="urn:ngsi-ld:DeviceMeasurement:d1",
        metric_type=MetricType.LEAF_TEMPERATURE.value,
        redis_state=_Redis(),
        parcel_id="p1",
        tenant_id="t",
    )
    assert out is not None
    # exactly one engine run, with the sensor path, published via _run_engines (publish=True)
    assert len(calls) == 1
    assert calls[0]["sensor"] is True
    assert calls[0]["metric_type"] == MetricType.LEAF_TEMPERATURE.value
    assert calls[0]["publish"] is True


@pytest.mark.asyncio
async def test_zonal_attributes_sensor_to_device_zone(monkeypatch):
    zones = [Zone("z0", _Z0, urn="urn:ngsi-ld:AgriManagementZone:t:p1:z0"),
             Zone("z1", _Z1, urn="urn:ngsi-ld:AgriManagementZone:t:p1:z1")]
    # device sits in z0 (5,5)
    calls, published = _patch_trigger(monkeypatch, zones=zones, device_coords=(5, 5))
    out = await pipeline.trigger(
        entity_id="urn:ngsi-ld:DeviceMeasurement:d1",
        metric_type=MetricType.LEAF_TEMPERATURE.value,
        redis_state=_Redis(),
        parcel_id="p1",
        tenant_id="t",
    )
    by_zone = {c["zone_id"]: c for c in calls}
    assert by_zone["z0"]["sensor"] is True
    assert by_zone["z0"]["metric_type"] == MetricType.LEAF_TEMPERATURE.value
    assert by_zone["z1"]["sensor"] is False
    assert by_zone["z1"]["metric_type"] == ""
    types_pub = [e["type"] for e in published]
    assert types_pub.count("CropHealthZoneAssessment") == 2
    assert types_pub.count("CropHealthAssessment") == 1
    # rollup = worst zone (z0 sensor → HIGH)
    assert out.overall_severity == Severity.HIGH
    assert out.zone_id is None


@pytest.mark.asyncio
async def test_weather_comes_from_the_parcel_meteo_context(monkeypatch):
    """Air temperature and humidity for the CWSI: weather-map, then the parcel's
    latest observation (the platform's meteo precedence), as in the scheduled path."""
    calls, _ = _patch_trigger(monkeypatch, zones=[Zone("parcel", _Z0)], device_coords=(5, 5))
    await pipeline.trigger(
        entity_id="urn:ngsi-ld:DeviceMeasurement:d1",
        metric_type=MetricType.LEAF_TEMPERATURE.value,
        redis_state=_Redis(),
        parcel_id="p1",
        tenant_id="t",
    )
    weather = calls[0]["weather"]
    assert weather is not None
    assert weather.temp_air == 21.0
    assert weather.humidity_pct == 55.0
    assert weather.eto_mm == 4.0


@pytest.mark.asyncio
async def test_zonal_trigger_labels_inherited_values_and_writes_rank_with_id(monkeypatch):
    """The upsert merges: the webhook run must not leave the daily run's zone_specific labels."""
    zones = [Zone("z0", _Z0, urn="urn:ngsi-ld:AgriManagementZone:t:p1:z0", zone_version="v1", zone_rank=1),
             Zone("z1", _Z1, urn="urn:ngsi-ld:AgriManagementZone:t:p1:z1", zone_version="v7", zone_rank=2)]
    _calls, published = _patch_trigger(monkeypatch, zones=zones, device_coords=(5, 5))

    async def _air(*a, **k):
        return {"air_temp_c": 24.0}

    monkeypatch.setattr(pipeline, "_sensor_air_ctx", _air)
    await pipeline.trigger(
        entity_id="urn:ngsi-ld:DeviceMeasurement:d1",
        metric_type=MetricType.LEAF_TEMPERATURE.value,
        redis_state=_Redis(), parcel_id="p1", tenant_id="t",
    )
    zone_entities = {e["hasAgriManagementZone"]["object"].rsplit(":", 1)[-1]: e
                     for e in published if e["type"] == "CropHealthZoneAssessment"}
    for zid, rank, version in (("z0", 1, "v1"), ("z1", 2, "v7")):
        e = zone_entities[zid]
        fid = e["nkz:inputFidelity"]["value"]
        assert "zone_specific" not in fid.values()
        assert e["nkz:zoneRank"]["value"] == rank and e["nkz:zoneVersion"]["value"] == version
    # The sensor sits in z0 and supplied air temperature; z1 has none.
    assert zone_entities["z0"]["nkz:inputFidelity"]["value"]["meteo"] == "iot_sensor"
    assert zone_entities["z1"]["nkz:inputFidelity"]["value"]["meteo"] == "parcel_inherited"
    assert zone_entities["z0"]["nkz:inputFidelity"]["value"]["balance"] == "unavailable"
    rollup = next(e for e in published if e["type"] == "CropHealthAssessment")
    assert rollup["nkz:worstZoneId"]["value"] == "z0"
    assert rollup["nkz:worstZoneRank"]["value"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("zones", [
    [Zone("parcel", _Z0)],
    [Zone("z0", _Z0, urn="urn:ngsi-ld:AgriManagementZone:t:p1:z0"),
     Zone("z1", _Z1, urn="urn:ngsi-ld:AgriManagementZone:t:p1:z1")],
])
async def test_every_assessment_of_a_rainfed_parcel_carries_the_regime(monkeypatch, zones):
    """The regime is on the assessment when the engines run, so severity never sees it missing."""
    from app.services import parcel_site

    calls, published = _patch_trigger(monkeypatch, zones=zones, device_coords=(5, 5))
    seen = []
    faked = pipeline._run_engines

    async def _run(assessment, **kw):
        seen.append(assessment.irrigation_regime)
        return await faked(assessment, **kw)

    async def _site(parcel_id, tenant_id):
        return parcel_site.ParcelSite(43.0, -2.0, "rainfed")

    monkeypatch.setattr(pipeline, "_run_engines", _run, raising=False)
    monkeypatch.setattr(parcel_site, "resolve_parcel_site", _site)
    out = await pipeline.trigger(
        entity_id="urn:ngsi-ld:DeviceMeasurement:d1",
        metric_type=MetricType.LEAF_TEMPERATURE.value,
        redis_state=_Redis(),
        parcel_id="p1",
        tenant_id="t",
    )
    assert seen and set(seen) == {"rainfed"}
    assert out.irrigation_regime == "rainfed"
    assert all(e["irrigationRegime"]["value"] == "rainfed" for e in published)


async def _trigger():
    return await pipeline.trigger(
        entity_id="urn:ngsi-ld:DeviceMeasurement:d1",
        metric_type=MetricType.LEAF_TEMPERATURE.value,
        redis_state=_Redis(),
        parcel_id="p1",
        tenant_id="t",
    )


@pytest.mark.asyncio
async def test_a_parcel_without_crop_is_not_assessed_by_its_sensors(monkeypatch):
    calls, published = _patch_trigger(monkeypatch, zones=[Zone("parcel", _Z0)], device_coords=(5, 5))

    no_crop_to_assess(monkeypatch, "fallow")

    assert await _trigger() is None
    assert (calls, published) == ([], [])


@pytest.mark.asyncio
async def test_a_parcel_whose_crop_cannot_be_read_is_not_assessed_by_its_sensors(monkeypatch):
    calls, published = _patch_trigger(monkeypatch, zones=[Zone("parcel", _Z0)], device_coords=(5, 5))

    crop_unreadable(monkeypatch)

    assert await _trigger() is None
    assert (calls, published) == ([], [])


@pytest.mark.asyncio
async def test_zonal_publish_says_the_stage_table_was_not_read(monkeypatch):
    from app.schemas import StageTable

    _patch_trigger(monkeypatch, zones=[Zone("z0", _Z0, urn="urn:ngsi-ld:AgriManagementZone:t:p1:z0"),
                Zone("z1", _Z1, urn="urn:ngsi-ld:AgriManagementZone:t:p1:z1")], device_coords=(5, 5))
    cleared = []

    async def unread(*a, **k):
        return StageTable(unread=True)

    async def clear(entity, tenant_id, *, zone=False, stage_table=None, mds_unstated=False):
        cleared.append(stage_table.unread)

    monkeypatch.setattr(pipeline.context_client, "get_phenology_stages", unread)
    monkeypatch.setattr(pipeline, "_clear_stale_water_stress", clear)
    await pipeline.trigger(
        entity_id="urn:ngsi-ld:DeviceMeasurement:d1", metric_type=MetricType.LEAF_TEMPERATURE.value,
        redis_state=_Redis(), parcel_id="p1", tenant_id="t")
    assert cleared == [True]
