"""Field capacity and wilting point of the root zone from the soil horizons.

FAO-56 eq. 82 gives the total available water of one uniform soil,
``TAW = 1000 (FC - WP) Zr``. FAO-56 has no method for a layered one: here the
equation is applied to each horizon over the part of it the roots reach, and
summed. The result is returned as the thickness-weighted mean FC and WP, so
``(fc - wp) * root_depth`` is that sum.
"""
from __future__ import annotations

import math
from typing import Any, NamedTuple


class SoilHorizon(NamedTuple):
    """One soil layer: limits in cm, field capacity and wilting point in cm3/cm3."""

    top_cm: float
    bottom_cm: float
    fc: float
    wp: float


class RootZone(NamedTuple):
    fc: float
    wp: float
    # False when part of the depth had no horizon and the nearest one was used.
    complete: bool


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def parse_horizons(raw: Any) -> tuple[SoilHorizon, ...]:
    """The soil module's horizons that can be used; the others are left out."""
    if not isinstance(raw, list):
        return ()
    out = []
    for h in raw:
        if not isinstance(h, dict):
            continue
        top, bottom = _num(h.get("depthFrom")), _num(h.get("depthTo"))
        fc, wp = _num(h.get("fieldCapacity")), _num(h.get("wiltingPoint"))
        if top is None or bottom is None or fc is None or wp is None:
            continue
        if 0 <= top < bottom and fc > wp >= 0:
            out.append(SoilHorizon(top, bottom, fc, wp))
    return tuple(out)


def root_zone(horizons: tuple[SoilHorizon, ...], depth_mm: float) -> RootZone | None:
    """Thickness-weighted FC and WP from the surface to ``depth_mm``; None without data.

    Overlapping horizons count each centimetre once, for the one that starts first.
    A depth no horizon covers takes the nearest one and makes the result incomplete.
    The soil data does not say where the soil itself ends (bedrock), so a shallow
    soil is over-estimated.
    """
    if not horizons or not math.isfinite(depth_mm) or depth_mm <= 0:
        return None
    depth = depth_mm / 10.0

    # Horizons cut so that none overlaps the ones above it.
    layers: list[SoilHorizon] = []
    reached = 0.0
    for h in sorted(horizons):
        top = max(h.top_cm, reached)
        if h.bottom_cm > top:
            layers.append(h._replace(top_cm=top))
            reached = h.bottom_cm

    complete = layers[0].top_cm <= 0 and layers[-1].bottom_cm >= depth
    fc_sum = wp_sum = 0.0
    for i, h in enumerate(layers):
        # Each layer also covers half of the gap to its neighbours, and the ends the rest.
        above = layers[i - 1].bottom_cm if i else None
        below = layers[i + 1].top_cm if i + 1 < len(layers) else None
        start = 0.0 if above is None else (above + h.top_cm) / 2
        end = math.inf if below is None else (h.bottom_cm + below) / 2
        if above is not None and above < h.top_cm and above < depth:
            complete = False
        thickness = min(end, depth) - start
        if thickness > 0:
            fc_sum += h.fc * thickness
            wp_sum += h.wp * thickness
    return RootZone(fc_sum / depth, wp_sum / depth, complete)
