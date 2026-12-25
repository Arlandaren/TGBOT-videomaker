"""Conservative admission/profile for compressed long videos.

Source limits are on the complete original upload, never the nominal filename.
The normal <=3 minute pipeline and its existing upload limit are unchanged.
"""
from __future__ import annotations

import math
import shutil

LONG_VIDEO_SECONDS = 180
LONG_VIDEO_MAX_MB = 120
MIB = 1024 * 1024
DISK_RESERVE_MB = 500


class LongVideoAdmissionError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def long_video_error(duration: float | None, size: int | None, *infos) -> str | None:
    if duration is not None and not math.isfinite(duration):
        return "long_video_format"
    if not duration or duration <= LONG_VIDEO_SECONDS:
        return None
    if size is not None and size > LONG_VIDEO_MAX_MB * MIB:
        return "long_video_size"
    for info in infos:
        width = getattr(info, "width", 0) or 0
        height = getattr(info, "height", 0) or 0
        fps = getattr(info, "fps", 0) or 0
        if max(width, height) > 1920 or min(width, height) > 1080 or fps > 30.1:
            return "long_video_format"
    return None


def long_space_ok(duration: float | None, work_dir) -> bool:
    if not duration or duration <= LONG_VIDEO_SECONDS:
        return True
    # Admission estimate for additional scratch, not a promise about actual
    # compressed output sizes. Keep the same 500 MiB safety reserve.
    scratch_mb = max(300, math.ceil(duration * 0.7))
    return shutil.disk_usage(work_dir).free >= (DISK_RESERVE_MB + scratch_mb) * MIB


def long_profile(cfg, duration: float):
    if duration <= LONG_VIDEO_SECONDS:
        return cfg
    # Limit working/render dimensions and frame volume, not short-video quality.
    # Keep a stricter configured cap if one already exists.
    return cfg.model_copy(update={
        "render_width": min(cfg.render_width, 720),
        "render_height": min(cfg.render_height, 1280),
        "output_fps": min(cfg.output_fps, 30) if cfg.output_fps else 0,
        "output_fps_max": min(cfg.output_fps_max, 30) if cfg.output_fps_max else 30,
        "render_fps": min(cfg.render_fps, 30),
        "crop_sample_fps": min(cfg.crop_sample_fps, 3.0),
        "render_concurrency": 1,
        "render_crf": max(cfg.render_crf, 26),
        "result_max_mb": min(cfg.result_max_mb, 120) if cfg.result_max_mb else 120,
    })
