"""compactionRiskFactors as the context broker stores and returns it.

The broker refuses an empty array and answers a one-element array as the bare
element; the API always answers a list.
"""
from datetime import datetime, timezone

import pytest

from app.api.assessment_mapper import map_entity_to_assessment
from app.schemas import CompactionRiskResult, CropHealthAssessment
from app.services import pipeline

NOW = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)


def _assessment(factors):
    return CropHealthAssessment(parcel_id="p-1", assessed_at=NOW, compaction_risk=CompactionRiskResult(
        risk_level="moderate", risk_score=40.0, susceptibility_score=0.5,
        contributing_factors=list(factors), advisory="compaction.advisory.normal_management"))


def test_no_factors_stores_no_empty_list_and_reads_back_empty():
    e = _assessment([]).to_ngsi_ld()
    assert "compactionRiskFactors" not in e
    assert "compactionRiskFactors" in pipeline._WATER_STRESS_OPTIONAL_ATTRS  # cleared when omitted
    m = map_entity_to_assessment(e)
    assert m["compactionRiskFactors"] == [] and m["compactionRisk"]["factors"] == []


@pytest.mark.parametrize("stored", ["wet_soil", ["wet_soil"]], ids=["unwrapped", "list"])
def test_one_factor_reads_as_a_list(stored):
    e = _assessment(["wet_soil"]).to_ngsi_ld()
    e["compactionRiskFactors"]["value"] = stored
    m = map_entity_to_assessment(e)
    assert m["compactionRiskFactors"] == ["wet_soil"] and m["compactionRisk"]["factors"] == ["wet_soil"]
