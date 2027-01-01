"""A trunk-diameter run that states no MDS leaves none on the day's entity.

The daily assessment is upserted with merge, so an omitted attribute keeps its earlier value.
Without the delete, a day covered at 10:00 and gappy at 14:00 would show the 10:00 MDS beside
an overall severity that no longer counts it. The delete uses the pipeline's stale-attribute
mechanism (DELETE of the attribute, 404 = already absent) and only a trunk-diameter run asks
for it: no other metric computes MDS.
"""
import logging
import types
from datetime import datetime, timezone

import httpx
import pytest

from app.schemas import CropHealthAssessment, MDSResult, MetricType, PhenologyParams, Severity, SoilProperties
from app.services import pipeline
from app.services.zonation import Zone
from tests.test_post_maturity import _no_network, _offline_context  # noqa: F401 -- autouse here too
from tests.test_trigger_zonal import _Z0, _Z1, _patch_trigger, _Redis
from tests.test_window_gaps import _WindowRedis

pytestmark = pytest.mark.asyncio

MDS_ATTRS = ("mdsSeverity", "mdsValue", "mdsRatio")
GAPPY = dict(skip=lambda age: 4 * 3600 < age < 7 * 3600)  # the afternoon minimum is missing


class _Broker:
    """The day's entity as Orion keeps it: upsert merges, attribute DELETE removes or 404s."""

    def __init__(self):
        self.entity = {}
        self.fail_deletes = set()

    async def publish(self, assessment, tenant_id):
        self.entity.update(assessment.to_ngsi_ld())
        return True

    def client(self, *a, **k):
        broker = self

        class _Client:
            async def delete_entity_attr(self, entity_id, attr):
                request = httpx.Request("DELETE", f"http://orion/{entity_id}/attrs/{attr}")
                if attr in broker.fail_deletes:
                    raise httpx.HTTPStatusError("boom", request=request, response=httpx.Response(500, request=request))
                if attr not in broker.entity:
                    raise httpx.HTTPStatusError("absent", request=request, response=httpx.Response(404, request=request))
                del broker.entity[attr]

            async def close(self):
                pass

        return _Client()


@pytest.fixture
def broker(monkeypatch):
    import nkz_platform_sdk.orion as sdk_orion

    b = _Broker()
    monkeypatch.setattr(pipeline, "publish_assessment", b.publish)
    monkeypatch.setattr(sdk_orion, "OrionClient", b.client)

    async def _none(*a, **k):
        return None

    monkeypatch.setattr(pipeline, "_publish_redis_event", _none)
    return b


async def _run(redis, metric=MetricType.TRUNK_DIAMETER.value):
    a = CropHealthAssessment(parcel_id="p1", assessed_at=datetime.now(timezone.utc))
    await pipeline._run_engines(
        a, metric_type=metric, weather=None,
        phenology=PhenologyParams(stage="flowering", mds_ref=150.0),
        redis_state=redis, entity_id="urn:ngsi-ld:Device:acme:dendro-1", effective_parcel="p1",
        tenant_id="acme", species="generic", crop_context=None, variety_name=None, gdd=None,
        soil=SoilProperties(), root_depth_mm=600.0, now=datetime.now(timezone.utc), publish=True,
        parcel_stress=True,
    )
    return a


def _mds_on(entity):
    return {k: entity[k]["value"] for k in MDS_ATTRS if k in entity}


async def test_a_covered_day_then_a_gap_leaves_no_mds(broker):
    await _run(_WindowRedis())
    assert set(_mds_on(broker.entity)) == set(MDS_ATTRS)
    await _run(_WindowRedis(**GAPPY))
    assert _mds_on(broker.entity) == {}


async def test_a_gap_then_a_covered_day_states_it_again(broker):
    await _run(_WindowRedis(**GAPPY))  # first run of the day: nothing to delete, a 404 each
    assert _mds_on(broker.entity) == {}
    await _run(_WindowRedis())
    assert _mds_on(broker.entity)["mdsValue"] == 200.0


async def test_a_soil_run_leaves_the_days_mds_alone(broker):
    await _run(_WindowRedis())
    before = _mds_on(broker.entity)
    await _run(_WindowRedis(), metric=MetricType.SOIL_MOISTURE.value)
    assert _mds_on(broker.entity) == before


async def test_a_failed_delete_is_an_error_and_the_next_gappy_run_repairs_it(broker, caplog):
    await _run(_WindowRedis())
    broker.fail_deletes = {"mdsValue"}
    with caplog.at_level(logging.ERROR, logger=pipeline.logger.name):
        await _run(_WindowRedis(**GAPPY))
    assert "mdsValue" in broker.entity  # the upsert went in, the delete did not
    errors = [r for r in caplog.records if r.levelno == logging.ERROR and "mdsValue" in r.getMessage()]
    assert errors and "tenant=acme" in errors[0].getMessage()
    broker.fail_deletes = set()
    await _run(_WindowRedis(**GAPPY))
    assert _mds_on(broker.entity) == {}


# ── zonal: the rollup, judged by the zone whose engines read the device ──────


def _zonal(monkeypatch, *, sensor_mds, device_coords=(5, 5), sensor_worst=True, sensor_fails=False):
    calls, _ = _patch_trigger(
        monkeypatch, device_coords=device_coords,
        zones=[Zone("z0", _Z0, urn="urn:ngsi-ld:AgriManagementZone:t:p1:z0"),
               Zone("z1", _Z1, urn="urn:ngsi-ld:AgriManagementZone:t:p1:z1")])

    async def _run_engines(assessment, **kw):
        sensor = kw.get("redis_state") is not None
        if sensor and sensor_fails:
            raise ConnectionError("redis down")  # the window was never read
        worst = sensor if sensor_worst else not sensor
        assessment.overall_severity = Severity.HIGH if worst else Severity.LOW
        if sensor and sensor_mds:
            assessment.mds = MDSResult(mds_um=200.0, mds_ref=150.0, ratio=1.33, severity=Severity.MEDIUM, window_max=5100.0, window_min=4900.0)
        return assessment

    asked = []

    async def _clear(entity, tenant_id, *, zone=False, stage_table=None, mds_unstated=False):
        asked.append(mds_unstated)

    monkeypatch.setattr(pipeline, "_run_engines", _run_engines)
    monkeypatch.setattr(pipeline, "_clear_stale_water_stress", _clear)
    return asked


async def _zonal_trigger(metric):
    return await pipeline.trigger(entity_id="urn:ngsi-ld:DeviceMeasurement:d1", metric_type=metric,
                                  redis_state=_Redis(), parcel_id="p1", tenant_id="t")


async def test_zonal_trunk_run_without_mds_clears_the_rollups(monkeypatch):
    asked = _zonal(monkeypatch, sensor_mds=False)
    await _zonal_trigger(MetricType.TRUNK_DIAMETER.value)
    assert asked == [True]


async def test_zonal_trunk_run_with_mds_keeps_it(monkeypatch):
    asked = _zonal(monkeypatch, sensor_mds=True)
    await _zonal_trigger(MetricType.TRUNK_DIAMETER.value)
    assert asked == [False]


async def test_zonal_soil_run_keeps_the_days_mds(monkeypatch):
    asked = _zonal(monkeypatch, sensor_mds=False)
    await _zonal_trigger(MetricType.SOIL_MOISTURE.value)
    assert asked == [False]


async def test_zonal_run_with_the_device_in_no_zone_judges_nothing(monkeypatch):
    asked = _zonal(monkeypatch, sensor_mds=False, device_coords=None)
    await _zonal_trigger(MetricType.TRUNK_DIAMETER.value)
    assert asked == [False]


async def test_only_a_trunk_run_in_the_open_field_judges_mds():
    a = types.SimpleNamespace(mds=None)
    assert pipeline._mds_unstated(MetricType.TRUNK_DIAMETER.value, None, a)
    assert not pipeline._mds_unstated(MetricType.TRUNK_DIAMETER.value, pipeline.UNDER_PANEL, a)
    assert not pipeline._mds_unstated(MetricType.LEAF_TEMPERATURE.value, None, a)
    assert not pipeline._mds_unstated(MetricType.TRUNK_DIAMETER.value, None, types.SimpleNamespace(mds=object()))


async def test_zonal_sensor_zone_that_failed_judges_nothing(monkeypatch):
    asked = _zonal(monkeypatch, sensor_mds=False, sensor_fails=True)
    await _zonal_trigger(MetricType.TRUNK_DIAMETER.value)
    assert asked == [False]  # the other zone published; nobody read the window


async def test_zonal_sensor_zone_with_mds_but_not_the_worst_keeps_it(monkeypatch):
    # The rollup copies the worst zone, which carries no MDS; the sensor zone stated one.
    asked = _zonal(monkeypatch, sensor_mds=True, sensor_worst=False)
    await _zonal_trigger(MetricType.TRUNK_DIAMETER.value)
    assert asked == [False]


async def test_a_run_that_states_mds_lets_the_next_gap_warn_at_once(broker, caplog):
    pipeline._mds_fault_log.clear()
    with caplog.at_level(logging.WARNING, logger=pipeline.logger.name):
        await _run(_WindowRedis(**GAPPY))
        await _run(_WindowRedis())  # stated: the fault is over
        await _run(_WindowRedis(**GAPPY))
    assert len([r for r in caplog.records if "MDS not stated" in r.getMessage()]) == 2
    pipeline._mds_fault_log.clear()
