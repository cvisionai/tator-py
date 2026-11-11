"""Read-only by default: recover GDALInfo from an existing stored TIFF."""

import argparse
import json
import os
from urllib.parse import urlparse
from osgeo import gdal

from .cog import inspect, metadata
from .tiff import _field, ensure_gdal_attribute
from ..util.get_api import get_api


def repair(api, project, media_id, apply=False):
    media = api.get_media(media_id, presigned=3600)
    if media.project != project:
        raise ValueError("Media does not belong to the requested project")
    files = _field(media.media_files, "image", []) or []
    images = [f for f in files if _field(f, "mime") == "image/tiff"]
    if len(images) != 1:
        raise ValueError("Metadata repair requires exactly one stored TIFF")
    url = _field(images[0], "path")
    if urlparse(url).scheme not in ("https", "http"):
        raise ValueError("Stored TIFF did not resolve to a signed HTTP URL")
    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        info = inspect("/vsicurl/" + url)
    except Exception:
        # GDAL exceptions can contain the signed URL; do not expose it in logs.
        raise RuntimeError(
            "Could not inspect stored TIFF; check range/CORS access"
        ) from None
    finally:
        gdal.PopErrorHandler()
    previous = media.attributes.get("GDALInfo") or {}
    if isinstance(previous, str):
        previous = json.loads(previous)
    ingest = dict(previous.get("ingest", {}))
    if ingest.get("status") == "processing":
        raise ValueError("Do not repair metadata during an active ingest")
    ingest.update(metadata_repair=True)
    summary = metadata(info, ingest)
    changed = summary != previous
    if apply and changed:
        ensure_gdal_attribute(api, media.type)
        api.update_media(
            media_id,
            {
                "width": info["size"][0],
                "height": info["size"][1],
                "attributes": {"GDALInfo": summary},
            },
        )
    return {
        "media_id": media_id,
        "changed": changed,
        "applied": bool(apply and changed),
        "GDALInfo": summary,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="https://cloud.tator.io")
    parser.add_argument("--token", default=os.getenv("TATOR_TOKEN"))
    parser.add_argument("--project", type=int, required=True)
    parser.add_argument("--media-id", type=int, action="append", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not args.token:
        parser.error("Provide --token or TATOR_TOKEN")
    api = get_api(args.host, args.token)
    for media_id in args.media_id:
        print(
            json.dumps(repair(api, args.project, media_id, args.apply), allow_nan=False)
        )


if __name__ == "__main__":
    main()
