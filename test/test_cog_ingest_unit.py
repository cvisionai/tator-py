"""Offline GDAL tests. Run with unittest; no cloud/project fixtures needed."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    from osgeo import gdal, osr
except ModuleNotFoundError as exc:
    if exc.name != "osgeo":
        raise
    raise unittest.SkipTest("COG ingest tests require GDAL Python bindings (osgeo)") from exc

import numpy as np
from tator.transcode import cog, tiff


class CogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def source(
        self,
        name="source",
        colors=(gdal.GCI_RedBand, gdal.GCI_GreenBand, gdal.GCI_BlueBand),
        dtype=gdal.GDT_Byte,
        nodata=None,
        size=64,
        epsg=4326,
    ):
        path = self.root / f"{name}.tif"
        ds = gdal.GetDriverByName("GTiff").Create(
            str(path), size, size, len(colors), dtype, options=["TILED=YES"]
        )
        if epsg:
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(epsg)
            ds.SetProjection(srs.ExportToWkt())
            ds.SetGeoTransform(
                (-77, 0.001, 0, 39, 0, -0.001)
                if epsg == 4326
                else (500000, 1, 0, 4500000, 0, -1)
            )
        for i, color in enumerate(colors, 1):
            b = ds.GetRasterBand(i)
            b.SetColorInterpretation(color)
            b.WriteArray(
                np.full(
                    (size, size),
                    i * 20,
                    dtype=np.uint8 if dtype == gdal.GDT_Byte else np.float32,
                )
            )
            if nodata is not None:
                b.SetNoDataValue(nodata)
        ds = None
        return path

    def convert(self, src, name="out"):
        path = self.root / f"{name}.tif"
        info, provenance = cog.convert(src, path)
        return gdal.Open(str(path)), info, provenance

    def test_nodata_is_unified_before_webp_and_overviews(self):
        src = self.source(nodata=0, size=1024)
        ds = gdal.Open(str(src), gdal.GA_Update)
        for i in range(1, 4):
            data = ds.GetRasterBand(i).ReadAsArray()
            data[:, :64] = 0
            if i == 1:
                data[200:250, 200:250] = 0
            ds.GetRasterBand(i).WriteArray(data)
        ds = None
        out, info, provenance = self.convert(src)
        alpha = out.GetRasterBand(4).ReadAsArray()
        self.assertTrue(np.all(alpha[:, :64] == 0))
        self.assertEqual(
            alpha[220, 220], 255, "a zero red channel with valid G/B remains visible"
        )
        self.assertGreater(out.GetRasterBand(4).GetOverviewCount(), 0)
        overview = out.GetRasterBand(4).GetOverview(0).ReadAsArray()
        self.assertTrue(np.all(overview[:, :30] == 0))
        self.assertEqual(provenance["validity"], "declared_nodata")
        self.assertEqual(info["bands"][3]["colorInterpretation"], "Alpha")
        self.assertFalse(list(self.root.glob("*.rgba.tif")))

    def test_valid_black_is_not_inferred_missing(self):
        src = self.source()
        ds = gdal.Open(str(src), gdal.GA_Update)
        for i in range(1, 4):
            ds.GetRasterBand(i).Fill(0)
        ds = None
        out, _, provenance = self.convert(src)
        self.assertTrue(np.all(out.GetRasterBand(4).ReadAsArray() == 255))
        self.assertEqual(provenance["validity"], "all_valid")

    def test_explicit_mask_and_partial_alpha_survive(self):
        src = self.source()
        ds = gdal.Open(str(src), gdal.GA_Update)
        ds.CreateMaskBand(gdal.GMF_PER_DATASET)
        mask = np.full((64, 64), 255, dtype=np.uint8)
        mask[:16] = 0
        ds.GetRasterBand(1).GetMaskBand().WriteArray(mask)
        ds = None
        out, _, provenance = self.convert(src)
        self.assertTrue(np.array_equal(out.GetRasterBand(4).ReadAsArray(), mask))
        self.assertEqual(provenance["validity"], "explicit_mask")
        src2 = self.source("rgba", colors=(3, 4, 5, 6))
        ds = gdal.Open(str(src2), gdal.GA_Update)
        ds.GetRasterBand(4).Fill(127)
        ds = None
        out2, _, p2 = self.convert(src2, "out2")
        self.assertTrue(np.all(out2.GetRasterBand(4).ReadAsArray() == 127))
        self.assertEqual(p2["validity"], "existing_alpha")

    def test_undefined_fourth_and_scientific_bands_stay_lossless(self):
        src = self.source(colors=(3, 4, 5, 0), nodata=0)
        out, info, provenance = self.convert(src)
        self.assertEqual(
            info["imageStructure"]
            if "imageStructure" in info
            else info["metadata"]["IMAGE_STRUCTURE"]["COMPRESSION"],
            "ZSTD",
        )
        self.assertEqual(out.RasterCount, 4)
        self.assertEqual(
            out.GetRasterBand(4).GetColorInterpretation(), gdal.GCI_Undefined
        )
        self.assertTrue(np.all(out.GetRasterBand(4).ReadAsArray() == 80))
        scalar = self.source(
            "scalar",
            colors=(gdal.GCI_GrayIndex,),
            dtype=gdal.GDT_Float32,
            nodata=float("nan"),
        )
        _, info2, p2 = self.convert(scalar, "scalar_out")
        summary = cog.metadata(info2, p2)
        self.assertEqual(summary["bands"][0]["noDataValue"], "NaN")
        json.dumps(summary, allow_nan=False)

    def test_metadata_crs_native_axes_and_no_private_paths(self):
        for epsg in (4326, 32618, None):
            src = self.source(str(epsg), epsg=epsg)
            out, info, provenance = self.convert(src, f"out{epsg}")
            summary = cog.metadata(info, provenance)
            self.assertIn("geoTransform", summary)
            self.assertIn("cornerCoordinates", summary)
            self.assertNotIn("files", summary)
            self.assertNotIn(str(self.root), json.dumps(summary))
            if epsg:
                self.assertEqual(
                    summary["coordinateSystem"]["authority"]["code"], str(epsg)
                )
                self.assertIn("dataAxisToSRSAxisMapping", summary["coordinateSystem"])
            else:
                self.assertNotIn("coordinateSystem", summary)

    def test_rotated_transform_is_preserved(self):
        src = self.source()
        ds = gdal.Open(str(src), gdal.GA_Update)
        ds.SetGeoTransform((-77, 0.001, 0.0002, 39, 0.0001, -0.001))
        ds = None
        _, info, _ = self.convert(src)
        self.assertEqual(info["geoTransform"], [-77, 0.001, 0.0002, 39, 0.0001, -0.001])

    def test_schema_preflight_and_lost_attachment_retry(self):
        src = self.source()
        api = FakeAPI()
        args = SimpleNamespace(
            host="fixture", token="not-a-token", project=230, bucket_id=None
        )
        paths = {
            "transcoded": str(self.root / "transcoded"),
            "thumbnail": str(self.root / "thumbnail.png"),
        }

        def upload(_api, project, path, **kw):
            yield 100, SimpleNamespace(key="org/230/100/" + kw["filename"])

        with (
            patch.object(tiff, "get_api", return_value=api),
            patch.object(tiff, "_upload_file", side_effect=upload),
        ):
            api.fail_attachment = True
            with self.assertRaisesRegex(RuntimeError, "lost response"):
                tiff.tiff_transcode_logic(args, str(src), paths, 100)
            self.assertEqual(
                api.attributes["GDALInfo"]["ingest"]["status"], "processing"
            )
            self.assertEqual(api.events[0], "metadata")
            tiff.tiff_transcode_logic(args, str(src), paths, 100)
            self.assertEqual(len(api.files["thumbnail"]), 1)
            self.assertEqual(len(api.files["image"]), 1)
            self.assertEqual(api.attributes["Other"], "untouched")
            self.assertEqual(api.attributes["GDALInfo"]["ingest"]["status"], "complete")
            with patch.object(
                tiff,
                "convert",
                side_effect=AssertionError("must reconcile completed ingest"),
            ):
                tiff.tiff_transcode_logic(args, str(src), paths, 100)
        api = FakeAPI()
        api.attribute_types = []
        with (
            patch.object(
                api,
                "create_attribute_type",
                side_effect=PermissionError("schema denied"),
            ),
            patch.object(tiff, "get_api", return_value=api),
            patch.object(tiff, "convert") as conversion,
        ):
            with self.assertRaises(PermissionError):
                tiff.tiff_transcode_logic(args, str(src), paths, 100)
            conversion.assert_not_called()

    def test_publication_failures_and_retries_do_not_duplicate(self):
        src = self.source()
        args = SimpleNamespace(
            host="fixture", token="not-a-token", project=230, bucket_id=None
        )
        paths = {
            "transcoded": str(self.root / "transcoded"),
            "thumbnail": str(self.root / "thumb.png"),
        }

        def upload(_api, project, path, **kw):
            yield 100, SimpleNamespace(key="org/230/100/" + kw["filename"])

        for phase in ("inspect", "metadata", "upload", "final"):
            api = FakeAPI()
            original_update = api.update_media
            failed = [False]

            def update(media_id, media_update):
                status = (
                    media_update.get("attributes", {})
                    .get("GDALInfo", {})
                    .get("ingest", {})
                    .get("status")
                )
                if not failed[0] and (
                    (phase == "metadata" and status == "processing")
                    or (phase == "final" and status == "complete")
                ):
                    failed[0] = True
                    raise RuntimeError("fixture " + phase + " failure")
                return original_update(media_id, media_update)

            with (
                patch.object(tiff, "get_api", return_value=api),
                patch.object(
                    tiff,
                    "_upload_file",
                    side_effect=RuntimeError("upload failure")
                    if phase == "upload"
                    else upload,
                ),
                patch.object(api, "update_media", side_effect=update),
            ):
                if phase == "inspect":
                    with patch.object(
                        tiff, "convert", side_effect=RuntimeError("inspection failure")
                    ):
                        with self.assertRaises(RuntimeError):
                            tiff.tiff_transcode_logic(args, str(src), paths, 100)
                else:
                    with self.assertRaises(RuntimeError):
                        tiff.tiff_transcode_logic(args, str(src), paths, 100)
            if phase in ("inspect", "metadata", "upload"):
                self.assertFalse(api.files["image"])
            else:
                self.assertEqual(
                    api.attributes["GDALInfo"]["ingest"]["status"], "processing"
                )
                with (
                    patch.object(tiff, "get_api", return_value=api),
                    patch.object(tiff, "_upload_file", side_effect=upload),
                ):
                    tiff.tiff_transcode_logic(args, str(src), paths, 100)
                self.assertEqual(len(api.files["image"]), 1)
                self.assertEqual(len(api.files["thumbnail"]), 1)
                self.assertEqual(
                    api.attributes["GDALInfo"]["ingest"]["status"], "complete"
                )

    def test_schema_concurrent_addition_and_wrong_type(self):
        api = FakeAPI()
        api.attribute_types = [{"name": "GDALInfo", "dtype": "string"}]
        with self.assertRaisesRegex(ValueError, "blob"):
            tiff.ensure_gdal_attribute(api, 752)
        api.attribute_types = []

        def concurrent(*_):
            api.attribute_types = [{"name": "GDALInfo", "dtype": "blob"}]
            raise RuntimeError("a concurrent creator won")

        with patch.object(api, "create_attribute_type", side_effect=concurrent):
            tiff.ensure_gdal_attribute(api, 752)

    def test_metadata_repair_is_dry_by_default_and_never_fabricates_validity(self):
        from tator.transcode.repair_cog_metadata import repair

        source = self.source(epsg=32618)
        api = FakeAPI()
        media = SimpleNamespace(
            project=230,
            type=752,
            attributes={"Other": "untouched"},
            media_files={
                "image": [
                    {"mime": "image/tiff", "path": "https://storage.invalid/signed.tif"}
                ]
            },
        )
        with (
            patch.object(api, "get_media", return_value=media),
            patch(
                "tator.transcode.repair_cog_metadata.inspect",
                return_value=cog.inspect(source),
            ),
        ):
            result = repair(api, 230, 100)
            self.assertFalse(result["applied"])
            self.assertEqual(api.events, [])
            self.assertEqual(
                result["GDALInfo"]["coordinateSystem"]["authority"]["code"], "32618"
            )
            self.assertNotIn("status", result["GDALInfo"]["ingest"])
            repair(api, 230, 100, True)
            self.assertEqual(api.attributes["Other"], "untouched")
            self.assertEqual(api.events, ["metadata"])
            with self.assertRaisesRegex(ValueError, "project"):
                repair(api, 186, 100, True)

    def test_multipart_completion_uses_schema_independent_body(self):
        import importlib

        upload = importlib.import_module("tator.util._upload_file")
        path = self.root / "multipart.bin"
        path.write_bytes(b"123456789012345")
        bodies = []

        def complete(project, body):
            self.assertEqual(project, 230)
            bodies.append(body)
            return SimpleNamespace(message="ok")

        api = SimpleNamespace(
            get_upload_info=lambda *a, **kw: SimpleNamespace(
                urls=["https://storage.invalid/part"] * 3,
                key="org/230/100/file",
                upload_id="fixture",
            ),
            complete_upload=complete,
        )
        with (
            patch.object(
                upload.requests,
                "put",
                return_value=SimpleNamespace(
                    status_code=200, headers={"ETag": "fixture"}
                ),
            ),
            patch.object(
                upload.tator, "models", SimpleNamespace(MessageResponse=SimpleNamespace)
            ),
        ):
            results = list(
                upload._upload_file(api, 230, str(path), chunk_size=5, max_workers=2)
            )
        self.assertEqual(results[-1][0], 100)
        self.assertEqual([p["PartNumber"] for p in bodies[0]["parts"]], [1, 2, 3])

    def test_tiff_cli_cleanup_handles_missing_gif_and_completed_retry(self):
        from tator.transcode.__main__ import transcode_single

        src = self.source()
        api = FakeAPI()
        args = SimpleNamespace(
            url=None,
            name=None,
            uid="fixture",
            media_id=100,
            cleanup=True,
            email_spec=None,
            host="fixture",
            token="not-a-token",
            project=230,
            bucket_id=None,
        )

        def upload(_api, project, path, **kw):
            yield 100, SimpleNamespace(key="org/230/100/" + kw["filename"])

        with (
            patch.object(tiff, "get_api", return_value=api),
            patch.object(tiff, "_upload_file", side_effect=upload),
        ):
            transcode_single(str(src), args, "fixture-group")
            transcode_single(str(src), args, "fixture-group")
        self.assertEqual(api.attributes["GDALInfo"]["ingest"]["status"], "complete")
        self.assertEqual(len(api.files["image"]), 1)
        self.assertFalse((self.root / "source_transcoded").exists())


class FakeAPI:
    def __init__(self):
        self.attribute_types = [{"name": "GDALInfo", "dtype": "blob"}]
        self.attributes = {"Other": "untouched"}
        self.files = {"thumbnail": [], "image": []}
        self.events = []
        self.fail_attachment = False

    def get_media(self, _):
        return SimpleNamespace(
            type=752,
            attributes=copy.deepcopy(self.attributes),
            media_files=copy.deepcopy(self.files),
        )

    def get_media_type(self, _):
        return SimpleNamespace(attribute_types=self.attribute_types, extended_info={})

    def create_attribute_type(self, *args):
        raise AssertionError("existing attribute must not be recreated")

    def update_media(self, _, media_update):
        self.events.append("metadata")
        self.attributes.update(copy.deepcopy(media_update.get("attributes", {})))

    def create_image_file(self, _, image_definition, role, **kwargs):
        self.events.append(role)
        self.files[role].append(image_definition)
        if self.fail_attachment:
            self.fail_attachment = False
            raise RuntimeError("lost response")


if __name__ == "__main__":
    unittest.main()
