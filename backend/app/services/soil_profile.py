"""The parcel's soil read for a given root depth."""
from __future__ import annotations

from app.engines.root_zone import root_zone
from app.schemas import SoilProperties


def soil_for_root(soil: SoilProperties, root_depth_mm: float) -> SoilProperties:
    """The soil with the field capacity and wilting point of its root zone.

    Everything else stays the first horizon's: infiltration, hydrologic group and
    texture describe the surface. A soil without horizons is returned as it is.
    """
    zone = root_zone(soil.horizons, root_depth_mm)
    if zone is None:
        return soil
    return soil.model_copy(update={
        "field_capacity": zone.fc, "wilting_point": zone.wp, "root_zone_complete": zone.complete,
    })
