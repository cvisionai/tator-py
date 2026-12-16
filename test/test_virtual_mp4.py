"""Run the SDK's video tests against original-backed streaming renditions.

Use the normal project, video type and clients. Only the video fixtures here
opt in, so the original suites still cover conventional transcodes.
"""
from email import policy
from email.parser import BytesParser
from functools import lru_cache
from io import BytesIO
import json
from pathlib import Path
import subprocess
import time
from urllib.parse import urlsplit
from uuid import uuid4

from PIL import Image, ImageSequence
import pytest
import requests
import tator
from tator.util._upload_file import _upload_file

# Collect the SDK's assertions a second time with our module-local fixtures.
from .examples.test_download_media import test_download_media
from .examples.test_video_clips import test_video_clips
from .examples.test_video_frames import test_video_frames
from .test_clone_media import (
    test_clone_multi,
    test_clone_multi_util_different_host,
    test_clone_multi_util_same_host,
    test_clone_videos,
    test_clone_videos_util_different_host,
    test_clone_videos_util_same_host,
)
from .test_download_media import test_download_video
from .test_extract import test_extract
from .test_get_clip import test_get_clip
from .test_getframe import test_get_frame
from .test_import_media import wait_for_transcode
from .test_localization_graphic import test_localization_graphic_video
from .test_media import test_get_audio, test_get_by_id, test_get_file
from .test_multi import test_make_multi_stream, test_missing_gif
from .test_state_graphic import test_state_graphic
from .test_stategraphic import test_stategraphic
from .test_util_media_manipulation import test_media_manipulation
from .test_util_media_util import test_get_animation, test_get_tile_image
from .test_util_media_util import test_get_clip as test_sdk_clip


def _source(path, codec, height=360, count=97):
    # Eight vertical bars store the presentation frame in the pixels. A
    # plausible timestamp or a neighboring frame can't satisfy the assertions.
    frames = b"".join(
        bytes(235 if n & (1 << bit) else 16 for bit in range(8)) * 8
        for n in range(count)
    )
    options = {
        "h264": ["libx264", "-preset", "veryfast", "-bf", "3", "-sc_threshold", "0"],
        "hevc": ["libx265", "-preset", "veryfast", "-x265-params",
                 "pools=2:scenecut=0:open-gop=1:log-level=error"],
        "av1": ["libsvtav1", "-preset", "7", "-crf", "24", "-svtav1-params", "lp=2"],
        "ffv1": ["ffv1", "-level", "3"],
        "ffvhuff": ["ffvhuff"],
    }
    # The CI worker uses SVT-AV1. The Azure job runs on an older host
    # FFmpeg with libaom instead. Both must exercise AV1.
    if codec == "av1" and b"libsvtav1" not in subprocess.check_output(
        ["ffmpeg", "-hide_banner", "-encoders"]
    ):
        options["av1"] = ["libaom-av1", "-cpu-used", "8", "-lag-in-frames", "0", "-crf", "24"]
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "rawvideo", "-pix_fmt", "gray",
        "-s", "8x8", "-r", "15", "-i", "pipe:0", "-f", "lavfi", "-i", "sine=duration=4",
        "-vf", f"scale={height * 16 // 9}:{height}:flags=neighbor",
        "-c:v", *options[codec], "-threads", "2", "-g", "25", "-c:a", "aac",
        "-avoid_negative_ts", "disabled",
        "-pix_fmt", "yuv420p10le" if codec == "hevc" else "yuv420p", str(path),
    ], input=frames, check=True)
    return path


def _ingest(api, project, video_type, source, *, virtual=True, media_id=None):
    for _, upload in _upload_file(api, project, str(source)):
        pass
    url = api.get_download_info(project, download_info_spec={"keys": [upload.key]})[0].url
    uid = str(uuid4())
    api.transcode(project, transcode_spec={
        "type": video_type, "name": source.name, "url": url, "size": source.stat().st_size,
        "md5": tator.util.md5sum(str(source)), "media_id": media_id,
        "uid": uid, "gid": str(uuid4()), "section": "Virtual MP4", "prefer_original": True,
    })
    # Wait for this job, not the first media with a matching filename. CI
    # shares the queue with other SDK tests and the frontend workers.
    deadline = time.monotonic() + 900
    while True:
        result = api.get_transcode(uid)
        assert result.spec.prefer_original is True
        # Job status mirrors the Argo phase ("Running", "Succeeded").
        status = result.job.status.lower()
        if status not in ("pending", "running"):
            assert status == "succeeded", (uid, status)
            break
        assert time.monotonic() < deadline, f"Timed out waiting for {uid}"
        time.sleep(2)

    media = api.get_media(result.spec.media_id)
    files = media.media_files
    high, *low = sorted(files.streaming, key=lambda f: -f.resolution[0])
    assert bool(high.get("virtual_mp4")) == virtual
    assert low and all(f.codec == "av1" and not f.get("virtual_mp4") for f in low)
    archive, = files.archival
    assert archive.size == source.stat().st_size
    if virtual:
        assert high.path == archive.path and high.source_size == archive.size
        assert high.index_size > 0 and high.resolution[0] == media.height
    else:
        assert high.codec == "av1" and high.path != archive.path
    signed = api.get_media(media.id, presigned=3600).media_files
    original = requests.get(signed.archival[0].path, timeout=60)
    original.raise_for_status()
    assert original.content == source.read_bytes()
    return media.id


@pytest.fixture(scope="module")
def client(request):
    return tator.get_api(request.config.option.host, request.config.option.token)


@pytest.fixture(scope="module")
def video(client, project, video_type, tmp_path_factory):
    path = tmp_path_factory.mktemp("virtual") / "counter.mp4"
    return _ingest(client, project, video_type, _source(path, "h264", 720, 211))


@pytest.fixture
def video_temp(client, project, video_type, tmp_path):
    # Each extraction or multi test gets an independent second upload.
    return _ingest(client, project, video_type,
                   _source(tmp_path / "extract.mp4", "h264"))


@pytest.fixture(scope="module")
def multi(client, multi_type, video):
    # The session-wide multi belongs to the conventional transcode suite.
    return tator.util.make_multi_stream(
        client, multi_type, [1, 1], "Virtual multi", [video], "Virtual MP4"
    ).id[0]


@pytest.fixture(scope="module")
def count_video(client, project, video_type, count_video, tmp_path_factory):
    # The SDK's local MediaUtil checks read printed frame numbers with OCR.
    stock = client.get_media(count_video, presigned=3600).media_files.streaming[0]
    response = requests.get(stock.path, timeout=60)
    response.raise_for_status()
    path = tmp_path_factory.mktemp("count") / "count.mp4"
    path.write_bytes(response.content)
    return _ingest(client, project, video_type, path)


def test_default_ladder_only_replaces_full_resolution(client, video_type, video):
    media_type = client.get_media_type(video_type)
    assert media_type.streaming_profile is not None
    assert media_type.streaming_config_override is None
    streams = client.get_media(video).media_files.streaming
    assert sorted((tuple(f.resolution), f.codec, bool(f.get("virtual_mp4"))) for f in streams) == [
        ((144, 256), "av1", False),
        ((360, 640), "av1", False),
        ((720, 1280), "h264", True),
    ]


def test_ffv1_original(client, project, video_type, tmp_path):
    _ingest(client, project, video_type, _source(tmp_path / "lossless.mkv", "ffv1"))


def test_unsupported_source_uses_normal_transcode(client, project, video_type, tmp_path):
    _ingest(client, project, video_type,
            _source(tmp_path / "unindexable.mkv", "ffvhuff"), virtual=False)


@pytest.mark.parametrize("height,codec,name", [(360, "h264", "repeat.mp4"), (432, "hevc", "repeat.mkv")],
                         ids=["profile-height", "between-heights"])
def test_virtual_reimport(client, project, video_type, tmp_path, height, codec, name):
    """Repeat an SDK import into the same ID, including a missing proxy."""
    path = _source(tmp_path / name, codec, height)
    md5 = tator.util.md5sum(str(path))
    media_id, = client.create_media_list(project, [{
        "type": video_type, "name": path.name, "md5": md5, "section": "Virtual MP4",
    }]).id
    assert _ingest(client, project, video_type, path, media_id=media_id) == media_id
    before = client.get_media(media_id)

    def reimport():
        archive, = client.get_media(media_id, presigned=3600).media_files.archival
        job = tator.util.import_media(client, video_type, archive.path, media_id=media_id,
                                      fname=path.name, md5=md5, size=path.stat().st_size)
        wait_for_transcode(client, job.id)
        after = client.get_media(media_id)
        assert (after.height, after.width, after.fps, after.num_frames) == (
            before.height, before.width, before.fps, before.num_frames,
        )
        return after.media_files

    assert reimport().to_dict() == before.media_files.to_dict()
    # A virtual original satisfies the full-size slot even when the profile
    # specifies AV1. It should not suppress a missing lower resolution.
    streams = before.media_files.streaming
    index, = (i for i, s in enumerate(streams) if s.resolution[0] == 144)
    client.delete_video_file(media_id, role="streaming", index=index)
    restored = reimport()
    assert sorted(s.resolution[0] for s in restored.streaming) == sorted(s.resolution[0] for s in streams)
    assert {s.path for s in restored.streaming if s.resolution[0] != 144} == {
        s.path for s in streams if s.resolution[0] != 144
    }
    files = client.get_media(media_id, presigned=3600).media_files
    proxy, = (s for s in files.streaming if s.resolution[0] == 144)
    assert proxy.codec == "av1" and not proxy.get("virtual_mp4")
    response = requests.get(proxy.path, timeout=60)
    response.raise_for_status()
    output = tmp_path / "restored.mp4"
    output.write_bytes(response.content)
    assert _movie(output) == list(range(before.num_frames))


@pytest.mark.parametrize("transfer", [False, True], ids=["same-host", "cross-host"])
def test_virtual_clone_roundtrip(request, client, project, video_type, video, transfer):
    # As in the SDK clone tests, a second client exercises cross-host transfer.
    dest = tator.get_api(request.config.option.host, request.config.option.token) if transfer else client
    result, = tator.util.clone_media_list(
        client, {"project": project, "media_id": [video]}, project, {}, video_type,
        "Virtual copies", dest,
    )
    clone_id = result[3][video]
    try:
        files = dest.get_media(clone_id).media_files
        original, = files.archival
        stream, = (f for f in files.streaming if f.get("virtual_mp4"))
        assert stream.path == original.path
        assert (stream.path != client.get_media(video).media_files.archival[0].path) == transfer
        response = _graphic(request, f"GetFrame/{clone_id}", "image/png", frames=199)
        _tile(response.content, [199], (1280, 720))
    finally:
        dest.delete_media(clone_id)
    response = _graphic(request, f"GetFrame/{video}", "image/png", frames=199)
    _tile(response.content, [199], (1280, 720))


@pytest.fixture(scope="module", params=["h264", "hevc", "av1"])
def counter(request, client, project, video_type, tmp_path_factory):
    # The standard SDK tests leave some annotations behind. Keep the media
    # for frame-range filters independent of test order and worker grouping.
    name = "main10.mkv" if request.param == "hevc" else f"{request.param}.mp4"
    path = tmp_path_factory.mktemp("counter") / name
    _source(path, request.param)
    assert _movie(path) == list(range(97)), "Frame markers changed during fixture encoding"
    media_id = _ingest(client, project, video_type, path)
    media = client.get_media(media_id, presigned=3600)
    high, = (f for f in media.media_files.streaming if f.get("virtual_mp4"))
    assert high.codec == request.param
    assert urlsplit(high.path).path == "/rest/VirtualMP4"
    assert media.num_frames == 97
    if request.param == "hevc":
        # The last pictures before each CRA require bytes in the next fragment.
        index = requests.get(high.segment_info, timeout=30).json()
        assert any(s.get("trailing_samples") for s in index["segments"])
    return media


def _graphic(request, endpoint, accept, **params):
    options = request.config.option
    response = requests.get(
        f"{options.host}/rest/{endpoint}", params=params, timeout=90,
        headers={"Authorization": f"Token {options.token}", "Accept": accept},
    )
    response.raise_for_status()
    assert response.headers["Content-Type"].split(";")[0] == accept
    return response


def _marker(image):
    row = image.convert("L").resize((8, 1), Image.Resampling.NEAREST)
    return sum((row.getpixel((i, 0)) > 128) << i for i in range(8))


def _tile(data, frames, size):
    with Image.open(BytesIO(data)) as image:
        w, h = size
        assert image.size == (w * len(frames), h)
        assert [_marker(image.crop((i * w, 0, (i + 1) * w, h)))
                for i in range(len(frames))] == frames


def _animation(data, frames):
    with Image.open(BytesIO(data)) as image:
        assert image.format == "GIF"
        assert [_marker(f) for f in ImageSequence.Iterator(image)] == frames


@lru_cache(maxsize=1)
def _passthrough_args():
    # Count every decoded frame on both the worker and the older Azure test host.
    help_text = subprocess.check_output(
        ["ffmpeg", "-hide_banner", "-h", "full"], stderr=subprocess.STDOUT
    )
    if b"-fps_mode" in help_text:
        return "-fps_mode", "passthrough"
    return "-vsync", "0"


def _movie(path):
    pixels = subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:v:0",
        "-vf", "scale=8:1:flags=neighbor", "-pix_fmt", "gray", *_passthrough_args(),
        "-f", "rawvideo", "-",
    ])
    assert pixels and len(pixels) % 8 == 0
    return [_marker(Image.frombytes("L", (8, 1), pixels[i:i + 8]))
            for i in range(0, len(pixels), 8)]


def test_virtual_sdk_clip(counter, tmp_path):
    util = tator.util.MediaUtil(str(tmp_path))
    util.load_from_media_object(counter)
    path, segments = util.get_clip([(21, 24), (92, 96)])
    expected = [s["frame_start"] + i for s in segments for i in range(s["num_frames"])]
    assert set(range(21, 25)) <= set(expected) and expected[-5:] == list(range(92, 97))
    assert 60 not in expected
    assert _movie(path) == expected


def test_virtual_sdk_graphics(counter, tmp_path):
    util = tator.util.MediaUtil(str(tmp_path))
    util.load_from_media_object(counter)
    frames = [96, 25, 24, 0, 50, 49]
    path = util.get_tile_image(frames, tile_size="6x1", force_scale=(160, 90))
    _tile(Path(path).read_bytes(), frames, (160, 90))
    assert _movie(util.get_animation(frames, fps=4, force_scale=(160, 90))) == frames
    gif = util.get_animation(frames, fps=4, render_format="gif", force_scale=(160, 90))
    _animation(Path(gif).read_bytes(), frames)


class TestVirtualGraphics:
    """Run these endpoint checks against both the default and Azure buckets."""

    def test_virtual_stream_download(self, request, client, counter, tmp_path):
        raw = client.get_media(counter.id)
        path = tmp_path / "stream.mp4"
        for _ in tator.download_media(client, raw, str(path), media_type="streaming"):
            pass
        assert _movie(path) == list(range(counter.num_frames))
        stream = path.read_bytes()

        row, = client.get_media_list(counter.project, media_id=[counter.id], presigned=3600)
        child, = client.get_media_list_by_id(counter.project, {"ids": [counter.id], "presigned": 3600})
        for media in (counter, row, child):
            high, = (f for f in media.media_files.streaming if f.get("virtual_mp4"))
            assert high.size == len(stream)
            assert urlsplit(high.path).path == "/rest/VirtualMP4"
            index = requests.get(high.segment_info, timeout=30).json()
            # Cross from generated MP4 headers into stored video samples.
            boundary = index["segments"][3]["offset"] + 8
            start, end = boundary - 15, boundary + 16
            part = requests.get(high.path, headers={"Range": f"bytes={start}-{end}"}, timeout=30)
            assert part.status_code == 206
            assert part.headers["Content-Range"] == f"bytes {start}-{end}/{len(stream)}"
            assert part.content == stream[start:end + 1]

        renewed = client.get_media(counter.id, presigned=7200, no_cache=True)
        fresh, = (f for f in renewed.media_files.streaming if f.get("virtual_mp4"))
        assert fresh.path != high.path
        head = requests.head(fresh.path, timeout=30)
        assert head.status_code == 200 and head.headers["Accept-Ranges"] == "bytes"
        assert int(head.headers["Content-Length"]) == len(stream)
        tail = requests.get(fresh.path, headers={"Range": "bytes=-32"}, timeout=30)
        assert tail.status_code == 206 and tail.content == stream[-32:]
        invalid = requests.get(fresh.path, headers={"Range": f"bytes={len(stream)}-"}, timeout=30)
        assert invalid.status_code == 416
        assert invalid.headers["Content-Range"] == f"bytes */{len(stream)}"

        options = request.config.option
        link = requests.get(
            f"{options.host}/rest/Permalink/{counter.id}",
            params={"element": "streaming", "quality": counter.height},
            headers={"Authorization": f"Token {options.token}"}, timeout=30,
            allow_redirects=False,
        )
        assert link.status_code == 301
        assert urlsplit(link.headers["Location"]).path == "/rest/VirtualMP4"
        assert requests.get(link.headers["Location"], timeout=60).content == stream

    @pytest.mark.parametrize("proxy,reencode", [(False, 0), (False, 1), (True, 0)],
                             ids=["copy", "h264", "proxy"])
    def test_virtual_clip(self, client, counter, tmp_path, proxy, reencode):
        # GetClip includes the full fragments needed to decode each range. The
        # first range ends immediately before a keyframe and the second skips a GOP.
        height = 144 if proxy else counter.height
        clip = client.get_clip(counter.id, frame_ranges=["49:49"] if proxy else ["21:24", "92:96"],
                               quality=height, reencode=reencode)
        path = tmp_path / "clip.mp4"
        try:
            for _ in tator.util.download_temporary_file(client, clip.file, str(path)):
                pass
            assert len(clip.segment_start_frames) == len(clip.segment_end_frames)
            expected = [n for start, end in zip(clip.segment_start_frames, clip.segment_end_frames)
                        for n in range(start, end + 1)]
            assert expected == sorted(set(expected))
            if proxy:
                assert 49 in expected
            else:
                assert set(range(21, 25)) <= set(expected) and expected[-5:] == list(range(92, 97))
                assert 60 not in expected
            assert _movie(path) == expected
            probe = subprocess.check_output([
                "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                "stream=codec_name,height", "-of", "json", str(path),
            ])
            stream = json.loads(probe)["streams"][0]
            source, = (f for f in counter.media_files.streaming if f.resolution[0] == height)
            assert stream["height"] == height
            assert stream["codec_name"] == ("h264" if reencode else source.codec)
        finally:
            client.delete_temporary_file(clip.file.id)

    def test_virtual_frames(self, request, counter):
        endpoint = f"GetFrame/{counter.id}"
        # Probe a cold seek and a much smaller encoded proxy. Both must have
        # the exact same presentation timeline, even with reordered pictures.
        for height in (counter.height, 144):
            result = _graphic(request, endpoint, "image/png", frames=49, quality=height)
            _tile(result.content, [49], (height * 16 // 9, height))
        result = _graphic(request, endpoint, "image/jpeg", frames=24, roi="1:0.5:0:0.25",
                          force_scale="256x96")
        _tile(result.content, [24], (256, 96))
        frames = [counter.num_frames - 1, 25, 24, 0, 50, 49]
        params = {"frames": ",".join(map(str, frames)), "force_scale": "160x90"}
        result = _graphic(request, endpoint, "image/png", tile="6x1", **params)
        _tile(result.content, frames, (160, 90))
        _animation(_graphic(request, endpoint, "image/gif", animate=4, **params).content, frames)

    @pytest.fixture
    def track(self, client, project, counter, box_type, track_type):
        frames = [50, 0, 25, 49, 24, counter.num_frames - 1]
        ids = client.create_localization_list(project, [
            {"type": box_type, "media_id": counter.id, "frame": frame,
             "x": 0, "y": .25, "width": 1, "height": .5} for frame in frames
        ]).id
        state = client.create_state_list(project, body={
            "type": track_type, "media_ids": [counter.id], "localization_ids": ids,
        }).id[0]
        try:
            yield state, dict(zip(ids, frames))
        finally:
            client.delete_state(state)
            for loc_id in ids:
                client.delete_localization(loc_id)

    def test_virtual_localizations(self, request, counter, track, box_type):
        _, boxes = track
        for loc_id, frame in boxes.items():
            crop = _graphic(request, f"LocalizationGraphic/{loc_id}", "image/png",
                            use_default_margins="false", force_scale="160x90")
            _tile(crop.content, [frame], (160, 90))

        # A full-width, half-height box is 640x180, or 640x200 with
        # explicit vertical margins. max_height must preserve that aspect.
        loc_id = next(i for i, frame in boxes.items() if frame == 49)
        for defaults, width in (("true", 320), ("false", 288)):
            crop = _graphic(request, f"LocalizationGraphic/{loc_id}", "image/jpeg",
                            use_default_margins=defaults, margin_y=10, max_height=90)
            _tile(crop.content, [49], (width, 90))

        dimensions = {"force_scale": "160x90", "use_default_margins": "false"}
        # Mirror the golden graphics suite's filters. Check the localization
        # ID and decoded frame of each part, including non-contiguous frames.
        for filters, frames, options in (
            ({"ids": ",".join(map(str, boxes))}, boxes.values(), dimensions),
            ({"frame_start": 24, "frame_end": 49}, [24, 25, 49], dimensions),
            ({"frames": "0,49,96"}, [0, 49, 96], {"use_default_margins": "true", "max_height": 90}),
            ({"type": box_type, "limit": 3}, [0, 24, 25],
             {**dimensions, "margin_x": 5, "margin_y": 20}),
        ):
            batch = _graphic(request, f"LocalizationGraphics/{counter.id}", "multipart/mixed",
                             **options, **filters)
            assert batch.headers["X-Error-Count"] == "0"
            data = f'Content-Type: {batch.headers["Content-Type"]}\r\n\r\n'.encode() + batch.content
            parts = list(BytesParser(policy=policy.default).parsebytes(data).iter_parts())
            expected = {i: n for i, n in boxes.items() if n in frames}
            assert len(parts) == int(batch.headers["X-Localization-Count"]) == len(expected)
            assert {int(p["X-Localization-Id"]) for p in parts} == set(expected)
            for part in parts:
                assert not part.get("X-Error")
                loc_id = int(part["X-Localization-Id"])
                with Image.open(BytesIO(part.get_payload(decode=True))) as crop:
                    assert _marker(crop) == expected[loc_id]
                    if "max_height" in options:
                        assert crop.height == options["max_height"]
                    else:
                        assert crop.size == (160, 90)

    def test_virtual_state_graphics(self, request, track):
        state, boxes = track
        endpoint = f"StateGraphic/{state}"
        ordered = sorted(boxes.values())
        tile = _graphic(request, endpoint, "image/jpeg", mode="tile", force_scale="160x90",
                        offset=1, length=4)
        _tile(tile.content, ordered[1:5], (160, 90))
        gif = _graphic(request, endpoint, "image/gif", mode="animate", fps=4, force_scale="160x90")
        _animation(gif.content, ordered)
        with Image.open(BytesIO(gif.content)) as image:
            assert image.info["duration"] == 250

    def test_virtual_graphics_require_access(self, request, counter, track):
        state, boxes = track
        for path in (f"GetFrame/{counter.id}?frames=24", f"LocalizationGraphic/{next(iter(boxes))}",
                     f"LocalizationGraphics/{counter.id}", f"StateGraphic/{state}",
                     f"GetClip/{counter.id}?frame_ranges=21:24"):
            response = requests.get(f"{request.config.option.host}/rest/{path}", timeout=30,
                                    allow_redirects=False)
            assert response.status_code in (401, 403, 404), path
