"""Water below the roots, down to the maximum root depth.

FAO-56 (chapter 8, example 38) updates the depletion when the root zone deepens
with the water of the soil it reaches: ``Dr,i = Dr,i-1 + 1000 (FC - theta_sub) dZr``.
The example assumes that soil at field capacity because of earlier rain and
irrigation; here its water is tracked instead: drainage from the root zone fills
it and growing roots take their share. All amounts are available water in mm.
"""
from __future__ import annotations

MAX_ROOT_DEPTH_MM = 800.0


def move_root(
    sw_mm: float, sub_sw_mm: float, awc_mm: float, sub_awc_mm: float, new_awc_mm: float
) -> tuple[float, float]:
    """(root zone, subsoil) water after the root zone's capacity becomes ``new_awc_mm``.

    The water in each part is taken as evenly spread over its capacity; the total
    does not change.
    """
    change = new_awc_mm - awc_mm
    if change > 0:
        moved = sub_sw_mm * min(1.0, change / sub_awc_mm) if sub_awc_mm > 0 else 0.0
    elif change < 0:
        moved = sw_mm * change / awc_mm
    else:
        moved = 0.0
    return sw_mm + moved, sub_sw_mm - moved


def drain_into_subsoil(
    drainage_mm: float, sub_sw_mm: float, sub_awc_mm: float
) -> tuple[float, float]:
    """(subsoil water, deep percolation) after the root zone drains ``drainage_mm``."""
    stored = min(drainage_mm, max(0.0, sub_awc_mm - sub_sw_mm))
    return sub_sw_mm + stored, drainage_mm - stored
