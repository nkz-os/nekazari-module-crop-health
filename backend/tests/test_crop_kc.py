"""Each day's Kc comes from bioorch's curve; without one there is a reason, never a default."""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app.schemas import StageTable
from app.services import context_client, crop_kc

SOWING, TODAY = date(2026, 11, 1), date(2026, 12, 16)
DAYS = [[0, 0.7], [30, 0.7], [170, 1.15], [210, 1.15], [240, 0.25]]
CEREAL = StageTable(base_temp=0.0, upper_cutoff=26.0, gdd_method="aquacrop_m3")


def curve(**over):
    return {"species": "wheat", "available": True, "reason": None, "perennial": False, "basis": "own_row",
            "analogueOf": None, "confidence": "medium", "kcBeforeSowing": 0.7, "days": {"points": DAYS},
            "thermal": {"baseTemp": 0.0, "upperCutoff": 26.0, "gddMethod": "aquacrop_m3",
                        "points": [[0, 0.7], [229, 0.7], [1186, 1.15], [1700, 1.15], [2400, 0.25]]}, **over}


def gdd(per_day=10.0, until=TODAY - timedelta(days=1)):
    n = (until - SOWING).days + 1
    return {SOWING + timedelta(days=i): per_day * (i + 1) for i in range(n)}


def kc(c, daily=None, table=CEREAL, fallback=0.9):
    return crop_kc.crop_kc(c, SOWING, daily if daily is not None else gdd(), table, TODAY, fallback)


def test_a_cereal_advances_with_the_degree_days_of_each_day():
    res = kc(curve())
    # Day 45: 450 degree days.
    assert res.on(TODAY - timedelta(days=1)) == pytest.approx(0.7 + 0.45 * (450 - 229) / (1186 - 229))
    assert res.on(SOWING) == pytest.approx(0.7) and res.low is False


def test_the_curve_is_held_after_its_last_point_and_before_sowing():
    res = kc(curve(), gdd(per_day=100.0))
    assert res.on(TODAY - timedelta(days=1)) == pytest.approx(0.25)
    assert res.on(SOWING - timedelta(days=5)) == pytest.approx(0.7)


@pytest.mark.parametrize("table", [
    StageTable(base_temp=10.0, upper_cutoff=26.0, gdd_method="aquacrop_m3"),
    StageTable(base_temp=0.0, upper_cutoff=30.0, gdd_method="aquacrop_m3"),
    StageTable(base_temp=0.0, upper_cutoff=26.0, gdd_method="simple_avg_capped"),
    None,
])
def test_other_degree_days_are_never_read_on_the_thermal_curve(table):
    res = kc(curve(), table=table)
    assert res.on(SOWING + timedelta(days=43)) == pytest.approx(0.7 + 0.45 * (44 - 30) / 140)
    assert res.low is True


def test_one_missing_day_moves_the_whole_season_to_the_calendar():
    daily = gdd()
    del daily[SOWING + timedelta(days=20)]
    res = kc(curve(), daily)
    assert res.on(TODAY - timedelta(days=1)) == pytest.approx(0.7 + 0.45 * (45 - 30) / 140)
    assert res.low is True


def test_a_crop_with_only_a_calendar_curve_keeps_its_own_confidence():
    assert kc(curve(thermal=None)).low is False
    assert kc(curve(thermal=None, confidence="low")).low is True


@pytest.mark.parametrize("reason", ["no_stage_lengths", "unknown_species", "sowing_unknown"])
def test_no_curve_is_no_coefficient_and_not_the_fallback(reason):
    res = kc(curve(available=False, reason=reason, perennial=False, days=None, thermal=None, confidence=None))
    assert (res.on, res.reason) == (None, reason)


def test_a_perennial_keeps_todays_value_with_low_confidence():
    res = kc(curve(available=False, reason="perennial", perennial=True, days=None, thermal=None, confidence=None))
    assert res.on(TODAY) == 0.9 and res.low is True and res.reason is None


@pytest.mark.parametrize("answer", [None, {}, {"available": True, "days": {"points": "x"}}])
def test_no_answer_is_unreachable(answer):
    res = kc(answer)
    assert (res.on, res.reason) == (None, crop_kc.UNREACHABLE)


@pytest.mark.asyncio
async def test_a_failed_request_is_not_cached(monkeypatch):
    answers = [503, 200, 200]
    seen = []

    class Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

        async def get(self, url, params=None):
            seen.append((url, params))
            return SimpleNamespace(status_code=answers[len(seen) - 1], json=lambda: curve())

    context_client._kc_curve_cache.clear()
    monkeypatch.setattr(context_client, "get_settings", lambda: SimpleNamespace(bioorchestrator_url="http://b"))
    monkeypatch.setattr(context_client.httpx, "AsyncClient", Client)
    ask = lambda: context_client.get_kc_curve("TRZAX", SOWING, lat=42.71234, lon=-1.6, irrigation="rainfed")  # noqa: E731
    assert await ask() is None
    assert (await ask())["available"] and (await ask())["available"]
    assert len(seen) == 2
    assert seen[0][0] == "http://b/api/graph/crop-coefficient-curve"
    assert seen[0][1]["sowing"] == "2026-11-01" and seen[0][1]["irrigation"] == "rainfed"
