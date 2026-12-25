"""Server-side trial export. The clean master is never changed.

A low-overhead preview is cached only in the existing TTL-managed media-cache.
Every external video delivery checks entitlement before selecting the master.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import shutil
import uuid
from pathlib import Path

from src.core.proc import affmpeg
from src.storage.s3 import LocalStorage, RemoteStorage, storage

log = logging.getLogger(__name__)
TRIAL_RESERVE_BYTES = 500 * 1024**2
# Avoid simultaneous video encoding in the memory-constrained bot process.
_lock = asyncio.Lock()


def cache_path(key: str, work_dir: Path) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return Path(work_dir) / "media-cache" / f"trial-v2-{digest}.mp4"


async def make_preview(source: Path, target: Path, fonts_dir: Path) -> None:
    """Burn a visible watermark into a good-quality, portable 720p preview."""
    font = Path(fonts_dir) / "Montserrat-ExtraBold.ttf"
    if not font.is_file():
        raise FileNotFoundError("trial watermark font is not installed")
    # The filename comes from the installed font directory, not the viewer.
    font_arg = str(font).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    # Stagger the rows diagonally. Keep each label inside its own third of the
    # frame, including on portrait sources, so cropping a single corner cannot
    # remove the watermark. The outline remains visible on both light and dark video.
    marks = [
        f"drawtext=fontfile='{font_arg}':text='ClipLy | TRIAL':"
        "fontcolor=white@0.48:fontsize='min(w*0.043,h*0.075)':"
        "borderw=2:bordercolor=black@0.32:"
        f"x=w*{x:.3f}-tw/2:y=h*{y:.3f}-th/2"
        for y, shift in ((0.17, -0.034), (0.50, 0.0), (0.83, 0.034))
        for x in (0.173 + shift, 0.5 + shift, 0.827 + shift)
    ]
    filters = ",".join((
        "scale=w='min(iw,720)':h='min(ih,1280)':force_original_aspect_ratio=decrease:"
        "force_divisible_by=2",
        *marks,
    ))
    await affmpeg([
        "-threads", "2", "-filter_threads", "1", "-i", str(source),
        "-map", "0:v:0", "-map", "0:a:0?", "-vf", filters,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
        "-maxrate", "1700k", "-bufsize", "3400k", "-pix_fmt", "yuv420p",
        "-threads", "2", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        "-map_metadata", "-1", "-map_chapters", "-1", "-f", "mp4", str(target),
    ], timeout=900)
    if not target.is_file() or target.stat().st_size <= 0:
        raise RuntimeError("trial preview was not generated")


async def ensure_preview(key: str, cfg, *, master: Path | None = None) -> Path:
    """Reuse a valid watermarked cache, or generate an atomic derivative.

    Local storage can be read directly by the bot/worker, avoiding another
    full-size clean copy. A remote/object-storage backend gets an isolated
    temporary source that is removed on success or failure. Never substitute
    a clean file when the watermark fails.
    """
    target = cache_path(key, Path(cfg.work_dir))
    if target.is_file() and target.stat().st_size > 0:
        return target
    async with _lock:
        if target.is_file() and target.stat().st_size > 0:
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(target.parent).free < TRIAL_RESERVE_BYTES + 80 * 1024**2:
            raise OSError(28, "not enough space for trial preview")
        unique = uuid.uuid4().hex
        part = target.with_name(f"{target.name}.{unique}.part")
        borrowed = None
        try:
            if master is None and isinstance(storage, LocalStorage) and not isinstance(storage, RemoteStorage):
                candidate = storage._path(key)
                if candidate.is_file():
                    master = candidate
            if master is None:
                borrowed = target.with_name(f"{target.name}.{unique}.source.part")
                await storage.download(key, borrowed)
                master = borrowed
            await make_preview(master, part, cfg.fonts_dir)
            part.replace(target)
            return target
        finally:
            part.unlink(missing_ok=True)
            if borrowed is not None:
                borrowed.unlink(missing_ok=True)
