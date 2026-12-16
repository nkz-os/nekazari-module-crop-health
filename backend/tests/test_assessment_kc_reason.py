"""The API says why an assessment has no soil water balance."""
import pytest

from app.api.assessment_mapper import map_entity_to_assessment


def prop(value):
    return {"type": "Property", "value": value}


@pytest.mark.parametrize("attrs,kc,reason", [
    ({"cropSpecies": prop("BRSNN")}, None, "no_crop_coefficient"),
    ({"cropSpecies": prop("TRZDU"), "kc": prop(0.7)}, 0.7, None),
    ({"cropSpecies": prop("TRZDU"), "soilWaterMm": prop(20.0)}, None, None),
    ({}, None, None),
])
def test_the_kc_and_the_reason(attrs, kc, reason):
    out = map_entity_to_assessment({"id": "urn:ngsi-ld:CropHealthAssessment:p1-20261216", **attrs})
    assert (out["kc"], out["soilWaterReason"]) == (kc, reason)
