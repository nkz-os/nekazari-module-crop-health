"""The assessed crop is the crop timeline's current cycle: one read per parcel gives species, variety and season start."""
import pytest

from app.services import context_client as cc


def _cycle(species="TRZAX", *, kind="crop", start="actual", variety=None, lifecycle="annual", species_lifecycle="annual"):
    return {
        "species": species, "kind": kind, "variety": variety, "lifecycle": lifecycle,
        "species_lifecycle": species_lifecycle, "start": {"date": "2026-10-20", "provenance": start},
        "end": {"date": None, "provenance": None},
    }


def _timeline(current=None, previous=None, pending=None, start="2026-10-20"):
    return {"current": current, "previous": previous, "pending": pending,
            "accumulation": {"start": start, "basis": "cycle_start"}}


def _serve(monkeypatch, answer):
    calls = []

    async def fetch(tenant_id, parcel_id, at=None, **kw):
        calls.append((tenant_id, parcel_id))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(cc, "fetch_crop_timeline", fetch)
    return calls


async def _reason(monkeypatch, timeline):
    _serve(monkeypatch, timeline)
    with pytest.raises(cc.CropNotAssessed) as exc:
        await cc.read_current_crop("p1", "tenant-a")
    return exc.value.reason


@pytest.mark.asyncio
async def test_sown_current_cycle_gives_species_variety_and_its_start(monkeypatch):
    calls = _serve(monkeypatch, _timeline(_cycle("PIBSX", variety="Astronaute"), start="2026-11-10"))
    crop = await cc.read_current_crop("p1", "tenant-a")
    assert (crop.species, crop.variety, crop.season_start) == ("PIBSX", "Astronaute", "2026-11-10")
    assert calls == [("tenant-a", "urn:ngsi-ld:AgriParcel:p1")]


@pytest.mark.asyncio
async def test_declared_start_counts_as_sown(monkeypatch):
    _serve(monkeypatch, _timeline(_cycle(start="declared")))
    assert (await cc.read_current_crop("p1", "tenant-a")).species == "TRZAX"


@pytest.mark.asyncio
async def test_fallow_is_not_assessed(monkeypatch):
    assert await _reason(monkeypatch, _timeline(_cycle("", kind="fallow"))) == "fallow"


@pytest.mark.asyncio
async def test_unidentified_crop_is_not_assessed(monkeypatch):
    assert await _reason(monkeypatch, _timeline(_cycle("", kind="unidentified"))) == "crop_unidentified"


@pytest.mark.asyncio
async def test_a_planned_start_is_not_a_sowing(monkeypatch):
    assert await _reason(monkeypatch, _timeline(_cycle(start="planned"))) == "not_sown"


@pytest.mark.asyncio
async def test_no_current_with_a_pending_plan_is_not_sown(monkeypatch):
    tl = _timeline(None, previous=_cycle("FRAAN", species_lifecycle="perennial", lifecycle="unknown"),
                   pending=_cycle("TRZDU", start="planned"))
    assert await _reason(monkeypatch, tl) == "not_sown"


@pytest.mark.asyncio
async def test_after_an_annual_harvest_the_season_has_ended(monkeypatch):
    tl = _timeline(None, previous=_cycle("TRZAX", lifecycle="unknown", species_lifecycle="annual"))
    assert await _reason(monkeypatch, tl) == "season_ended"


@pytest.mark.asyncio
async def test_after_a_perennial_or_unknown_harvest_it_is_assessed_as_today(monkeypatch):
    tl = _timeline(None, previous=_cycle("VITVI", variety="Tempranillo", lifecycle="unknown", species_lifecycle="perennial"),
                   start="2026-01-01")
    _serve(monkeypatch, tl)
    crop = await cc.read_current_crop("p1", "tenant-a")
    assert (crop.species, crop.variety, crop.season_start) == ("VITVI", "Tempranillo", None)
    tl["previous"]["species_lifecycle"] = None
    crop = await cc.read_current_crop("p1", "tenant-a")
    assert crop.species == "VITVI"


@pytest.mark.asyncio
async def test_nothing_on_the_parcel_is_no_committed_crop(monkeypatch):
    assert await _reason(monkeypatch, _timeline(None, start="2026-01-01")) == "no_committed_crop"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [None, RuntimeError("broker down")])
async def test_an_unread_timeline_is_unavailable_never_no_crop(monkeypatch, answer):
    _serve(monkeypatch, answer)
    with pytest.raises(cc.CropUnavailable):
        await cc.read_current_crop("p1", "tenant-a")
    assert not issubclass(cc.CropUnavailable, cc.CropNotAssessed)
