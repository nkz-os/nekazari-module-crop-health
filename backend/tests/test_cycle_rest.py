"""The rest of the crop-cycle row: no direct AgriCrop read, no URN shown as a crop, cycle-based figures."""
import pathlib
import re
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

from app.services import context_client, weekly_report
from app.services.worklist import next_job

APP = pathlib.Path(__file__).resolve().parent.parent / "app"
URN_CROP = "urn:ngsi-ld:AgriCrop:tenant-a:c_1"


def test_no_module_queries_agricrop_directly():
    """Crop cycles are read only through the SDK timeline; the module never queries AgriCrop itself."""
    query = re.compile(r"""(type\s*=\s*|_query\w*\(\s*(\w+\s*,\s*)?|query_entities\(\s*)["']AgriCrop["']|type=AgriCrop\b""")
    hits = [f"{p.relative_to(APP)}:{n}" for p in APP.rglob("*.py")
            for n, line in enumerate(p.read_text().splitlines(), 1) if query.search(line)]
    assert hits == []
    for caught in ('client.query_entities(type="AgriCrop", q=x)', 'client.query_entities("AgriCrop")',
                   '_query("AgriCrop", q, 10)', '_query_all(client, "AgriCrop")', 'f"{url}?type=AgriCrop&q={q}"'):
        assert query.search(caught), caught  # the pattern does catch each form


@pytest.mark.asyncio
async def test_activation_no_longer_asks_for_an_agricrop():
    from app.api import setup

    with patch.object(setup, "INTERNAL_SECRET", "s3cr3t"), \
            patch("app.api.setup.ModuleActivation") as MA, \
            patch("app.api.setup.SubscriptionRegistrar") as SR:
        MA.return_value.ensure_entities = AsyncMock(
            return_value={"created": 1, "skipped": 0, "errors": [], "entity_ids": []})
        MA.return_value.close = AsyncMock()
        SR.return_value.ensure_all = AsyncMock(return_value={"created": 0, "skipped": 1, "errors": []})
        body = setup.SetupParcelRequest(parcel_id="p1", tenant_id="tenant-a", action="activate")
        req = type("R", (), {"headers": {"X-Internal-Service-Secret": "s3cr3t"}, "client": None})()
        await setup.setup_parcel(req, body)  # type: ignore[arg-type]
    asked = MA.return_value.ensure_entities.await_args.kwargs["entities"]
    assert [e["type"] for e in asked] == ["CropHealthAssessment"]


def _sow(planned: dict, lang="es"):
    tl = {"current": None, "pending": {"start": {"date": "2026-11-10", "provenance": "planned"}, **planned}}
    return next_job(assessment=None, timeline=tl, agro=None, alerts=[], forecast=None,
                    today=date(2026, 10, 26), lang=lang)


def test_a_catalogue_plan_is_named_never_by_its_urn():
    job = _sow({"crop": URN_CROP, "crop_id": "urn:ngsi-ld:AgriParcelOperation:tenant-a:s1",
                "crop_name": "Mezcla forrajera", "species": None})
    assert job["kind"] == "sow"
    assert (job["detail"]["crop"], job["detail"]["species"]) == ("Mezcla forrajera", None)


def test_a_plan_known_only_by_its_urn_is_not_a_sowing_to_name():
    job = _sow({"crop": URN_CROP, "crop_id": "urn:ngsi-ld:AgriParcelOperation:tenant-a:s1"})
    assert job["kind"] == "none_until" and "urn:" not in str(job)


def test_a_species_that_is_a_url_is_not_printed():
    job = _sow({"species": "https://example.org/concept/c_1", "crop_name": "trigo"})
    assert (job["detail"]["crop"], job["detail"]["species"]) == ("trigo", None)


def test_a_fallow_plan_is_never_a_sowing():
    job = _sow({"kind": "fallow", "crop_name": "Barbecho"})
    assert job["kind"] != "sow"
    assert _sow({"kind": "crop", "crop_name": "Barbecho"})["kind"] == "sow"  # control: same plan as a crop


def test_planned_crop_field_never_carries_a_urn():
    from app.api.assessments import _planned_crop

    tl = {"current": None, "pending": {"species": URN_CROP, "start": {"date": "2026-11-10", "provenance": "planned"}}}
    assert _planned_crop(tl, date(2026, 10, 26)) is None
    tl["pending"]["species"] = "TRZDU"
    assert _planned_crop(tl, date(2026, 10, 26))["species"] == "TRZDU"


def test_planned_crop_agrees_with_the_worklist_on_fallow_and_catalogue_names():
    from app.api.assessments import _planned_crop

    day = date(2026, 10, 26)
    start = {"date": "2026-11-10", "provenance": "planned"}
    fallow = {"current": None, "pending": {"kind": "fallow", "species": "Barbecho", "start": start}}
    assert _planned_crop(fallow, day) is None and _sow(fallow["pending"])["kind"] != "sow"
    named = {"current": None, "pending": {"kind": "crop", "species": None, "crop": URN_CROP,
                                          "crop_name": "Mezcla forrajera", "start": start}}
    assert _planned_crop(named, day)["species"] == "Mezcla forrajera" and _sow(named["pending"])["kind"] == "sow"


@pytest.mark.anyio
async def test_weekly_base_temperature_is_the_assessed_cycle_not_the_crop_context(monkeypatch):
    asked = []

    async def _crop(parcel_id, tenant_id=""):
        return context_client.CurrentCrop("ZEAMX", None, None, "annual")

    async def _ctx(**k):
        raise AssertionError("the crop-context no longer names the weekly crop")

    async def _table(species):
        asked.append(species)
        return context_client._DEFAULT_STAGE_TABLE

    monkeypatch.setattr(context_client, "read_current_crop", _crop)
    monkeypatch.setattr(context_client, "get_crop_context", _ctx)
    monkeypatch.setattr(context_client, "get_phenology_stages", _table)
    await weekly_report._base_temp("tenant-a", "p1")

    async def _none(parcel_id, tenant_id=""):
        raise context_client.CropNotAssessed("fallow")

    monkeypatch.setattr(context_client, "read_current_crop", _none)
    await weekly_report._base_temp("tenant-a", "p1")

    async def _down(parcel_id, tenant_id=""):
        raise context_client.CropUnavailable("down")

    monkeypatch.setattr(context_client, "read_current_crop", _down)
    await weekly_report._base_temp("tenant-a", "p1")
    assert asked == ["ZEAMX", "generic", "generic"]
