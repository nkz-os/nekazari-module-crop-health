"""Root-zone field capacity and wilting point from the soil horizons."""
import pytest

from app.engines.root_zone import SoilHorizon, parse_horizons, root_zone

LAYERED = (
    SoilHorizon(0, 5, 0.306, 0.153),
    SoilHorizon(5, 15, 0.203, 0.096),
    SoilHorizon(15, 30, 0.186, 0.085),
    SoilHorizon(30, 60, 0.365, 0.217),
    SoilHorizon(60, 100, 0.359, 0.215),
)


def _awc(zone, depth_mm):
    return (zone.fc - zone.wp) * depth_mm


def test_weights_each_horizon_by_its_thickness_inside_the_roots():
    zone = root_zone(LAYERED, 400.0)
    assert _awc(zone, 400.0) == pytest.approx(0.153 * 50 + 0.107 * 100 + 0.101 * 150 + 0.148 * 100)
    assert zone.complete


def test_roots_inside_the_first_horizon_use_it_alone():
    zone = root_zone(LAYERED, 30.0)
    assert (zone.fc, zone.wp) == pytest.approx((0.306, 0.153))


def test_uniform_soil_gives_the_single_horizon_result():
    uniform = (SoilHorizon(0, 30, 0.27, 0.12), SoilHorizon(30, 100, 0.27, 0.12))
    zone = root_zone(uniform, 750.0)
    assert (zone.fc, zone.wp) == pytest.approx((0.27, 0.12))
    assert zone.complete


def test_order_of_the_horizons_does_not_matter():
    assert root_zone(tuple(reversed(LAYERED)), 400.0) == root_zone(LAYERED, 400.0)


def test_roots_below_the_last_horizon_extend_it_and_are_incomplete():
    zone = root_zone((SoilHorizon(0, 30, 0.30, 0.10), SoilHorizon(30, 60, 0.40, 0.25)), 900.0)
    assert _awc(zone, 900.0) == pytest.approx(0.20 * 300 + 0.15 * 600)
    assert not zone.complete


def test_a_gap_takes_the_nearest_horizon_and_is_incomplete():
    # 20-40 cm missing: 20-30 is nearer the upper one, 30-40 the lower one.
    zone = root_zone((SoilHorizon(0, 20, 0.30, 0.10), SoilHorizon(40, 60, 0.40, 0.25)), 600.0)
    assert _awc(zone, 600.0) == pytest.approx(0.20 * 300 + 0.15 * 300)
    assert not zone.complete


def test_a_soil_starting_below_the_surface_extends_its_first_horizon_up():
    zone = root_zone((SoilHorizon(10, 30, 0.30, 0.10),), 300.0)
    assert _awc(zone, 300.0) == pytest.approx(0.20 * 300)
    assert not zone.complete


def test_overlapping_horizons_count_each_centimetre_once_for_the_shallower_start():
    zone = root_zone((SoilHorizon(0, 30, 0.30, 0.10), SoilHorizon(20, 60, 0.40, 0.25)), 600.0)
    assert _awc(zone, 600.0) == pytest.approx(0.20 * 300 + 0.15 * 300)
    assert zone.complete


def test_a_horizon_contained_in_another_is_ignored():
    zone = root_zone((SoilHorizon(0, 60, 0.30, 0.10), SoilHorizon(10, 20, 0.40, 0.25)), 600.0)
    assert _awc(zone, 600.0) == pytest.approx(0.20 * 600)


@pytest.mark.parametrize("horizons, depth", [((), 300.0), (LAYERED, 0.0), (LAYERED, float("nan"))])
def test_nothing_to_average_gives_none(horizons, depth):
    assert root_zone(horizons, depth) is None


def test_parse_keeps_valid_horizons_and_drops_unusable_ones():
    raw = [
        {"depthFrom": 0, "depthTo": 5, "fieldCapacity": 0.3, "wiltingPoint": 0.1},
        {"depthFrom": 5, "depthTo": 15, "fieldCapacity": None, "wiltingPoint": 0.1},
        {"depthFrom": 15, "depthTo": 30, "fieldCapacity": 0.1, "wiltingPoint": 0.2},
        {"depthFrom": 30, "depthTo": 30, "fieldCapacity": 0.3, "wiltingPoint": 0.1},
        {"depthTo": 60, "fieldCapacity": 0.3, "wiltingPoint": 0.1},
        "not a horizon",
        {"depthFrom": "60", "depthTo": "100", "fieldCapacity": "0.35", "wiltingPoint": "0.2"},
    ]
    assert parse_horizons(raw) == (SoilHorizon(0, 5, 0.3, 0.1), SoilHorizon(60, 100, 0.35, 0.2))


def test_parse_of_anything_but_a_list_is_empty():
    assert parse_horizons(None) == ()
    assert parse_horizons({"depthFrom": 0}) == ()
