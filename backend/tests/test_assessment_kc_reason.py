"""The API says why an assessment has no soil water balance, and never blames the crop for a failed read."""
import asyncio
import types

import pytest

from app.api import assessments
from app.api.assessment_mapper import map_entity_to_assessment
from app.services import context_client

NO_CURVE = {"available": False, "reason": "no_stage_lengths", "perennial": False}
NO_SOWING = {"available": False, "reason": "sowing_unknown", "perennial": False}
CURVE = {"available": True, "reason": None, "perennial": False}


def prop(value):
    return {"type": "Property", "value": value}


async def _latest(monkeypatch, attrs, answer):
    asked = []

    async def entities(tenant_id, parcel_id=""):
        return [{"id": "urn:ngsi-ld:CropHealthAssessment:p1-20261216", "assessedAt": prop("2026-12-16T04:00:00Z"), **attrs}]

    async def worklist(*a):
        return {}

    async def names(tenant_id):
        return {}

    async def curve(species, sowing, **site):
        asked.append((species, str(sowing)))
        return answer

    monkeypatch.setattr(assessments, "_fetch_assessment_entities", entities)
    monkeypatch.setattr(assessments, "_latest_worklist", worklist)
    monkeypatch.setattr(assessments, "_fetch_parcel_names", names)
    monkeypatch.setattr(context_client, "get_kc_curve", curve)
    request = types.SimpleNamespace(state=types.SimpleNamespace(tenant_id="acme"))
    out = await assessments.latest_assessments(request, parcelId="p1")
    return out["assessments"][0]["soilWaterReason"], asked


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,reason", [
    (NO_CURVE, "no_crop_coefficient"),
    (NO_SOWING, "sowing_unknown"),
    (None, "coefficient_unavailable"),    # not readable now either
    (CURVE, "coefficient_unavailable"),   # readable now: it was not when the parcel was assessed
])
async def test_the_reason_is_the_curves_own(monkeypatch, answer, reason):
    attrs = {"cropSpecies": prop("TRZDU"), "seasonStart": prop("2026-11-21")}
    assert await _latest(monkeypatch, attrs, answer) == (reason, [("TRZDU", "2026-11-21")])


@pytest.mark.asyncio
@pytest.mark.parametrize("attrs", [
    {"cropSpecies": prop("TRZDU"), "soilWaterMm": prop(20.0)},
    {"cropSpecies": prop("TRZDU"), "kc": prop(0.7)},
    {},
])
async def test_no_reason_and_no_request_when_it_is_not_about_the_coefficient(monkeypatch, attrs):
    assert await _latest(monkeypatch, attrs, NO_CURVE) == (None, [])


def test_the_mapper_gives_the_kc():
    assert map_entity_to_assessment({"id": "urn:x", "kc": prop(0.7)})["kc"] == 0.7


@pytest.mark.asyncio
async def test_a_curve_that_does_not_answer_does_not_hold_the_assessment(monkeypatch):
    async def never(*a, **k):
        await asyncio.sleep(30)

    monkeypatch.setattr(assessments, "_REASON_TIMEOUT_S", 0.05, raising=False)
    monkeypatch.setattr(context_client, "get_kc_curve", never)
    reason = await asyncio.wait_for(assessments._no_balance_reason({}, {"cropSpecies": "TRZDU"}), 1.0)
    assert reason == "coefficient_unavailable"
