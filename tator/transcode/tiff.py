"""Publish validated COGs with placement metadata before exposing image files."""

import hashlib
import logging
import os
import time

from osgeo import gdal
from ..util._upload_file import _upload_file
from ..util.get_api import get_api
from .cog import convert, metadata

logger = logging.getLogger(__name__)


def _field(obj, key, default=None):
    return (
        obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)
    )


def ensure_gdal_attribute(api, type_id):
    def existing():
        return next(
            (
                a
                for a in api.get_media_type(type_id).attribute_types
                if _field(a, "name") == "GDALInfo"
            ),
            None,
        )

    attribute = existing()
    if attribute is None:
        try:
            api.create_attribute_type(
                type_id,
                {
                    "entity_type": "MediaType",
                    "addition": {"name": "GDALInfo", "dtype": "blob", "visible": False},
                },
            )
        except Exception:
            # Reconcile a concurrent schema addition; never depend on error wording.
            attribute = existing()
            if attribute is None:
                raise
        else:
            attribute = existing()
    if attribute is None or _field(attribute, "dtype") != "blob":
        raise ValueError("GDALInfo must be a blob attribute")


def add_alpha_to_webp(input_path, output_path, webp_quality=85):
    """Compatibility entry point; preserve source validity instead of opaque alpha."""
    return convert(
        input_path,
        output_path,
        {
            "preferred_multiband_compression": "WEBP",
            "compression_quality": webp_quality,
        },
    )


def tiff_transcode_logic(args, path, paths, media_id):
    started = time.monotonic()
    api = get_api(args.host, args.token)
    media = api.get_media(media_id)
    ensure_gdal_attribute(api, media.type)
    media_type = api.get_media_type(media.type)
    config = media_type.extended_info or {}
    profile = {
        "preferred_multiband_compression": str(
            config.get("preferred_multiband_compression") or "WEBP"
        ).upper(),
        "compression_quality": config.get("compression_quality"),
    }
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    fingerprint = digest.hexdigest()
    suffix = f"{fingerprint[:24]}-v2"
    names = {"thumbnail": f"cog-{suffix}.png", "image": f"cog-{suffix}.tif"}
    previous = _field(media, "attributes", {}).get("GDALInfo", {})
    matching = (
        isinstance(previous, dict)
        and previous.get("ingest", {}).get("source_sha256") == fingerprint
        and previous.get("ingest", {}).get("processing_revision") == 2
        and previous.get("ingest", {}).get("encoding_profile") == profile
    )

    def attached(role, name=None):
        files = _field(api.get_media(media_id), "media_files", {}) or {}
        return any(
            str(_field(f, "path", ""))
            .split("?")[0]
            .endswith("/" + (name or names[role]))
            for f in (_field(files, role, []) or [])
        )

    if (
        matching
        and previous.get("ingest", {}).get("status") == "complete"
        and all(attached(role) for role in names)
    ):
        logger.info("COG ingest already completed for media %s", media_id)
        return

    os.makedirs(paths["transcoded"], exist_ok=True)
    output_path = os.path.join(paths["transcoded"], names["image"])
    info, provenance = convert(path, output_path, config)
    provenance.update(
        source_sha256=fingerprint, encoding_profile=profile, status="processing"
    )
    summary = metadata(info, provenance)
    width, height = info["size"]
    # All local inspection/thumbnail failures happen before publishing resources.
    # Scientific rasters retain all bands in the COG; thumbnail is only a preview.
    preview_bands = [1] if len(info["bands"]) < 3 else [1, 2, 3]
    if (
        len(info["bands"]) == 4
        and info["bands"][3].get("colorInterpretation") == "Alpha"
    ):
        preview_bands = [1, 2, 3, 4]
    thumb = gdal.Translate(
        paths["thumbnail"],
        output_path,
        format="PNG",
        width=256,
        height=256,
        outputType=gdal.GDT_Byte,
        bandList=preview_bands,
    )
    if thumb is None:
        raise RuntimeError("COG thumbnail generation failed")
    thumb = None
    # PATCH only this attribute: unrelated attributes are not replayed from a stale GET.
    api.update_media(
        media_id,
        {
            "height": height,
            "width": width,
            "attributes": {"GDALInfo": summary},
        },
    )

    for role, filename in names.items():
        if matching and attached(role):
            continue
        local = paths["thumbnail"] if role == "thumbnail" else output_path
        uploaded = None
        for _, uploaded in _upload_file(
            api,
            args.project,
            local,
            media_id=media_id,
            filename=filename,
            bucket_id=args.bucket_id,
        ):
            pass
        if uploaded is None:
            raise RuntimeError(f"COG {role} upload returned no object")
        key = uploaded.key
        # Reconcile lost attachment responses on an explicit workflow retry.
        if not attached(role, key.rsplit("/", 1)[-1]):
            api.create_image_file(
                media_id,
                {
                    "path": key,
                    "size": os.stat(local).st_size,
                    "resolution": [256, 256]
                    if role == "thumbnail"
                    else [height, width],
                    "mime": "image/png" if role == "thumbnail" else "image/tiff",
                },
                role=role,
                bucket_id=args.bucket_id,
            )
    summary["ingest"]["status"] = "complete"
    api.update_media(media_id, {"attributes": {"GDALInfo": summary}})
    logger.info(
        "COG ingest completed for media %s in %.2fs; output=%s bytes",
        media_id,
        time.monotonic() - started,
        os.stat(output_path).st_size,
    )
