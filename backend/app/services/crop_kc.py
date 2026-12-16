"""The crop coefficient (Kc) of each day of the season, read on bioorch's curve.

bioorch owns the values and the curve; here it is only interpolated. The degree-day
curve is used when the season's degree days have the same base, cutoff and method and
no day is missing; otherwise the curve by days after sowing, with low confidence.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from app.schemas import StageTable

logger = logging.getLogger(__name__)

# bioorch did not answer: nothing is known about the crop, so a stored balance stays.
UNREACHABLE = "unreachable"


@dataclass(frozen=True)
class CropKc:
    """``on(day)`` is None when the crop has no coefficient; ``reason`` says why."""

    on: Callable[[date], float] | None
    low: bool = False
    reason: str | None = None
    # Days after sowing at which mid-season starts (full cover, full root); None if unknown.
    full_day: float | None = None
    perennial: bool = False


def _line(points: Any) -> list[tuple[float, float]]:
    line = [(float(x), float(k)) for x, k in points]
    if not line or any(b[0] < a[0] for a, b in zip(line, line[1:])):
        raise ValueError("points are not in order")
    return line


def _at(line: list[tuple[float, float]], x: float) -> float:
    """Linear between points, constant outside them."""
    if x <= line[0][0]:
        return line[0][1]
    for (x0, k0), (x1, k1) in zip(line, line[1:]):
        if x <= x1:
            return k1 if x1 == x0 else k0 + (k1 - k0) * (x - x0) / (x1 - x0)
    return line[-1][1]


def _same_degree_days(thermal: dict, table: StageTable | None) -> bool:
    return isinstance(table, StageTable) and (
        table.base_temp, table.upper_cutoff, table.gdd_method,
    ) == (thermal.get("baseTemp"), thermal.get("upperCutoff"), thermal.get("gddMethod"))


def crop_kc(
    curve: dict | None, sowing: date | None, gdd_by_day: dict[date, float],
    table: StageTable | None, today: date, perennial_kc: float,
) -> CropKc:
    """Kc of each day up to yesterday.

    ``gdd_by_day`` is the total accumulated by the end of each day since sowing.
    ``perennial_kc`` is the value used until perennials have their own curve.
    """
    if not curve:
        return CropKc(None, reason=UNREACHABLE)
    if curve.get("perennial"):
        return CropKc(lambda day: perennial_kc, low=True, perennial=True)
    if not curve.get("available"):
        return CropKc(None, reason=curve.get("reason") or UNREACHABLE)
    if sowing is None:
        return CropKc(None, reason="sowing_unknown")
    try:
        days = _line(curve["days"]["points"])
        full_day = days[2][0] if len(days) == 5 else None  # initial, development, mid, late
        before = float(curve["kcBeforeSowing"])
        thermal = curve.get("thermal")
        warm = _line(thermal["points"]) if thermal else None
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("crop_kc: malformed curve: %s", exc)
        return CropKc(None, reason=UNREACHABLE)

    low = curve.get("confidence") != "medium"
    if warm:
        season = (today - sowing).days  # closed days, sowing included
        complete = all(sowing + timedelta(days=i) in gdd_by_day for i in range(season))
        if complete and _same_degree_days(thermal, table):
            return CropKc(
                lambda day: before if day < sowing else _at(warm, gdd_by_day.get(day, 0.0)),
                low=low, full_day=full_day)
        low = True
    return CropKc(
        lambda day: before if day < sowing else _at(days, (day - sowing).days + 1),
        low=low, full_day=full_day)
