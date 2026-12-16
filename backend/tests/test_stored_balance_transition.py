"""Between the deploy and the first scheduled run only the previous format's state exists."""
from datetime import date

import pytest

from app.engines.root_zone import SoilHorizon
from app.schemas import SoilProperties
from app.services import pipeline
from app.services.redis_state import StoreError
from app.services.soil_profile import soil_for_root

TODAY = date(2026, 12, 16)
# As the pipeline hands it over: already read at today's root depth.
SOIL = soil_for_root(SoilProperties(
    horizons=(SoilHorizon(0, 30, 0.30, 0.10), SoilHorizon(30, 100, 0.40, 0.25))), 600.0)
OLD = {"date": "2026-12-15", "sw_mm": 20.0, "root_depth_mm": 500.0,
       "precip_mm": 1.0, "etc_mm": 2.0, "actual_et_mm": 1.5, "deep_percolation_mm": 0.0}


class Redis:
    def __init__(self, state=None, legacy=None, fail=False):
        self.state, self.legacy, self.fail = state, legacy, fail

    async def get_balance_state(self, tenant, parcel):
        return self.state

    async def get_legacy_balance_state(self, tenant, parcel):
        if self.fail:
            raise StoreError("down")
        return self.legacy


async def read(redis):
    return await pipeline._stored_balance(redis, "tenant-a", "p-1", SOIL, 600.0, 0.5, TODAY)


@pytest.mark.asyncio
async def test_the_old_state_keeps_its_share_of_water_and_its_flows():
    res = await read(Redis(legacy=dict(OLD)))
    # 20 of the old 100 mm (first horizon alone) -> 20 % of the root zone's 90 mm.
    assert (res.sw_mm, res.awc_mm, res.stress_level) == (pytest.approx(18.0), pytest.approx(90.0), "high")
    assert (res.etc_mm, res.actual_et_mm) == (2.0, 1.5)
    assert res.soil_moisture_confidence == "low"


@pytest.mark.asyncio
async def test_the_new_state_wins_over_the_old_one():
    new = {"date": "2026-12-15", "sw_mm": 50.0, "root_depth_mm": 300.0, "sub_sw_mm": 10.0}
    assert (await read(Redis(new, dict(OLD)))).sw_mm == pytest.approx(50.0)


@pytest.mark.asyncio
async def test_an_old_state_out_of_the_window_or_unreadable_is_no_balance():
    assert await read(Redis(legacy={**OLD, "date": "2026-10-01"})) is None
    assert await read(Redis(legacy={**OLD, "sw_mm": "x"})) is None
    assert await read(Redis(fail=True)) is None
    assert await read(Redis()) is None
