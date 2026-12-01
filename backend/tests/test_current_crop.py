"""The assessed crop is the crop timeline's current cycle: one read per parcel gives species, variety and season start."""
import pytest

from app.services import context_client as cc


def _cycle(species="TRZAX", *, kind="crop", start="actual", variety=None, lifecycle="annual", species_lifecycle="annual",
           crop=None):
    return {
        "species": species, "kind": kind, "variety": variety, "lifecycle": lifecycle, "crop": crop,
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
    assert await _reason(monkeypatch, _timeline(_cycle("Mezcla forrajera", kind="unidentified"))) == "crop_unidentified"


@pytest.mark.asyncio
async def test_a_previous_fallow_is_not_assessed(monkeypatch):
    tl = _timeline(None, previous=_cycle("Fallow", kind="fallow", lifecycle="unknown", species_lifecycle=None))
    assert await _reason(monkeypatch, tl) == "no_committed_crop"


@pytest.mark.asyncio
async def test_a_previous_catalogue_crop_without_eppo_is_not_assessed(monkeypatch):
    tl = _timeline(None, previous=_cycle("Mezcla forrajera", lifecycle="unknown", species_lifecycle=None,
                                         crop="urn:ngsi-ld:AgriCrop:tenant-a:c_1"))
    assert await _reason(monkeypatch, tl) == "crop_unidentified"


@pytest.mark.asyncio
async def test_an_explicit_annual_lifecycle_wins_over_the_species_table(monkeypatch):
    tl = _timeline(None, previous=_cycle("MEDSA", lifecycle="annual", species_lifecycle="perennial"))
    assert await _reason(monkeypatch, tl) == "season_ended"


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


@pytest.mark.asyncio
async def test_reads_the_sdk_timeline_shape(monkeypatch):
    """Through the SDK's own resolver: a parcel with an old and a current AgriCrop is assessed as the current one."""
    from datetime import date

    from nkz_platform_sdk.crop_cycles import ParcelCropData, resolve_parcel_crops

    urn = "urn:ngsi-ld:AgriParcel:p1"

    def crop(cid, species, start, end=None, status="active"):
        return {"id": f"urn:ngsi-ld:AgriCrop:tenant-a:p1:{cid}", "type": "AgriCrop", "hasAgriParcel": urn,
                "species": species, "status": status, "cropRole": "main",
                "actualPlantingDate": start, "actualTerminationDate": end}

    data = ParcelCropData(parcel={"id": urn}, operations=(), crops={}, products={}, legacy_crops=(
        crop("2022", "TRZAX", "2021-11-01", "2022-07-01", "harvested"), crop("2026", "PIBSX", "2026-11-10")))
    _serve(monkeypatch, resolve_parcel_crops(data, date(2026, 12, 1)).to_dict())
    got = await cc.read_current_crop("p1", "tenant-a")
    assert (got.species, got.season_start) == ("PIBSX", "2026-11-10")
