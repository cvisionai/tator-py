#!/usr/bin/env python

import subprocess
import json
import logging
import os

import tator
from ..util.get_api import get_api
from ..util.get_parser import get_parser
from .transcode import find_best_encoder, get_length_info, get_display_dimensions
from .encoder_args import parse_streaming_config

STREAMING_RESOLUTIONS=[144, 360, 480, 720, 1080]

logger = logging.getLogger(__name__)

def parse_args():
    parser = get_parser()
    parser.add_argument('path', help='Path to original file.')
    parser.add_argument('--project', type=int, help='Unique integer identifying a project. This is '
                                                    'only needed if media_type is -1.')
    parser.add_argument('--media_type', type=int, help='Unique integer identifying a media type.')
    parser.add_argument('--group_to', type=int, default=480,
                         help='Vertical resolutions below this will be transcoded with '
                              'multi-headed ffmpeg.')
    parser.add_argument('--output', help='Path to output json file.')
    parser.add_argument('--media-id', type=int, help="Existing media ID, if applicable", default=-1)
    return parser.parse_args()

def _get_video_info(path):
    slow_cmd = [
        "ffprobe",
        "-v","error",
        "-show_entries", "stream:format=duration",
        "-print_format", "json",
        "-count_frames",
        "-skip_frame", "nokey",
        path,
    ]
    # The magic to reliably getting duration appears to be
    # the 'format=duration'. Out of an abundance of caution
    # we will leave the slow command in there in the event duration
    # slips by this faster method.
    fast_cmd = [
        "ffprobe",
        "-v","error",
        "-show_entries", "stream:format=duration",
        "-print_format", "json",
        path,
    ]
    output = subprocess.run(fast_cmd, stdout=subprocess.PIPE, check=True).stdout
    video_info = json.loads(output)
    if video_info['streams'][0].get('duration', None) is None:
        logger.info("NOTICE: Duration was null have to resort to slow method.")
        output = subprocess.run(slow_cmd, stdout=subprocess.PIPE, check=True).stdout
        video_info = json.loads(output)
    stream_indices = []
    audio=False
    for idx, stream in enumerate(video_info["streams"]):
        if stream["codec_type"] == "video":
            stream_indices.append(idx)
        if stream["codec_type"] == "audio":
            logger.info("Found Audio Track")
            audio=True
    stream_idx = stream_indices[0]
    stream = video_info["streams"][stream_idx]
    stream = {**video_info.get("format", {}), **stream}
    fps, num_frames = get_length_info(stream)

    # Frames are autorotated on decode, so use the displayed dimensions
    width, height = get_display_dimensions(stream)
    logger.info(f"Height of video is : {height}")
    return fps, num_frames, width, height, audio

def update_media(host, token, media_type, media_id, path):
    fps, num_frames, width, height, _ = _get_video_info(path)
    # Update the media object.
    api = get_api(host, token)
    response = api.update_media(media_id, media_update={
        'num_frames': num_frames,
        'fps': fps,
        'width': width,
        'height': height,
    })
    assert isinstance(response, tator.models.MessageResponse)

def determine_transcode(host, token, media_type, media_id, path, group_to, project=None, *, media_obj=None):
    """ Determine transcode workloads to be performed.

    :param host: URL of host.
    :param token: API token.
    :param media_type: Unique integer identifying a media type.
    :param media_id: Unique integer identifying the media object for which the transcode workloads
                     need to be determined.
    :param path: Path to original file.
    :param group_to: Resolutions less or equal to this will be grouped into one workload.
    :param project: Unique integer identifying a project. Only needed if media_type is -1.
    :param media_obj: Existing media if the caller has already fetched its files.
    """
    info_path = path[0] if isinstance(path, list) else path
    fps, num_frames, width, height, audio = _get_video_info(info_path)
    api = get_api(host, token)

    # Generate output path
    base, ext = os.path.splitext(info_path)

    # Get media type object.
    if media_type == -1:
        media_types = api.get_media_type_list(project)
        for media_type_obj in media_types:
            if media_type_obj.dtype == 'video':
                break
    else:
        media_type_obj = api.get_media_type(media_type)

    assert isinstance(media_type_obj, tator.models.MediaType)

    if media_obj is None:
        try:
            media_obj = api.get_media(media_id)
        except Exception:
            media_obj = None

    # The original replaces the profile's encoder at this height. Looking
    # only for (height, codec) would re-encode it on every subsequent import.
    virtual_heights = set()
    existing_streaming_resolutions = set()
    if media_obj:
        # Get existing streaming/archival/audio file info
        if media_obj.media_files and media_obj.media_files.streaming:
            for stream in media_obj.media_files.streaming:
                resolution = stream.resolution[0]
                if stream.get("virtual_mp4"):
                    virtual_heights.add(resolution)
                else:
                    existing_streaming_resolutions.add((resolution, find_best_encoder(stream.codec)))

        if media_obj.media_files and media_obj.media_files.archival:
            existing_archival_resolutions = set(
                [
                    (archival_info.resolution[0], find_best_encoder(archival_info.codec))
                    for archival_info in media_obj.media_files.archival
                ]
            )
        else:
            existing_archival_resolutions = []

        # If at least one audio track exists, don't retranscode it
        if audio and media_obj.media_files and media_obj.media_files.audio:
            audio = False
    else:
        existing_archival_resolutions = set()

    if media_type_obj.streaming_config:
        configs = media_type_obj.streaming_config
    else:
        logger.info("Defaulting to STREAMING_RESOLUTIONS")
        configs = [{"resolution": resolution} for resolution in STREAMING_RESOLUTIONS]
    config_map = {}
    for config in configs:
        config = parse_streaming_config(config)
        config_map[config["resolution"]] = config
    available_resolutions = list(config_map)
    logger.info(f"Selected Resolutions {available_resolutions}")

    def _has_stream(resolution, config):
        return (resolution in virtual_heights or
                (resolution, find_best_encoder(config["vcodec"])) in existing_streaming_resolutions)

    # Make a list of resolutions needed
    resolutions = [
        res for res in available_resolutions if res <= height and not _has_stream(res, config_map[res])
    ]
    if height < max(available_resolutions) and not height in resolutions:
        smallest_higher_res = min(r for r in available_resolutions if r > height)

        if not _has_stream(height, config_map[smallest_higher_res]):
            # copy personality form the nearest higher resolution
            config_map[height] = {**config_map[smallest_higher_res], "resolution": height}
            resolutions.append(height)

    # Streaming workloads (lower res)
    if any(res <= group_to for res in resolutions):
        workloads = [
            {
                "category": "streaming",
                "path": path,
                "raw_height": height,
                "raw_width": width,
                "configs": [config_map[res] for res in resolutions if res <= group_to],
            }
        ]
    else:
        workloads = []

    # Streaming workloads (higher res)
    workloads.extend(
        {
            "category": "streaming",
            "path": path,
            "raw_height": height,
            "raw_width": width,
            "configs": [config_map[res]],
        }
        for res in resolutions
        if res > group_to
    )

    # Archival workloads
    # This will force all transcodes to run `convert_archival` on the raw video,
    # which will fetch the media type and take action based on the returned 
    # archive config.
    if not existing_archival_resolutions:
        workloads.append(
            {
                'category': 'archival',
                'path': path,
                'raw_height': height,
                'raw_width': width,
                'configs': [],
            }
        )

    # Audio workloads
    if audio:
        workloads += [{
            'category': 'audio',
            'path': path,
            'raw_height': height,
            'raw_width': width,
            'configs': [],
        }]

    # Assign a sequential numerical ID to each workload.
    for idx in range(len(workloads)):
        workloads[idx]['id'] = idx

    return workloads

if __name__ == '__main__':
    args = parse_args()
    workloads = determine_transcode(
        args.host, args.token, args.media_type, args.media_id, args.path, args.group_to,
        project=args.project,
    )
    with open(args.output, 'w') as f:
        json.dump(workloads, f)
