"""soilSuitabilityDetail stores no empty list: the broker refuses an empty array in a value."""
from datetime import datetime, timezone

from app.schemas import CropHealthAssessment, SoilSuitability

NOW = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)


def _detail(**kw):
    ss = SoilSuitability(verdict="marginal", **kw)
    return CropHealthAssessment(parcel_id="p-1", assessed_at=NOW, soil_suitability=ss).to_ngsi_ld()["soilSuitabilityDetail"]["value"]


def test_empty_preferred_lists_are_left_out():
    d = _detail(texture={"observed": "loam", "preferred": []}, drainage={"observed": "poor", "preferred": []})
    assert d["texture"] == {"observed": "loam"}
    assert d["drainage"] == {"observed": "poor"}
    assert "[]" not in repr(d)


def test_non_empty_lists_and_scalars_are_kept():
    d = _detail(ph={"observed": 6.5, "range": [6.0, 7.5]}, texture={"observed": "loam", "preferred": ["loam", "silt_loam"]})
    assert d["ph"] == {"observed": 6.5, "range": [6.0, 7.5]}
    assert d["texture"]["preferred"] == ["loam", "silt_loam"]
    assert d["drainage"] is None
