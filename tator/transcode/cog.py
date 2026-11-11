"""COG inspection and conversion, independent of Tator REST/publication."""

import math
import logging
import shutil
import time
import os
import tempfile
from pathlib import Path

import numpy as np
from osgeo import gdal, osr

gdal.UseExceptions()
REVISION = 2
logger = logging.getLogger(__name__)


def inspect(path):
    return gdal.Info(str(path), format="json")


def _json_value(value):
    if isinstance(value, float) and not math.isfinite(value):
        return (
            "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
        )
    if isinstance(value, dict):
        return {k: _json_value(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(v) for v in value]
    return value


def metadata(info, provenance):
    """Keep legacy placement keys; never serialize paths, URLs or statistics."""
    crs = dict(info.get("coordinateSystem") or {})
    if crs.get("wkt"):
        srs = osr.SpatialReference()
        srs.ImportFromWkt(crs["wkt"])
        name, code = srs.GetAuthorityName(None), srs.GetAuthorityCode(None)
        if name and code:
            crs["authority"] = {"name": name, "code": code}
    result = {
        "schema_version": 2,
        "geoTransform": info.get("geoTransform", []),
        "cornerCoordinates": info.get("cornerCoordinates", {}),
        "size": info["size"],
        "bands": [
            {
                k: b[k]
                for k in (
                    "band",
                    "type",
                    "colorInterpretation",
                    "noDataValue",
                    "mask",
                    "overviews",
                )
                if k in b
            }
            for b in info.get("bands", [])
        ],
        "imageStructure": info.get("metadata", {}).get("IMAGE_STRUCTURE", {}),
        "ingest": provenance,
    }
    if crs:
        result["coordinateSystem"] = crs
    return _json_value(result)


def display_rgb(ds):
    colors = [
        ds.GetRasterBand(i).GetColorInterpretation()
        for i in range(1, ds.RasterCount + 1)
    ]
    return colors in (
        [gdal.GCI_RedBand, gdal.GCI_GreenBand, gdal.GCI_BlueBand],
        [gdal.GCI_RedBand, gdal.GCI_GreenBand, gdal.GCI_BlueBand, gdal.GCI_AlphaBand],
    ) and all(
        ds.GetRasterBand(i).DataType == gdal.GDT_Byte
        for i in range(1, ds.RasterCount + 1)
    )


def validity(ds):
    bands = [ds.GetRasterBand(i) for i in range(1, ds.RasterCount + 1)]
    alpha = next(
        (
            i + 1
            for i, b in enumerate(bands)
            if b.GetColorInterpretation() == gdal.GCI_AlphaBand
        ),
        None,
    )
    explicit = [
        i + 1
        for i, b in enumerate(bands)
        if not b.GetMaskFlags()
        & (gdal.GMF_ALL_VALID | gdal.GMF_NODATA | gdal.GMF_ALPHA)
    ]
    nodata = [
        (i + 1, b.GetNoDataValue())
        for i, b in enumerate(bands)
        if b.GetNoDataValue() is not None and i + 1 != alpha
    ]
    # A declared tuple describes one invalid multiband pixel, not a union of zero channels.
    declared = ds.GetMetadataItem("NODATA_VALUES")
    if declared and not alpha and not explicit:
        values = declared.split()
        if len(values) != ds.RasterCount:
            raise ValueError("NODATA_VALUES must describe every source band")
        nodata = [(i + 1, float(v)) for i, v in enumerate(values)]
    method = (
        "existing_alpha"
        if alpha
        else "explicit_mask"
        if explicit
        else "declared_nodata"
        if nodata
        else "all_valid"
    )
    return {"method": method, "alpha": alpha, "explicit": explicit, "nodata": nodata}


def alpha_window(ds, policy, x, y, w, h):
    alpha = (
        ds.GetRasterBand(policy["alpha"]).ReadAsArray(x, y, w, h).astype(np.uint8)
        if policy["alpha"]
        else np.full((h, w), 255, dtype=np.uint8)
    )
    if policy["explicit"]:
        for band in policy["explicit"]:
            mask = ds.GetRasterBand(band).GetMaskBand().ReadAsArray(x, y, w, h)
            alpha[mask == 0] = 0
    elif not policy["alpha"] and policy["nodata"]:
        invalid = np.ones((h, w), dtype=bool)
        for band, value in policy["nodata"]:
            pixels = ds.GetRasterBand(band).ReadAsArray(x, y, w, h)
            invalid &= np.isnan(pixels) if math.isnan(value) else pixels == value
        alpha[invalid] = 0
    return alpha


def convert(source, output, config=None):
    """Convert without dropping scientific bands. RGB/RGBA validity precedes WebP."""
    config = config or {}
    if Path(source).resolve() == Path(output).resolve():
        raise ValueError("COG output must differ from its source")
    src = gdal.Open(str(source))
    if src is None:
        raise ValueError("Cannot open source TIFF")
    if src.GetMetadata("GEOLOCATION"):
        raise ValueError(
            "Geolocation-array imagery requires a separate georeferencing workflow"
        )
    if src.GetGCPCount() and src.GetGeoTransform(can_return_null=True) is None:
        raise ValueError("GCP-only imagery requires a separate georeferencing workflow")
    rgb = display_rgb(src)
    policy = validity(src)
    requested = str(config.get("preferred_multiband_compression") or "WEBP").upper()
    compression = "WEBP" if rgb and requested == "WEBP" else "ZSTD"
    provenance = {
        "processing_revision": REVISION,
        "validity": policy["method"],
        "source_bands": [
            {
                "band": i,
                "colorInterpretation": gdal.GetColorInterpretationName(
                    src.GetRasterBand(i).GetColorInterpretation()
                ),
                "type": gdal.GetDataTypeName(src.GetRasterBand(i).DataType),
            }
            for i in range(1, src.RasterCount + 1)
        ],
        "source_nodata": [{"band": i, "value": v} for i, v in policy["nodata"]],
        "compression": compression,
    }
    threads = str(min(8, os.cpu_count() or 1))
    options = [
        f"COMPRESS={compression}",
        "BLOCKSIZE=512",
        "BIGTIFF=IF_SAFER",
        f"NUM_THREADS={threads}",
        "OVERVIEWS=IGNORE_EXISTING",
        "OVERVIEW_RESAMPLING=AVERAGE",
    ]
    quality = config.get("compression_quality") if rgb or requested == "ZSTD" else None
    if compression == "WEBP":
        options.append(
            f"QUALITY={max(1, min(100, int(quality if quality is not None else 85)))}"
        )
    else:
        options.append(
            f"LEVEL={max(1, min(22, int(quality if quality is not None else 9)))}"
        )
    temp_path = None
    out = None
    previous_cache = gdal.GetCacheMax()
    gdal.SetCacheMax(min(previous_cache, 128 * 1024 * 1024))
    started = time.monotonic()
    logger.info(
        "COG conversion: %sx%s, %s bands, %s, validity=%s; scratch free=%s bytes",
        src.RasterXSize,
        src.RasterYSize,
        src.RasterCount,
        compression,
        policy["method"],
        shutil.disk_usage(Path(output).parent).free,
    )
    try:
        if rgb:
            # A tiled ZSTD intermediate avoids decompressing the image into RAM.
            handle, temp_path = tempfile.mkstemp(
                suffix=".rgba.tif", dir=str(Path(output).parent)
            )
            os.close(handle)
            out = gdal.GetDriverByName("GTiff").Create(
                temp_path,
                src.RasterXSize,
                src.RasterYSize,
                4,
                gdal.GDT_Byte,
                options=[
                    "TILED=YES",
                    "BLOCKXSIZE=512",
                    "BLOCKYSIZE=512",
                    "COMPRESS=ZSTD",
                    "ZSTD_LEVEL=1",
                    "BIGTIFF=IF_SAFER",
                ],
            )
            transform = src.GetGeoTransform(can_return_null=True)
            if transform is not None:
                out.SetGeoTransform(transform)
            if src.GetProjection():
                out.SetProjection(src.GetProjection())
            for i, color in enumerate(
                (
                    gdal.GCI_RedBand,
                    gdal.GCI_GreenBand,
                    gdal.GCI_BlueBand,
                    gdal.GCI_AlphaBand,
                ),
                1,
            ):
                out.GetRasterBand(i).SetColorInterpretation(color)
            counts = {"missing": 0, "partial": 0, "opaque": 0}
            for y in range(0, src.RasterYSize, 512):
                for x in range(0, src.RasterXSize, 512):
                    w, h = min(512, src.RasterXSize - x), min(512, src.RasterYSize - y)
                    for i in range(1, 4):
                        out.GetRasterBand(i).WriteArray(
                            src.GetRasterBand(i).ReadAsArray(x, y, w, h), x, y
                        )
                    alpha = alpha_window(src, policy, x, y, w, h)
                    counts["missing"] += int(np.count_nonzero(alpha == 0))
                    counts["opaque"] += int(np.count_nonzero(alpha == 255))
                    counts["partial"] += int(
                        np.count_nonzero((alpha > 0) & (alpha < 255))
                    )
                    out.GetRasterBand(4).WriteArray(alpha, x, y)
            provenance["validity_counts"] = counts
            out.FlushCache()
            out = None
            encoding_source = temp_path
        else:
            encoding_source = str(source)
        result = gdal.Translate(
            str(output), encoding_source, format="COG", creationOptions=options
        )
        if result is None:
            raise RuntimeError("COG conversion failed")
        result = None
        info = inspect(output)
        if info["size"] != [src.RasterXSize, src.RasterYSize] or len(info["bands"]) != (
            4 if rgb else src.RasterCount
        ):
            raise RuntimeError("COG conversion changed dimensions or lost bands")
        # Verify actual file tags rather than publishing assumptions from the source.
        if info.get("geoTransform") != inspect(source).get("geoTransform"):
            raise RuntimeError("COG conversion changed the geotransform")
        output_ds = gdal.Open(str(output))
        source_srs, output_srs = src.GetSpatialRef(), output_ds.GetSpatialRef()
        if bool(source_srs) != bool(output_srs) or (
            source_srs and not source_srs.IsSame(output_srs)
        ):
            raise RuntimeError("COG conversion changed the coordinate reference system")
        output_ds = None
        logger.info(
            "COG conversion finished in %.2fs; output=%s bytes",
            time.monotonic() - started,
            os.stat(output).st_size,
        )
        return info, _json_value(provenance)
    finally:
        gdal.SetCacheMax(previous_cache)
        out = None
        src = None
        if temp_path:
            for path in (temp_path, temp_path + ".aux.xml", temp_path + ".msk"):
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
