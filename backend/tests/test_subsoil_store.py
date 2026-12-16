"""Water moving between the root zone and the soil the roots have not reached yet."""
import pytest

from app.engines.subsoil import MAX_ROOT_DEPTH_MM, drain_into_subsoil, move_root

AWC_ROOT, AWC_SUB = 30.0, 70.0  # mm of available capacity above and below the roots


def test_growing_roots_bring_their_share_of_the_subsoil_water():
    # The roots take 20 of the 70 mm of subsoil capacity, which is half full.
    sw, sub = move_root(12.0, 35.0, AWC_ROOT, AWC_SUB, 50.0)
    assert (sw, sub) == pytest.approx((22.0, 25.0))


def test_growing_into_a_dry_subsoil_brings_no_water():
    assert move_root(12.0, 0.0, AWC_ROOT, AWC_SUB, 50.0) == pytest.approx((12.0, 0.0))


def test_shrinking_roots_leave_their_water_in_the_subsoil():
    sw, sub = move_root(24.0, 35.0, AWC_ROOT, AWC_SUB, 15.0)
    assert (sw, sub) == pytest.approx((12.0, 47.0))


@pytest.mark.parametrize("new_awc", [0.0, 5.0, 30.0, 55.0, 100.0])
def test_moving_the_root_never_creates_or_loses_water(new_awc):
    sw, sub = move_root(24.0, 35.0, AWC_ROOT, AWC_SUB, new_awc)
    assert sw + sub == pytest.approx(59.0)
    assert 0 <= sw <= new_awc + 1e-9
    assert 0 <= sub <= 100.0 - new_awc + 1e-9


def test_drainage_fills_the_subsoil_and_only_the_rest_percolates():
    assert drain_into_subsoil(10.0, 65.0, AWC_SUB) == pytest.approx((70.0, 5.0))
    assert drain_into_subsoil(3.0, 65.0, AWC_SUB) == pytest.approx((68.0, 0.0))


def test_roots_at_the_maximum_depth_have_no_subsoil_to_fill():
    assert MAX_ROOT_DEPTH_MM == 800.0
    assert drain_into_subsoil(10.0, 0.0, 0.0) == pytest.approx((0.0, 10.0))
