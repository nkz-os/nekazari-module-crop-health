"""Fakes for the one crop read both assessment paths make (``context_client.read_current_crop``)."""
from app.services import context_client


def use_current_crop(monkeypatch, species="TRZAX", *, variety=None, season_start=None, lifecycle="annual"):
    """The parcel's crop timeline has this current crop (``season_start`` None: not in season)."""
    async def _read(parcel_id, tenant_id=""):
        return context_client.CurrentCrop(species, variety, season_start, lifecycle)

    monkeypatch.setattr(context_client, "read_current_crop", _read)


def no_crop_to_assess(monkeypatch, reason="no_committed_crop"):
    async def _read(parcel_id, tenant_id=""):
        raise context_client.CropNotAssessed(reason)

    monkeypatch.setattr(context_client, "read_current_crop", _read)


def crop_unreadable(monkeypatch):
    async def _read(parcel_id, tenant_id=""):
        raise context_client.CropUnavailable("broker")

    monkeypatch.setattr(context_client, "read_current_crop", _read)


def crop_from(monkeypatch, read_crop, season=None):
    """Adapts a fake that returns the crop as a dict (None: no crop) and a fake season start."""
    async def _read(parcel_id, tenant_id=""):
        crop = await read_crop(parcel_id, tenant_id)
        if not crop:
            raise context_client.CropNotAssessed("no_committed_crop")
        start = await season(parcel_id, tenant_id) if season else None
        return context_client.CurrentCrop(crop["species"], crop.get("variety"), start, "annual")

    monkeypatch.setattr(context_client, "read_current_crop", _read)
