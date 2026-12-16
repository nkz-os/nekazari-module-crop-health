"""A zone's soil comes by layers, like the parcel's, and is read at the root depth."""
from types import SimpleNamespace

import pytest

from app.engines.root_zone import SoilHorizon
from app.schemas import SoilProperties
from app.services.crop_kc import CropKc
from app.services import context_client, pipeline
from app.services.zone_inputs import _soil_from_zone

LAYERS = {"0-30": (0.30, 0.10, "B"), "30-60": (0.36, 0.20, "C"), "60-100": (0.40, 0.28, "D")}
ZONE = SimpleNamespace(zone_id="z1", zone_version="v1", zone_rank=1, geometry={})


class Cache:
    def __init__(self):
        self.data = {}

    async def get_json(self, key):
        return self.data.get(key)

    async def set_json(self, key, value, ttl_s):
        self.data[key] = value
        return True


@pytest.fixture
def soil_module(monkeypatch):
    state = SimpleNamespace(calls=[], fail=set(), inherited=set(), cache=Cache())

    class Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

        async def post(self, url, json=None, headers=None):
            depth = json["depth"]
            state.calls.append(depth)
            fc, wp, group = LAYERS[depth]
            entry = {"zoneId": "z1", "provider": "x",
                     "fidelity": "parcel_inherited" if depth in state.inherited else "zone_specific",
                     "horizon": {"fieldCapacity": fc, "wiltingPoint": wp, "hydrologicGroup": group}}
            return SimpleNamespace(status_code=503 if depth in state.fail else 200,
                                   json=lambda: {"zones": [entry]})

    monkeypatch.setattr(context_client, "_zone_cache", lambda: state.cache)
    monkeypatch.setattr(context_client.httpx, "AsyncClient", Client)
    return state


async def fetch():
    return await context_client.get_zone_soil("urn:p", "acme", [ZONE], parcel_short="p1")


@pytest.mark.asyncio
async def test_each_layer_is_asked_once_and_the_surface_describes_the_zone(soil_module):
    first, second = await fetch(), await fetch()
    assert soil_module.calls == ["0-30", "30-60", "60-100"]
    assert first == second
    soil = _soil_from_zone(first["z1"])
    assert soil["hydrologicGroup"] == "B"
    assert soil["horizons"] == (
        SoilHorizon(0, 30, 0.30, 0.10), SoilHorizon(30, 60, 0.36, 0.20), SoilHorizon(60, 100, 0.40, 0.28))


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", ["0-30", "30-60", "60-100"])
async def test_a_layer_without_answer_leaves_the_zone_on_the_parcel_soil(soil_module, depth):
    soil_module.fail.add(depth)
    assert await fetch() == {}
    soil_module.fail.clear()
    assert "z1" in await fetch()  # nothing half-answered was kept


@pytest.mark.asyncio
async def test_a_deep_layer_inherited_from_the_parcel_is_not_the_zones(soil_module):
    soil_module.inherited.add("60-100")
    soil = _soil_from_zone((await fetch())["z1"])
    assert [h.bottom_cm for h in soil["horizons"]] == [30, 60]


def test_the_zone_soil_is_read_at_the_root_depth():
    parcel = SoilProperties(field_capacity=0.27, wilting_point=0.12,
                            horizons=(SoilHorizon(0, 100, 0.27, 0.12),))
    zone = {"fieldCapacity": 0.30, "wiltingPoint": 0.10, "hydrologicGroup": "B",
            "horizons": (SoilHorizon(0, 30, 0.30, 0.10), SoilHorizon(30, 60, 0.36, 0.20))}
    shallow = pipeline._zone_soil_model(parcel, zone, 300.0)
    deep = pipeline._zone_soil_model(parcel, zone, 600.0)
    assert (shallow.field_capacity, shallow.wilting_point) == (pytest.approx(0.30), pytest.approx(0.10))
    assert (deep.field_capacity, deep.wilting_point) == (pytest.approx(0.33), pytest.approx(0.15))
    assert deep.horizons == zone["horizons"] and deep.scs_hydrologic_group == "B"
    assert pipeline._zone_soil_model(parcel, zone, 800.0).root_zone_complete is False


@pytest.mark.asyncio
async def test_the_zone_balance_steps_on_the_zones_own_layers(monkeypatch):
    from app.services.zone_inputs import ZoneInputs
    from datetime import datetime, timezone

    seen = []

    async def advance(*a, soil, **k):
        seen.append(soil)
        return None

    monkeypatch.setattr(pipeline, "advance_daily_balance", advance)
    layers = (SoilHorizon(0, 30, 0.30, 0.10), SoilHorizon(30, 60, 0.36, 0.20))
    zone_soil = {"fieldCapacity": 0.30, "wiltingPoint": 0.10, "horizons": layers}
    parcel = SoilProperties(field_capacity=0.27, wilting_point=0.12, horizons=(SoilHorizon(0, 100, 0.27, 0.12),))
    ctx = {"phenology": None, "soil": parcel, "root_depth_mm": 600.0, "now": datetime(2026, 12, 16, tzinfo=timezone.utc),
           "kc": CropKc(lambda day: 0.85),
           "species": "OLVEU", "gdd": None, "gdd_by_day": {}, "season_start": None}
    other = SimpleNamespace(zone_id="z2", zone_version="v1", zone_rank=2, geometry={})
    inputs = {
        "z1": ZoneInputs(zone=ZONE, weather={}, weather_daily=[], sensors={}, soil=zone_soil,
                         fidelity={"soil": "zone_specific"}),
        "z2": ZoneInputs(zone=other, weather={}, weather_daily=[], sensors={}, soil=zone_soil,
                         fidelity={"soil": "parcel_inherited"}),
    }
    await pipeline._scheduled_zone_balances("urn:p", "p1", "acme", [ZONE, other], inputs, ctx,
                                       redis_state=object(), depletion_p=0.5, now_ts=0.0)
    assert [s.horizons for s in seen] == [layers, parcel.horizons]
    assert seen[0].field_capacity == pytest.approx(0.33)


@pytest.mark.asyncio
async def test_only_the_zone_missing_a_layer_is_left_out(monkeypatch):
    async def call(kind, url, parcel_id, tenant_id, zones, body, parcel_short):
        entry = {"fidelity": "zone_specific", "horizon": {"fieldCapacity": 0.3, "wiltingPoint": 0.1}}
        return {"z1": entry} if body["depth"] == "30-60" else {"z1": entry, "z2": entry}

    monkeypatch.setattr(context_client, "_zonal_call", call)
    assert list(await fetch()) == ["z1"]
