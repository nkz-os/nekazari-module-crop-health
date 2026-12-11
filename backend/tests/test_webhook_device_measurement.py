"""The webhook must read the canonical `DeviceMeasurement` shape.

`DeviceMeasurement` inverts the shape the handler used to expect: the measured
property's name is the VALUE of `controlledProperty` (not an attribute key), the
reading lives in `numValue`/`textValue`, the device is `refDevice` (not the last
segment of the entity id — that segment is the property name), and the instant is
`dateObserved`. Reading it the old way means the pipeline never fires at all.
"""

import os

import pytest

os.environ.setdefault("POSTGRES_URL", "postgresql://test:test@localhost:5432/test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("INTERNAL_SERVICE_SECRET", "test-secret")
os.environ.setdefault("API_PREFIX", "/api/crop-health")
os.environ.setdefault("KEYCLOAK_URL", "http://keycloak:8080/auth")

DEVICE_URN = "urn:ngsi-ld:Device:acme:probe-01"

@pytest.fixture(autouse=True)
def medium_gate_open(monkeypatch):
    """These tests are about delivery, not media: every device passes the medium gate."""
    from app.api import webhooks

    async def _allows(tenant_id, device_id, attribute):
        return True

    monkeypatch.setattr(webhooks._medium_gate, "allows", _allows)



class _FakeRedis:
    def __init__(self):
        self.readings = []

    async def store_reading(self, device_id, metric, timestamp, value):
        self.readings.append((device_id, metric, timestamp, value))


@pytest.fixture
def fake_redis(monkeypatch):
    redis = _FakeRedis()
    import app.main as _main

    monkeypatch.setattr(_main, "get_redis_state", lambda: redis, raising=False)
    return redis


order: list[str] = []


@pytest.fixture(autouse=True)
def records(monkeypatch):
    """Parcel readings are recorded for every tracked metric, before the trigger."""
    from app.api import webhooks

    calls = []
    order.clear()

    async def _record(**kwargs):
        calls.append(kwargs)
        order.append("record")

    monkeypatch.setattr(webhooks.pipeline, "record_parcel_reading", _record, raising=False)
    return calls


@pytest.fixture
def triggers(monkeypatch):
    calls = []

    async def _trigger(entity_id, metric_type, redis_state, parcel_id, tenant_id):
        order.append("trigger")
        calls.append(
            {
                "entity_id": entity_id,
                "metric_type": metric_type,
                "parcel_id": parcel_id,
                "tenant_id": tenant_id,
            }
        )
        return None

    from app.api import webhooks

    monkeypatch.setattr(webhooks.pipeline, "trigger", _trigger, raising=False)
    return calls


def _post(payload):
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app).post(
        "/api/crop-health/webhooks/fiware-sensors",
        json=payload,
        headers={"Fiware-Service": "acme"},
    )


def _measurement(**overrides):
    entity = {
        "id": "urn:ngsi-ld:DeviceMeasurement:acme:probe-01:leafTemperature",
        "type": "DeviceMeasurement",
        "refDevice": {"type": "Relationship", "object": DEVICE_URN},
        "controlledProperty": {"type": "Property", "value": "leafTemperature"},
        "numValue": {"type": "Property", "value": 28.5, "unitCode": "CEL"},
        "dateObserved": {"type": "Property", "value": "2026-08-29T09:00:00Z"},
    }
    entity.update(overrides)
    return entity


def test_reads_property_name_value_and_device(fake_redis, triggers):
    """The metric comes from controlledProperty, the value from numValue, the
    device from refDevice — never from the measurement entity's own id."""
    resp = _post({"data": [_measurement()]})
    assert resp.status_code == 204

    assert len(triggers) == 1, "the pipeline must fire for a tracked property"
    assert triggers[0]["entity_id"] == DEVICE_URN
    assert triggers[0]["metric_type"] == "leafTemperature"
    assert triggers[0]["tenant_id"] == "acme"

    assert fake_redis.readings == [(DEVICE_URN, "leafTemperature", pytest.approx(1787994000.0), 28.5)]


def test_uses_date_observed_not_arrival_time(fake_redis, triggers):
    """The reading's instant is dateObserved, not when the notification landed."""
    _post({"data": [_measurement(dateObserved={"type": "Property", "value": "2026-08-29T10:30:00Z"})]})
    assert fake_redis.readings[0][2] == pytest.approx(1787999400.0)


def test_untracked_property_is_ignored(fake_redis, triggers):
    """A property we do not model must not reach Redis or the pipeline."""
    _post({"data": [_measurement(controlledProperty={"type": "Property", "value": "batteryLevel"})]})
    assert triggers == []
    assert fake_redis.readings == []


@pytest.mark.parametrize(
    "broken",
    [
        {"refDevice": None},
        {"refDevice": {"type": "Relationship", "object": ""}},
        {"numValue": None},
        {"controlledProperty": None},
    ],
    ids=["no-refDevice", "empty-refDevice", "no-value", "no-property-name"],
)
def test_incomplete_measurement_persists_nothing(fake_redis, triggers, broken):
    """Missing device or reading means nothing safe to persist — never a guessed id."""
    entity = _measurement()
    for key, value in broken.items():
        if value is None:
            entity.pop(key, None)
        else:
            entity[key] = value

    resp = _post({"data": [entity]})
    assert resp.status_code == 204
    assert triggers == []
    assert fake_redis.readings == []


def test_flag_gated_secret_check(monkeypatch):
    """NOTIFY_REQUIRE_INTERNAL_SECRET=off accepts no secret; on requires X-Internal-Service-Secret."""
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    url = "/api/crop-health/webhooks/fiware-sensors"
    empty = {"data": []}

    monkeypatch.delenv("NOTIFY_REQUIRE_INTERNAL_SECRET", raising=False)
    assert client.post(url, json=empty, headers={"Fiware-Service": "acme"}).status_code == 204

    monkeypatch.setenv("NOTIFY_REQUIRE_INTERNAL_SECRET", "true")
    assert client.post(url, json=empty, headers={"Fiware-Service": "acme"}).status_code == 401
    assert client.post(
        url, json=empty,
        headers={"Fiware-Service": "acme", "X-Internal-Service-Secret": "wrong"},
    ).status_code == 401
    assert client.post(
        url, json=empty,
        headers={"Fiware-Service": "acme", "X-Internal-Service-Secret": "test-secret"},
    ).status_code == 204


def test_derived_token_is_accepted_once_master_is_refused(monkeypatch):
    """The token bound to this tenant and host passes after the master is contracted;
    the master and a token of another tenant do not."""
    from fastapi.testclient import TestClient
    from nkz_platform_sdk.notify_auth import TOKEN_HEADER, notification_token

    from app.main import app

    client = TestClient(app)
    url = "/api/crop-health/webhooks/fiware-sensors"
    empty = {"data": []}
    monkeypatch.setenv("NOTIFY_REQUIRE_INTERNAL_SECRET", "true")
    monkeypatch.setenv("NKZ_NOTIFY_ACCEPT_MASTER", "false")
    # Starlette's TestClient sends Host: testserver; the token binds to that host.
    token = notification_token("test-secret", "acme", "testserver")

    assert client.post(url, json=empty, headers={"Fiware-Service": "acme", TOKEN_HEADER: token}).status_code == 204
    assert client.post(url, json=empty, headers={"Fiware-Service": "other", TOKEN_HEADER: token}).status_code == 401
    assert client.post(
        url, json=empty,
        headers={"Fiware-Service": "acme", "X-Internal-Service-Secret": "test-secret"},
    ).status_code == 401


def _dm(prop, value, unit="CEL"):
    num = {"type": "Property", "value": value}
    if unit is not None:
        num["unitCode"] = unit
    return _measurement(
        controlledProperty={"type": "Property", "value": prop}, numValue=num
    )


def test_stem_diameter_feeds_trunk_window(fake_redis, triggers):
    """The platform dendrometer name lands in the legacy trunkDiameter window."""
    resp = _post({"data": [_dm("stemDiameter", 1234.0, unit="4H")]})
    assert resp.status_code == 204
    assert [r[1] for r in fake_redis.readings] == ["trunkDiameter"]
    assert fake_redis.readings[0][3] == 1234.0
    assert [t["metric_type"] for t in triggers] == ["trunkDiameter"]


@pytest.mark.parametrize("value,unit,micrometres", [(15.5, "MMT", 15500.0), (15500.0, "4H", 15500.0)])
def test_stem_diameter_reaches_the_engine_in_micrometres(fake_redis, triggers, records, value, unit, micrometres):
    """The shrinkage engine works in micrometres whatever unit the sensor publishes."""
    _post({"data": [_dm("stemDiameter", value, unit=unit)]})
    assert fake_redis.readings[0][3] == pytest.approx(micrometres)
    assert records[0]["value"] == pytest.approx(micrometres)
    assert records[0]["unit_code"] == "4H"


@pytest.mark.parametrize("unit", [None, "C62", "MTR"])
def test_stem_diameter_without_a_known_unit_is_dropped_and_logged(
    fake_redis, triggers, records, caplog, unit
):
    with caplog.at_level("WARNING", logger="app.api.webhooks"):
        assert _post({"data": [_dm("stemDiameter", 15.5, unit=unit)]}).status_code == 204
    assert fake_redis.readings == []
    assert triggers == []
    assert records == []
    assert [r for r in caplog.records if DEVICE_URN in r.getMessage() and str(unit) in r.getMessage()]


def test_one_unusable_stem_diameter_does_not_stop_the_others(fake_redis, triggers):
    _post({"data": [_dm("stemDiameter", 15.5, unit=None), _dm("leafTemperature", 28.0)]})
    assert [r[1] for r in fake_redis.readings] == ["leafTemperature"]


@pytest.mark.parametrize("unit", [None, "4H", "MMT"])
def test_trunk_diameter_is_stored_as_published(fake_redis, triggers, unit):
    _post({"data": [_dm("trunkDiameter", 1234.0, unit=unit)]})
    assert fake_redis.readings[0][3] == 1234.0


def test_official_par_name_lands_in_the_same_window(fake_redis, triggers, records):
    _post({"data": [_dm("photosyntheticallyActiveRadiation", 640.0, unit=None)]})
    assert [r[1] for r in fake_redis.readings] == ["photosyntheticPhotonFluxDensity"]
    assert [r["metric"] for r in records] == ["photosyntheticPhotonFluxDensity"]
    assert triggers == []


def test_read_measurement_returns_unit_code():
    from app.api.webhooks import _read_measurement

    assert _read_measurement(_dm("soilMoisture", 23.5, unit="P1"))[4] == "P1"
    assert _read_measurement(_dm("soilMoisture", 23.5, unit=None))[4] is None


def test_par_air_temperature_humidity_are_tracked():
    from app.api import webhooks

    for prop in ("photosyntheticPhotonFluxDensity", "airTemperature", "relativeHumidity"):
        assert prop in webhooks._TRACKED_ATTRIBUTES
    assert webhooks._TRACKED_ATTRIBUTES["stemDiameter"] == webhooks._TRACKED_ATTRIBUTES["trunkDiameter"]


def test_every_tracked_metric_is_recorded_but_only_engine_metrics_trigger(fake_redis, triggers, records):
    par = _measurement(
        controlledProperty={"type": "Property", "value": "photosyntheticPhotonFluxDensity"},
        numValue={"type": "Property", "value": 640.0, "unitCode": "E32"},
    )
    _post({"data": [par]})
    assert triggers == []
    assert len(records) == 1
    assert records[0]["metric"] == "photosyntheticPhotonFluxDensity"
    assert records[0]["device_id"] == DEVICE_URN
    assert records[0]["unit_code"] == "E32"
    assert records[0]["tenant_id"] == "acme"


def test_record_runs_before_trigger_for_engine_metric(fake_redis, triggers, records):
    soil = _measurement(
        controlledProperty={"type": "Property", "value": "soilMoisture"},
        numValue={"type": "Property", "value": 35.0, "unitCode": "P1"},
    )
    _post({"data": [soil]})
    assert order == ["record", "trigger"]
    assert records[0]["unit_code"] == "P1"


# ---- medium gate (the autouse fixture above opens it; these close it again) ----

def _real_gate(monkeypatch, device, fetched=None):
    from app.api import webhooks
    from app.services.observation_medium import DeviceMediumGate

    async def _fetch(tenant_id, device_id):
        if fetched is not None:
            fetched.append((tenant_id, device_id))
        if isinstance(device, Exception):
            raise device
        return device

    monkeypatch.setattr(webhooks, "_medium_gate", DeviceMediumGate(_fetch, clock=lambda: 0.0))


def test_reading_of_other_medium_is_dropped_but_acked(fake_redis, triggers, records, monkeypatch):
    _real_gate(monkeypatch, {"id": DEVICE_URN, "observationContext": {"medium": "soil"}})
    resp = _post({"data": [_measurement()]})  # leafTemperature needs a plant sensor
    assert resp.status_code == 204
    assert fake_redis.readings == [] and triggers == [] and records == []


def test_reading_of_required_medium_is_used_and_device_fetched_with_tenant(
    fake_redis, triggers, records, monkeypatch
):
    fetched = []
    _real_gate(monkeypatch, {"id": DEVICE_URN, "observationContext": {"medium": "plant"}}, fetched)
    assert _post({"data": [_measurement()]}).status_code == 204
    assert fetched == [("acme", DEVICE_URN)]
    assert len(fake_redis.readings) == 1 and len(triggers) == 1 and len(records) == 1


def test_device_without_medium_is_dropped(fake_redis, triggers, records, monkeypatch):
    _real_gate(monkeypatch, {"id": DEVICE_URN})
    assert _post({"data": [_measurement()]}).status_code == 204
    assert fake_redis.readings == [] and triggers == []


def test_broker_failure_drops_reading_and_still_acks(fake_redis, triggers, records, monkeypatch):
    _real_gate(monkeypatch, RuntimeError("broker down"))
    assert _post({"data": [_measurement()]}).status_code == 204
    assert fake_redis.readings == [] and triggers == [] and records == []


# --- Smart Data Models shape (platform flag DEVICE_MEASUREMENT_SDM_SHAPE_ENABLED on) ---
# `controlledProperty` becomes the catalogue property and `name` the channel. The metric is
# the channel in both shapes (nkz_platform_sdk.read_device_measurement).


def _sdm(channel, prop, statistic="instant", value=21.0):
    return _measurement(
        id=f"urn:ngsi-ld:DeviceMeasurement:acme:probe-01:{channel}",
        controlledProperty={"type": "Property", "value": prop},
        name={"type": "Property", "value": channel},
        measurementType={"type": "Property", "value": statistic},
        numValue={"type": "Property", "value": value, "unitCode": "CEL"},
    )


def test_sdm_shape_metric_is_the_channel(fake_redis, triggers):
    resp = _post({"data": [_sdm("leafTemperature", "leafTemperature")]})
    assert resp.status_code == 204
    assert [t["metric_type"] for t in triggers] == ["leafTemperature"]
    assert fake_redis.readings[0][1] == "leafTemperature"


def test_sdm_shape_min_channel_is_not_merged_into_its_property(fake_redis, triggers, records):
    """airTemperatureMin carries controlledProperty=airTemperature in the SDM shape: keying by
    controlledProperty would record the window minimum as the air temperature."""
    _post({"data": [_sdm("airTemperatureMin", "airTemperature", statistic="min", value=3.0)]})
    assert triggers == []
    assert fake_redis.readings == []
    assert records == []


def test_sdm_shape_channel_differs_from_catalogue_name(fake_redis, triggers, records):
    """PAR channel photosyntheticPhotonFluxDensity has catalogue name
    photosyntheticallyActiveRadiation: the tracked name is the channel."""
    _post({"data": [_sdm("photosyntheticPhotonFluxDensity", "photosyntheticallyActiveRadiation",
                         value=850.0)]})
    assert [r[1] for r in fake_redis.readings] == ["photosyntheticPhotonFluxDensity"]


def test_read_measurement_same_result_in_both_shapes():
    from app.api.webhooks import _read_measurement

    legacy = _dm("soilMoisture", 23.5, unit="P1")
    sdm = _sdm("soilMoisture", "soilMoisture", value=23.5)
    sdm["numValue"]["unitCode"] = "P1"
    assert _read_measurement(legacy) == _read_measurement(sdm)
