"""A window with a gap gives no result, and a reading the window could not keep is never lost in silence."""

import asyncio
import logging
import os
import time
from datetime import datetime, timezone

import pytest

os.environ.setdefault("POSTGRES_URL", "postgresql://test:test@localhost:5432/test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("INTERNAL_SERVICE_SECRET", "test-secret")
os.environ.setdefault("API_PREFIX", "/api/crop-health")
os.environ.setdefault("KEYCLOAK_URL", "http://keycloak:8080/auth")

from app.engines.window_coverage import (  # noqa: E402
    MAX_GAP_S, MAX_READING_AGE_S, MIN_READINGS, freshness, gaps, window_coverage,
)

DAY = 86400.0
EVERY_15_MIN = [i * 900.0 for i in range(97)]


def _cov(ts, now=DAY):
    return window_coverage(ts, span_s=DAY, now=now)


# ── question 1: is the data recent? ─────────────────────────────────────────


def test_freshness_is_its_own_question():
    assert freshness(DAY - MAX_READING_AGE_S, now=DAY)
    assert not freshness(DAY - MAX_READING_AGE_S - 1, now=DAY)


def test_a_sensor_silent_for_three_hours_is_stale_not_a_gap():
    cov = _cov(EVERY_15_MIN, now=DAY + 3 * 3600.0)
    assert not cov.ok and cov.reason == "stale" and cov.latest_age_s == 10800.0


# ── question 2: does the window have gaps? ──────────────────────────────────


def test_a_regular_day_is_covered():
    cov = _cov(EVERY_15_MIN)
    assert cov.ok and cov.reason == "ok" and cov.window_end == DAY and cov.window_start == 0.0


def test_a_gap_longer_than_the_tolerable_one_is_not_covered():
    ts = [t for t in EVERY_15_MIN if not 40000 < t < 44000]  # 4 readings missing: 75 min > 60 min
    cov = _cov(ts)
    assert not cov.ok and cov.reason == "gap" and cov.largest_gap_s == 4500.0


def test_a_gap_of_exactly_the_tolerable_one_is_covered():
    ts = [t for t in EVERY_15_MIN if not 40000 < t < 43000]  # 3 readings missing: 60 min
    assert _cov(ts).ok


def test_one_missed_reading_is_not_a_gap():
    ts = [t for t in EVERY_15_MIN if t != 45000.0]  # 30 min
    assert _cov(ts).ok


def test_a_fast_sensors_jitter_is_not_a_gap():
    ts = [i * 60.0 for i in range(1441)]  # every minute
    ts = [t for t in ts if not 30000 < t < 33000]  # 51 min without readings: > 3 min, < 60 min
    cov = _cov(ts)
    assert cov.ok and cov.allowed_gap_s == MAX_GAP_S


def test_a_slow_sensors_one_missed_reading_is_not_a_gap():
    hourly = [i * 3600.0 for i in range(25)]
    ts = [t for t in hourly if t != 43200.0]  # 2 h: above the 60 min gap, below 3 x its 1 h cadence
    cov = _cov(ts)
    assert cov.ok and cov.allowed_gap_s == 3 * 3600.0


def test_the_windows_start_counts_as_an_interval():
    late_start = [t for t in EVERY_15_MIN if t >= 7200.0]  # first reading 2 h into the day
    assert _cov(late_start).reason == "gap"


def test_a_batch_uploaded_late_is_judged_on_its_own_day_not_on_now():
    # The newest reading is 90 min old (a logger uploading in batches): fresh, and the day ending
    # at it has no gap, although 90 min is longer than the tolerable gap: the two questions are
    # answered apart.
    cov = _cov(EVERY_15_MIN, now=DAY + 90 * 60.0)
    assert cov.ok and cov.window_end == DAY and cov.latest_age_s == 5400.0


def test_gaps_alone_do_not_read_the_clock():
    assert gaps(EVERY_15_MIN, span_s=DAY).ok  # no "now" at all


def test_too_few_readings_say_nothing():
    ts = [i * DAY / (MIN_READINGS - 1) for i in range(MIN_READINGS - 1)]
    assert _cov(ts, now=ts[-1]).reason == "too_few_readings"


@pytest.fixture(autouse=True)
def _fresh_fault_log():
    from app.services import pipeline

    pipeline._mds_fault_log.clear()
    yield
    pipeline._mds_fault_log.clear()


# ── the pipeline states no MDS and says why ─────────────────────────────────


def test_a_window_without_the_peak_states_no_mds_and_warns(caplog):
    from app.schemas import TimeseriesPoint
    from app.services import pipeline

    readings = [TimeseriesPoint(ts=t, value=5000.0 + (t % 7)) for t in EVERY_15_MIN if not 40000 < t < 50000]
    before = pipeline._mds_not_covered
    with caplog.at_level(logging.WARNING, logger=pipeline.logger.name):
        pipeline._log_mds_not_covered(readings, "acme", "urn:ngsi-ld:Device:acme:dendro-1", DAY)
    assert pipeline._mds_not_covered == before + 1
    (rec,) = [r for r in caplog.records if "MDS not stated" in r.getMessage()]
    msg = rec.getMessage()
    assert "tenant=acme" in msg and "device=urn:ngsi-ld:Device:acme:dendro-1" in msg
    assert "reason=gap" in msg and "gap_s=10800" in msg and "age_s=0" in msg
    assert "5000" not in msg  # no reading values in the log


def test_a_stale_window_is_reported_as_stale(caplog):
    from app.schemas import TimeseriesPoint
    from app.services import pipeline

    readings = [TimeseriesPoint(ts=t, value=5000.0) for t in EVERY_15_MIN]
    with caplog.at_level(logging.WARNING, logger=pipeline.logger.name):
        pipeline._log_mds_not_covered(readings, "acme", "dev", DAY + 3 * 3600.0)
    (rec,) = [r for r in caplog.records if "MDS not stated" in r.getMessage()]
    assert "reason=stale" in rec.getMessage() and "age_s=10800" in rec.getMessage()


def test_a_covered_window_is_not_reported(caplog):
    from app.schemas import TimeseriesPoint
    from app.services import pipeline

    readings = [TimeseriesPoint(ts=t, value=5000.0) for t in EVERY_15_MIN]
    before = pipeline._mds_not_covered
    with caplog.at_level(logging.WARNING, logger=pipeline.logger.name):
        pipeline._log_mds_not_covered(readings, "acme", "dev", DAY)
    assert pipeline._mds_not_covered == before
    assert not [r for r in caplog.records if "MDS not stated" in r.getMessage()]


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if "MDS not stated" in r.getMessage()]


def _gappy():
    from app.schemas import TimeseriesPoint

    return [TimeseriesPoint(ts=t, value=5000.0) for t in EVERY_15_MIN if not 40000 < t < 50000]


def test_a_lasting_gap_warns_when_it_starts_then_once_an_hour_and_counts_every_reading(caplog):
    from app.services import pipeline

    before = pipeline._mds_not_covered
    with caplog.at_level(logging.WARNING, logger=pipeline.logger.name):
        for minute in range(0, 121):  # one reading a minute for two hours, the gap still inside
            pipeline._log_mds_not_covered(_gappy(), "acme", "dev", DAY + minute * 60.0)
    logged = _warnings(caplog)
    assert len(logged) == 3  # minute 0, minute 60, minute 120
    assert pipeline._mds_not_covered == before + 121  # no result is lost from the count
    assert "not_logged_since_last=0" in logged[0]
    assert "not_logged_since_last=59" in logged[1] and "not_logged_since_last=59" in logged[2]


def test_each_device_warns_on_its_own(caplog):
    from app.services import pipeline

    with caplog.at_level(logging.WARNING, logger=pipeline.logger.name):
        pipeline._log_mds_not_covered(_gappy(), "acme", "dev-a", DAY)
        pipeline._log_mds_not_covered(_gappy(), "acme", "dev-b", DAY + 60.0)
        pipeline._log_mds_not_covered(_gappy(), "tenant-b", "dev-a", DAY + 120.0)
    assert len(_warnings(caplog)) == 3


def test_a_covered_window_in_between_lets_the_next_fault_warn_at_once(caplog):
    from app.schemas import TimeseriesPoint
    from app.services import pipeline

    covered = [TimeseriesPoint(ts=t, value=5000.0) for t in EVERY_15_MIN]
    with caplog.at_level(logging.WARNING, logger=pipeline.logger.name):
        pipeline._log_mds_not_covered(_gappy(), "acme", "dev", DAY)
        pipeline._log_mds_not_covered(covered, "acme", "dev", DAY + 60.0)
        pipeline._log_mds_not_covered(_gappy(), "acme", "dev", DAY + 120.0)
    assert len(_warnings(caplog)) == 2
    assert pipeline._mds_fault_log  # the new fault is tracked again


def test_a_stated_mds_forgets_the_devices_fault():
    from app.services import pipeline

    pipeline._log_mds_not_covered(_gappy(), "acme", "dev", DAY)
    assert ("acme", "dev") in pipeline._mds_fault_log
    pipeline._mds_window_recovered("acme", "dev")
    assert ("acme", "dev") not in pipeline._mds_fault_log


# ── a reading the window cannot keep ────────────────────────────────────────


class _Redis:
    def __init__(self, fail_times: int):
        self.fail_times = fail_times
        self.calls = 0
        self.stored = []

    async def store_reading(self, device_id, metric, timestamp, value):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ConnectionError("redis down")
        self.stored.append((device_id, metric, timestamp, value))


@pytest.fixture
def no_sleep(monkeypatch):
    from app.api import webhooks

    waits = []

    async def _sleep(s):
        waits.append(s)

    monkeypatch.setattr(webhooks.asyncio, "sleep", _sleep)
    return waits


@pytest.fixture
def downstream(monkeypatch):
    from app.api import webhooks

    calls = []

    async def _allows(*a):
        return True

    async def _record(**k):
        calls.append("record")

    async def _trigger(**k):
        calls.append("trigger")

    monkeypatch.setattr(webhooks._medium_gate, "allows", _allows)
    monkeypatch.setattr(webhooks.pipeline, "record_parcel_reading", _record)
    monkeypatch.setattr(webhooks.pipeline, "trigger", _trigger)
    return calls


async def _ingest(redis):
    from app.api import webhooks
    from app.schemas import MetricType

    await webhooks._ingest_reading(
        device_id="urn:ngsi-ld:Device:acme:dendro-1", metric_name="stemDiameter",
        metric_type=MetricType.TRUNK_DIAMETER, value=5123.0, ts=1_000_000.0,
        unit_code="4H", tenant_id="acme", redis_state=redis,
    )


async def test_redis_down_loses_the_reading_with_an_error_and_a_count(caplog, no_sleep, downstream):
    from app.api import webhooks

    redis = _Redis(fail_times=99)
    before = webhooks._lost_readings
    with caplog.at_level(logging.ERROR, logger=webhooks.logger.name):
        await _ingest(redis)
    assert redis.calls == 3 and no_sleep == [1.0, 3.0]
    assert webhooks._lost_readings == before + 1
    (rec,) = [r for r in caplog.records if "reading lost" in r.getMessage()]
    msg = rec.getMessage()
    assert rec.levelno == logging.ERROR
    assert "tenant=acme" in msg and "device=urn:ngsi-ld:Device:acme:dendro-1" in msg
    assert "metric=trunkDiameter" in msg and "ts=1000000.0" in msg and "attempts=3" in msg
    assert "5123" not in msg and "redis down" not in msg  # neither the value nor the error text
    assert downstream == []  # nothing downstream runs on a reading the window does not hold


async def test_a_retry_that_succeeds_keeps_the_reading(caplog, no_sleep, downstream):
    from app.api import webhooks

    redis = _Redis(fail_times=1)
    before = webhooks._lost_readings
    with caplog.at_level(logging.ERROR, logger=webhooks.logger.name):
        await _ingest(redis)
    assert redis.stored and no_sleep == [1.0]
    assert webhooks._lost_readings == before
    assert not [r for r in caplog.records if "reading lost" in r.getMessage()]
    assert downstream == ["record", "trigger"]


async def test_no_retry_slot_left_loses_the_reading_at_once(monkeypatch, no_sleep, downstream):
    from app.api import webhooks

    monkeypatch.setattr(webhooks, "_retry_slots", asyncio.Semaphore(0))
    redis = _Redis(fail_times=99)
    before = webhooks._lost_readings
    await asyncio.wait_for(_ingest(redis), timeout=5)  # a wait for a slot would hang here
    assert redis.calls == 1 and no_sleep == []  # never waits for a slot
    assert webhooks._lost_readings == before + 1


async def test_retrying_readings_are_bounded_and_release_their_slot(monkeypatch, downstream):
    """Many readings at once against a dead Redis: at most MAX_RETRYING_READINGS wait; every slot comes back."""
    from app.api import webhooks

    monkeypatch.setattr(webhooks, "STORE_RETRY_WAITS_S", (0.01, 0.01))
    slots = asyncio.Semaphore(4)
    monkeypatch.setattr(webhooks, "_retry_slots", slots)
    redis = _Redis(fail_times=10_000)
    await asyncio.gather(*[_ingest(redis) for _ in range(20)])
    assert redis.calls == 4 * 3 + 16 * 1  # 4 retried three times, 16 lost at their first failure
    assert slots._value == 4


# ── through the pipeline, on the real clock ─────────────────────────────────

from tests.test_post_maturity import _no_network, _offline_context  # noqa: E402,F401 -- autouse here too


class _WindowRedis:
    """Trunk diameter every 15 min over the last 24 h, stamped against the real clock."""

    def __init__(self, skip=lambda age_s: False, lag_s=0.0):
        now = time.time() - lag_s
        self.hours_asked = []
        self.points = [
            (now - age, 5000.0 + (100.0 if 20 * 3600 < age < 21 * 3600 else 0.0)
             - (100.0 if 5 * 3600 < age < 6 * 3600 else 0.0))
            for age in [i * 900.0 for i in range(96)] if not skip(age)
        ]

    async def get_window(self, device_id, metric, hours=None):
        from app.schemas import TimeseriesPoint

        if metric != "trunkDiameter":
            return []
        self.hours_asked.append(hours)
        return [TimeseriesPoint(ts=t, value=v) for t, v in sorted(self.points)]

    async def get_latest(self, *a, **k):
        return None


async def _mds_through_pipeline(redis):
    from app.schemas import CropHealthAssessment, MetricType, PhenologyParams, SoilProperties
    from app.services import pipeline

    a = CropHealthAssessment(parcel_id="p1", assessed_at=datetime.now(timezone.utc))
    await pipeline._run_engines(
        a, metric_type=MetricType.TRUNK_DIAMETER.value, weather=None,
        phenology=PhenologyParams(stage="flowering", mds_ref=150.0),
        redis_state=redis, entity_id="urn:ngsi-ld:Device:acme:dendro-1", effective_parcel="p1",
        tenant_id="acme", species="generic", crop_context=None, variety_name=None, gdd=None,
        soil=SoilProperties(), root_depth_mm=600.0, now=datetime.now(timezone.utc), publish=False,
    )
    return a


async def test_the_pipeline_states_the_mds_of_a_covered_day():
    redis = _WindowRedis()
    a = await _mds_through_pipeline(redis)
    assert a.mds is not None and a.mds.mds_um == 200.0
    assert redis.hours_asked == [26]  # a fresh window's whole day plus the freshness margin


async def test_the_pipeline_states_the_mds_of_a_batch_that_arrived_late():
    a = await _mds_through_pipeline(_WindowRedis(lag_s=90 * 60.0))
    assert a.mds is not None and a.mds.mds_um == 200.0


async def test_the_pipeline_states_no_mds_of_a_stale_day():
    a = await _mds_through_pipeline(_WindowRedis(lag_s=3 * 3600.0))
    assert a.mds is None


async def test_the_pipeline_states_no_mds_when_the_afternoon_minimum_is_missing(caplog):
    from app.services import pipeline

    gappy = _WindowRedis(skip=lambda age: 4 * 3600 < age < 7 * 3600)  # the 5-6 h-ago minimum is gone
    with caplog.at_level(logging.WARNING, logger=pipeline.logger.name):
        a = await _mds_through_pipeline(gappy)
    assert a.mds is None
    assert [r for r in caplog.records if "MDS not stated" in r.getMessage() and "reason=gap" in r.getMessage()]
