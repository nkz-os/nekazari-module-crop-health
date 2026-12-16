"""Each day's root depth for the balance: from the season's daily degree days."""
from datetime import date

import pytest

from app.engines.root_zone import SoilHorizon
from app.schemas import SoilProperties
from app.services import pipeline

SOWING, YESTERDAY = date(2026, 12, 1), date(2026, 12, 11)


def test_a_crop_just_sown_has_the_initial_root_and_an_unknown_one_the_default():
    assert pipeline._resolve_root_depth("TRZAX", 0.0, None) == 150.0
    assert pipeline._resolve_root_depth("TRZAX", None, None) == 300.0


def test_the_root_follows_the_degree_days_accumulated_by_each_day():
    daily = {date(2026, 12, 1): 5.0, date(2026, 12, 2): 10.0, date(2026, 12, 3): 40.0}
    root_on = pipeline._root_by_day("TRZAX", 100.0, daily, SOWING, YESTERDAY)
    assert root_on(date(2026, 12, 2)) == pytest.approx(157.0)
    assert root_on(date(2026, 12, 3)) == pytest.approx(178.0)


def test_before_sowing_the_root_is_the_initial_one():
    root_on = pipeline._root_by_day("TRZAX", 100.0, {SOWING: 10.0}, SOWING, YESTERDAY)
    assert root_on(date(2026, 11, 20)) == 150.0


def test_a_day_without_degree_days_keeps_the_previous_root_and_the_last_day_the_season_total():
    root_on = pipeline._root_by_day("TRZAX", 100.0, {SOWING: 10.0}, SOWING, YESTERDAY)
    assert root_on(date(2026, 12, 5)) == pytest.approx(157.0)
    assert root_on(YESTERDAY) == pytest.approx(220.0)


def test_without_daily_degree_days_the_root_grows_evenly_from_sowing():
    root_on = pipeline._root_by_day("TRZAX", 100.0, {}, SOWING, YESTERDAY)
    assert root_on(date(2026, 12, 6)) == pytest.approx(150.0 + 70.0 / 2)
    assert root_on(YESTERDAY) == pytest.approx(220.0)


@pytest.mark.parametrize("species, gdd, expected", [("OLVEU", 500.0, 800.0), ("TRZAX", None, 300.0)])
def test_a_root_that_does_not_depend_on_degree_days_is_constant(species, gdd, expected):
    root_on = pipeline._root_by_day(species, gdd, {}, SOWING, YESTERDAY)
    assert {root_on(d) for d in (date(2026, 11, 1), date(2026, 12, 6), YESTERDAY)} == {expected}


@pytest.mark.asyncio
async def test_season_gdd_carries_the_running_total_of_each_day(monkeypatch):
    class _Resp:
        status_code = 200

        def json(self):
            return {
                "totals": {"gdd": 14.0, "days_counted": {"gdd": 2}}, "gdd_method": "aquacrop_m3",
                "days": [
                    {"date": "2026-12-01", "tmin_c": 2.0, "tmax_c": 10.0},
                    {"date": "2026-12-02", "tmin_c": 4.0, "tmax_c": 12.0},
                    {"date": "2026-12-03", "tmin_c": None, "tmax_c": 12.0},
                ],
            }

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, params=None, headers=None):
            return _Resp()

    settings = type("S", (), {"weather_daily_url": "http://weather"})()
    monkeypatch.setattr(pipeline, "get_settings", lambda: settings)
    monkeypatch.setattr(pipeline, "_hmac_secret", lambda: "x")
    monkeypatch.setattr(pipeline, "_utc_today", lambda: date(2026, 12, 4))
    monkeypatch.setattr(pipeline, "_SEASON_MIN_COVERAGE", 0.5)
    monkeypatch.setattr(pipeline.httpx, "AsyncClient", lambda **kw: _Client())
    res = await pipeline._fetch_gdd("tenant-a", "2026-12-01", "p-1", base_temp=0.0, upper_cutoff=26.0,
                                    gdd_method="aquacrop_m3")
    assert res["gdd_total"] == 14.0
    assert res["daily"] == {date(2026, 12, 1): 6.0, date(2026, 12, 2): 14.0}


def test_the_balance_soil_is_the_root_zones():
    soil = SoilProperties(horizons=(SoilHorizon(0, 30, 0.30, 0.10), SoilHorizon(30, 100, 0.40, 0.25)))
    assert pipeline._awc_mm(soil, 500.0) == pytest.approx(0.2 * 300 + 0.15 * 200)
