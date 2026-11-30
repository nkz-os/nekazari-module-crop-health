"""Frost verdict of the nightly assessment: yesterday's minimum against a sourced stage limit."""
from datetime import date, datetime, timezone

import httpx
import pytest
from app.config import get_settings
from app.engines.thermal_stress import frost_verdict
from app.schemas import CropHealthAssessment, Severity, ThermalStressResult
from app.services import pipeline
from tests.test_gdd_integration import SECRET, _client, _Resp

WHEAT = [
    {"stage": "flowering", "threshold_c": -1.0, "exposure_h": 2.0, "source": "kstate_c646"},
    {"stage": "grain_filling", "threshold_c": -2.0, "exposure_h": 2.0, "source": "kstate_c646"},
]


def _cs(result):
    return None if result is None else (result.condition, result.severity)


# ── frost_verdict (pure) ────────────────────────────────────────────────────


def test_no_minimum_is_no_verdict():
    assert frost_verdict(None, "flowering", WHEAT) is None


def test_minimum_above_zero_is_no_stress():
    assert _cs(frost_verdict(0.1, "flowering", WHEAT)) == ("no_stress", "LOW")


def test_frost_above_the_stage_limit_is_a_warning():
    assert _cs(frost_verdict(-0.5, "flowering", WHEAT)) == ("frost_warning", "MEDIUM")


def test_zero_is_frost():
    assert _cs(frost_verdict(0.0, "flowering", WHEAT)) == ("frost_warning", "MEDIUM")


def test_minimum_equal_to_the_limit_is_damage():
    assert _cs(frost_verdict(-1.0, "flowering", WHEAT)) == ("frost_damage", "HIGH")


def test_two_degrees_under_the_limit_is_critical():
    assert _cs(frost_verdict(-3.0, "flowering", WHEAT)) == ("frost_damage", "CRITICAL")
    assert _cs(frost_verdict(-2.9, "flowering", WHEAT)) == ("frost_damage", "HIGH")


def test_each_stage_uses_its_own_limit():
    assert _cs(frost_verdict(-1.5, "grain_filling", WHEAT)) == ("frost_warning", "MEDIUM")


def test_frost_in_a_stage_without_a_limit_is_no_verdict():
    # Tillering wheat at -8 C: there is no sourced limit for that stage.
    assert frost_verdict(-8.0, "vegetative", WHEAT) is None


def test_frost_without_any_limit_or_stage_is_no_verdict():
    assert frost_verdict(-3.0, "flowering", []) is None
    assert frost_verdict(-3.0, None, WHEAT) is None


def test_malformed_limit_rows_are_ignored():
    rows = [{"stage": "flowering", "threshold_c": None}, "x", {"threshold_c": -1.0}]
    assert frost_verdict(-3.0, "flowering", rows) is None


def test_fidelity_is_kept():
    assert frost_verdict(-1.0, "flowering", WHEAT, fidelity="parcel_weather").data_fidelity == "parcel_weather"


# ── overall severity ────────────────────────────────────────────────────────


def _assessment(condition, severity):
    a = CropHealthAssessment(parcel_id="p-1", assessed_at=datetime(2026, 12, 1, 3, tzinfo=timezone.utc))
    a.thermal = ThermalStressResult(condition=condition, severity=severity)
    return a


def test_frost_damage_raises_the_overall_severity():
    assert pipeline._determine_overall_severity(_assessment("frost_damage", "HIGH")) == Severity.HIGH
    assert pipeline._determine_overall_severity(_assessment("frost_damage", "CRITICAL")) == Severity.CRITICAL


def test_frost_warning_does_not_raise_the_overall_severity():
    assert pipeline._determine_overall_severity(_assessment("frost_warning", "MEDIUM")) == Severity.LOW


# ── yesterday's minimum from weather-api ────────────────────────────────────

DAY = date(2026, 11, 30)


@pytest.fixture
def env(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "weather_daily_url", "http://wx:8000")
    monkeypatch.setattr(pipeline, "_hmac_secret", lambda: SECRET)
    return settings


@pytest.mark.asyncio
async def test_last_day_tmin_of_a_closed_day(env, monkeypatch):
    captured = {}
    payload = {"days": [{"date": "2026-11-30", "tmin_c": -1.4, "source": "parcel_weather"}]}
    monkeypatch.setattr(httpx, "AsyncClient", _client(captured, _Resp(200, payload)))

    got = await pipeline._fetch_last_day_tmin("tenant-a", "urn:ngsi-ld:AgriParcel:p-1", DAY)

    assert got == (-1.4, "parcel_weather")
    assert captured["url"].endswith("/api/weather/parcel/p-1/daily")
    assert captured["params"] == {"start": "2026-11-30", "end": "2026-11-30", "fill": "open_meteo"}
    assert captured["headers"]["X-Tenant-ID"] == "tenant-a"
    assert captured["headers"]["X-Auth-Signature"]


@pytest.mark.asyncio
async def test_last_day_tmin_names_a_filled_or_sensor_origin(env, monkeypatch):
    payload = {"days": [{"date": "2026-11-30", "tmin_c": -0.2, "source": "model_analysis"}]}
    monkeypatch.setattr(httpx, "AsyncClient", _client({}, _Resp(200, payload)))
    assert await pipeline._fetch_last_day_tmin("tenant-a", "p-1", DAY) == (-0.2, "model_analysis")

    payload = {"days": [{"date": "2026-11-30", "tmin_c": -2.0, "source": "parcel_weather",
                         "sources": {"tmin_c": "iot_sensor"}}]}
    monkeypatch.setattr(httpx, "AsyncClient", _client({}, _Resp(200, payload)))
    assert await pipeline._fetch_last_day_tmin("tenant-a", "p-1", DAY) == (-2.0, "iot_sensor")


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"days": []},
    {"days": [{"date": "2026-11-30", "tmin_c": None, "source": None}]},
    {"days": [{"date": "2026-11-29", "tmin_c": -3.0, "source": "parcel_weather"}]},
    {},
])
async def test_last_day_tmin_missing_is_none(env, monkeypatch, payload):
    monkeypatch.setattr(httpx, "AsyncClient", _client({}, _Resp(200, payload)))
    assert await pipeline._fetch_last_day_tmin("tenant-a", "p-1", DAY) is None


@pytest.mark.asyncio
async def test_last_day_tmin_failure_is_none(env, monkeypatch):
    monkeypatch.setattr(httpx, "AsyncClient", _client({}, _Resp(503)))
    assert await pipeline._fetch_last_day_tmin("tenant-a", "p-1", DAY) is None
    monkeypatch.setattr(httpx, "AsyncClient", _client({}, exc=httpx.ConnectError("down")))
    assert await pipeline._fetch_last_day_tmin("tenant-a", "p-1", DAY) is None



# ── crop-context carries the limits through ────────────────────────────────


def test_crop_context_body_limits_reach_the_verdict():
    from app.schemas import CropContext

    ctx = CropContext(parcel_id="urn:ngsi-ld:AgriParcel:p-1", thermal_limits={
        "heat_damage_c": None, "frost_damage_c": None, "heat_accum_hours": None, "frost_by_stage": WHEAT})
    assert pipeline._frost_limits(ctx) == WHEAT
    assert pipeline._frost_limits(CropContext(parcel_id="p-1")) == []
    assert pipeline._frost_limits(None) == []


# ── a canopy result and the frost verdict on the same day ──────────────────


def _t(condition, severity):
    return ThermalStressResult(condition=condition, severity=severity)


def test_a_canopy_no_stress_does_not_hide_the_frost():
    out = pipeline.worse_thermal(_t("no_stress", "LOW"), _t("frost_damage", "HIGH"))
    assert (out.condition, out.severity) == ("frost_damage", "HIGH")


def test_a_worse_canopy_heat_wins():
    out = pipeline.worse_thermal(_t("heat_stress", "CRITICAL"), _t("frost_damage", "HIGH"))
    assert out.condition == "heat_stress"


def test_no_frost_verdict_keeps_the_canopy_result():
    assert pipeline.worse_thermal(_t("heat_warning", "MEDIUM"), None).condition == "heat_warning"
    assert pipeline.worse_thermal(None, None) is None


# ── nightly run and sensor rewrite (real compute_assessment/trigger; I/O faked) ──


@pytest.fixture(autouse=True)
def _fresh_tmin_cache():
    pipeline._tmin_cache.clear()
    yield
    pipeline._tmin_cache.clear()


# A sown crop with 100 GDD sits in the table's first stage, "vegetative".
SOWN = "2026-06-01"
STAGES = {"vegetative": (0.0, 500.0), "flowering": (500.0, 900.0)}
VEGETATIVE_LIMIT = [{"stage": "vegetative", "threshold_c": -1.0, "exposure_h": 2.0, "source": "test"}]


def _night(monkeypatch, *, tmin, limits, stages=STAGES, zones=None, sown=SOWN):
    import types

    from app.schemas import StageTable
    from tests.test_pipeline_under_panel_stress import FakeRedis
    from tests.test_scheduled_daily_balance import _setup_scheduled

    redis = FakeRedis()
    published, _ = _setup_scheduled(monkeypatch, redis)
    crop = types.SimpleNamespace(
        crop=types.SimpleNamespace(eppo="TRZAX", name="wheat"),
        variety=None, management=None, season=None, phenology_source="default",
        thermal_limits={"heat_damage_c": None, "frost_damage_c": None, "heat_accum_hours": None,
                        "frost_by_stage": limits},
    )

    async def _crop(*a, **k):
        return crop

    async def _table(*a, **k):
        return StageTable(stages=stages) if stages else None

    calls = []

    async def _tmin(tenant_id, parcel_id, day):
        calls.append((tenant_id, parcel_id, day))
        return tmin

    async def _zones(*a, **k):
        return zones

    async def _season(*a, **k):
        return sown

    async def _gdd(*a, **k):
        return {"gdd_total": 100.0, "days_count": 30}

    monkeypatch.setattr(pipeline.context_client, "get_crop_context", _crop, raising=False)
    monkeypatch.setattr(pipeline.context_client, "resolve_season_start", _season, raising=False)
    monkeypatch.setattr(pipeline, "_fetch_gdd", _gdd)
    monkeypatch.setattr(pipeline.parcel_site, "get_parcel_stage_table", _table)
    monkeypatch.setattr(pipeline, "_fetch_last_day_tmin", _tmin)
    if zones:
        monkeypatch.setattr(pipeline, "resolve_zones", _zones, raising=False)
    return published, calls, redis


def _rollup(published):
    return [e for e in published["entities"] if e["type"] == "CropHealthAssessment"][-1]


@pytest.mark.asyncio
async def test_night_frost_under_the_stage_limit_is_published_as_damage(monkeypatch):
    from tests.test_scheduled_daily_balance import URN, YDAY

    published, calls, _ = _night(monkeypatch, tmin=(-3.0, "parcel_weather"), limits=VEGETATIVE_LIMIT)
    out = await pipeline.compute_assessment(URN, "tenant-a")

    assert calls == [("tenant-a", URN, YDAY)]
    assert out.phenology_stage == "vegetative"
    assert (out.thermal.condition, out.thermal.severity) == ("frost_damage", "CRITICAL")
    assert out.thermal.data_fidelity == "parcel_weather"
    # The faked water balance alone gives HIGH: CRITICAL can only come from the frost.
    assert out.overall_severity == Severity.CRITICAL
    entity = _rollup(published)
    assert entity["thermalCondition"]["value"] == "frost_damage"
    assert entity["thermalSeverity"]["value"] == "CRITICAL"


@pytest.mark.asyncio
async def test_night_frost_without_a_stage_limit_publishes_no_thermal_verdict(monkeypatch):
    from tests.test_scheduled_daily_balance import URN

    published, _, _ = _night(monkeypatch, tmin=(-6.0, "model_analysis"), limits=WHEAT)
    out = await pipeline.compute_assessment(URN, "tenant-a")

    assert out.thermal is None
    entity = _rollup(published)
    assert "thermalCondition" not in entity and "thermalSeverity" not in entity


@pytest.mark.asyncio
async def test_night_without_a_gdd_stage_publishes_no_thermal_verdict(monkeypatch):
    from tests.test_scheduled_daily_balance import URN

    published, calls, _ = _night(monkeypatch, tmin=(-3.0, "parcel_weather"), limits=VEGETATIVE_LIMIT, stages=None)
    out = await pipeline.compute_assessment(URN, "tenant-a")

    assert out.thermal is None and calls == []
    assert "thermalCondition" not in _rollup(published)


@pytest.mark.asyncio
async def test_planned_crop_not_yet_sown_gets_no_thermal_verdict(monkeypatch):
    from tests.test_scheduled_daily_balance import URN

    published, calls, _ = _night(monkeypatch, tmin=(-3.0, "parcel_weather"), limits=VEGETATIVE_LIMIT, sown=None)
    out = await pipeline.compute_assessment(URN, "tenant-a")

    assert out.thermal is None and calls == []
    assert "thermalCondition" not in _rollup(published)


@pytest.mark.asyncio
async def test_night_without_yesterday_publishes_no_thermal_verdict(monkeypatch):
    from tests.test_scheduled_daily_balance import URN

    published, _, _ = _night(monkeypatch, tmin=None, limits=VEGETATIVE_LIMIT)
    out = await pipeline.compute_assessment(URN, "tenant-a")

    assert out.thermal is None
    assert "thermalCondition" not in _rollup(published)


@pytest.mark.asyncio
async def test_night_filled_minimum_is_a_regional_proxy(monkeypatch):
    from tests.test_scheduled_daily_balance import URN

    _night(monkeypatch, tmin=(-0.5, "model_analysis"), limits=VEGETATIVE_LIMIT)
    out = await pipeline.compute_assessment(URN, "tenant-a")

    assert (out.thermal.condition, out.thermal.data_fidelity) == ("frost_warning", "regional_proxy")


@pytest.mark.asyncio
async def test_sensor_rewrite_of_the_day_keeps_the_night_frost(monkeypatch):
    from tests.test_pipeline_under_panel_stress import _trigger
    from tests.test_scheduled_daily_balance import URN

    published, calls, redis = _night(monkeypatch, tmin=(-3.0, "parcel_weather"), limits=VEGETATIVE_LIMIT)
    await pipeline.compute_assessment(URN, "tenant-a")
    out = await _trigger(redis)

    assert (out.thermal.condition, out.thermal.severity) == ("frost_damage", "CRITICAL")
    assert out.overall_severity == Severity.CRITICAL
    assert _rollup(published)["thermalCondition"]["value"] == "frost_damage"
    assert len(calls) == 1  # the sensor rewrite reuses the night's minimum


@pytest.mark.asyncio
async def test_every_zone_inherits_the_parcel_frost_verdict(monkeypatch):
    from app.services.zonation import Zone
    from tests.test_pipeline_under_panel_stress import _Z0, _Z1
    from tests.test_scheduled_daily_balance import URN

    zones = [Zone("z0", _Z0, urn="urn:ngsi-ld:AgriManagementZone:t:p1:z0"),
             Zone("z1", _Z1, urn="urn:ngsi-ld:AgriManagementZone:t:p1:z1")]
    published, _, _ = _night(monkeypatch, tmin=(-3.0, "parcel_weather"), limits=VEGETATIVE_LIMIT, zones=zones)
    out = await pipeline.compute_assessment(URN, "tenant-a")

    zone_entities = [e for e in published["entities"] if e["type"] != "CropHealthAssessment"]
    assert len(zone_entities) == 2
    assert {e["thermalCondition"]["value"] for e in zone_entities} == {"frost_damage"}
    assert (out.phenology_stage, out.thermal.condition) == ("vegetative", "frost_damage")
