"""The soil keeps its horizons, so each root depth gets its own FC and WP from one cached read."""
import pytest

from app.engines.root_zone import SoilHorizon
from app.schemas import SoilProperties
from app.services import context_client
from app.services.soil_profile import soil_for_root

SUMMARY = {
    "horizons": [
        {"depthFrom": 0, "depthTo": 5, "fieldCapacity": 0.306, "wiltingPoint": 0.153,
         "ksatSaturated": 117.26, "hydrologicGroup": "A", "usdaTextureClass": "sandy-loam"},
        {"depthFrom": 5, "depthTo": 30, "fieldCapacity": 0.2, "wiltingPoint": 0.1,
         "ksatSaturated": 55.0, "hydrologicGroup": "A", "usdaTextureClass": "sandy-loam"},
    ],
    "dataSource": "idena",
}


@pytest.fixture
def soil_calls(monkeypatch):
    calls = []

    class _Resp:
        status_code = 200

        def json(self):
            return SUMMARY

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers=None):
            calls.append(url)
            return _Resp()

    context_client._soil_cache.clear()
    monkeypatch.setattr(context_client.httpx, "AsyncClient", lambda **kw: _Client())
    yield calls
    context_client._soil_cache.clear()


@pytest.mark.asyncio
async def test_one_cached_read_serves_every_root_depth(soil_calls):
    first = await context_client.get_soil_properties("p-1", "tenant-a")
    second = await context_client.get_soil_properties("p-1", "tenant-a")
    assert len(soil_calls) == 1
    assert first.horizons == second.horizons == (
        SoilHorizon(0, 5, 0.306, 0.153), SoilHorizon(5, 30, 0.2, 0.1),
    )
    shallow, deep = soil_for_root(second, 50.0), soil_for_root(second, 300.0)
    assert (shallow.field_capacity, shallow.wilting_point) == pytest.approx((0.306, 0.153))
    assert deep.field_capacity == pytest.approx((0.306 * 5 + 0.2 * 25) / 30)
    assert deep.wilting_point == pytest.approx((0.153 * 5 + 0.1 * 25) / 30)


@pytest.mark.asyncio
async def test_surface_properties_stay_those_of_the_first_horizon(soil_calls):
    soil = soil_for_root(await context_client.get_soil_properties("p-1", "tenant-a"), 300.0)
    assert (soil.ksat_mm_h, soil.scs_hydrologic_group, soil.usda_texture_class) == (117.26, "A", "sandy-loam")


def test_applying_another_depth_starts_again_from_the_horizons():
    soil = SoilProperties(horizons=(SoilHorizon(0, 30, 0.3, 0.1), SoilHorizon(30, 100, 0.4, 0.25)))
    assert soil_for_root(soil_for_root(soil, 900.0), 300.0) == soil_for_root(soil, 300.0)


def test_a_soil_without_horizons_is_returned_unchanged():
    soil = SoilProperties(field_capacity=0.31, wilting_point=0.14)
    assert soil_for_root(soil, 600.0) is soil


def test_the_soil_read_is_not_modified():
    soil = SoilProperties(field_capacity=0.31, wilting_point=0.14, horizons=(SoilHorizon(0, 30, 0.3, 0.1),))
    soil_for_root(soil, 300.0)
    assert (soil.field_capacity, soil.wilting_point) == (0.31, 0.14)


def test_a_depth_beyond_the_data_is_marked():
    soil = SoilProperties(horizons=(SoilHorizon(0, 30, 0.3, 0.1),))
    assert soil_for_root(soil, 300.0).root_zone_complete
    assert not soil_for_root(soil, 600.0).root_zone_complete
