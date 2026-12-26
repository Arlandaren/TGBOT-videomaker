"""Optional, local-only masked hero. Never accepts an LLM-supplied mask or path."""
from __future__ import annotations

import logging
import math
import shutil
import time
from pathlib import Path

from src.core.render_plan import RenderPlan, PlanBehind

log = logging.getLogger(__name__)
MAX_MASK_SECONDS = 3.2
MAX_MASK_FRAMES = 96
MAX_MASK_TIME = 45.0


def _frame_span(scene, fps: int) -> tuple[int, int]:
    return math.floor(scene.start * fps + .5), math.floor(scene.end * fps + .5) - 1


def candidate(plan: RenderPlan):
    # Only a short top hero with exactly two compact words. The renderer forces
    # two lines for the masked treatment. No subtitle/side/bottom placement:
    # those have different geometry and no safe occlusion test yet.
    if plan.preset.get('name') != 'editorial-pop' or plan.height < plan.width or plan.fps > 30:
        return None
    for scene in plan.editorial_scenes:
        words = scene.headline.split()
        if (scene.template != 'hero' or scene.placement != 'top' or scene.subtitle
                or len(words) != 2 or not all(3 <= len(w) <= 11 for w in words)
                or scene.end - scene.start > MAX_MASK_SECONDS):
            continue
        first, last = _frame_span(scene, plan.fps)
        if 0 <= first <= last and last - first + 1 <= MAX_MASK_FRAMES:
            return scene
    return None


def _fully_written(folder: Path, first: int, last: int, expected_size: tuple[int, int],
                   *, req: dict, shots, fps: int) -> bool:
    from PIL import Image
    import numpy as np
    from src.core.behind import TitleBoxes, verdict
    from src.core.camera import state_at
    from src.core.geometry import Rect
    from src.pipeline.matte import coverage
    measured = []
    frame_size = tuple(req['frame'])
    # Verify every decoded alpha frame, not just first and last filenames.
    for index in range(first, last + 1):
        file = folder / f'{index:05d}.png'
        if not file.is_file() or file.is_symlink():
            return False
        with Image.open(file) as im:
            if im.size != expected_size or 'A' not in im.getbands():
                return False
            alpha = im.getchannel('A')
            lo, hi = alpha.getextrema()
            if lo > 32 or hi < 224:
                return False
            # Evaluate occlusion for ALL frames (including interpolated masks)
            # in the same camera coordinates as CSS mask transform.
            scale, ox, oy = state_at(shots, index, fps)
            def inverse(rect):
                x, y, w, h = rect
                return Rect(ox + (x-ox)/scale, oy + (y-oy)/scale, w/scale, h/scale)
            boxes = TitleBoxes(big=inverse(req['big']), small=inverse(req['small']), letters=req['letters'])
            # Fixed compact sampling keeps the verification cheap; source PNG
            # decoding above still checks the full frame on every index.
            person = 1.0 - np.asarray(alpha.resize((384, 672)), dtype=np.float32)/255
            measured.append(coverage(person, boxes, frame_size))
    return verdict(measured) is None


def attach_editorial_depth(plan: RenderPlan, video: Path, work: Path, *, cfg, track, runner=None) -> bool:
    """At most one local segmentation request; all failures leave the foreground hero."""
    scene = candidate(plan)
    if (scene is None or not cfg.editorial_enabled or not cfg.visuals_enabled or not cfg.matte_enabled
            or cfg.render_backend != 'remotion' or plan.duration > cfg.editorial_max_seconds or track is None):
        return False
    # Moving transitions can translate/scale the video independently of the
    # mask; no overlap with a transition. Camera drift itself is handled by
    # inverse-coordinate verification (the renderer already transforms masks).
    from src.core.camera import PlanShot
    shots = [PlanShot(**shot) for shot in (plan.meta.get('camera') or [])]
    for cut in plan.meta.get('cuts') or []:
        at = float(cut['at'])
        if scene.start < at + int(cut['frames'])/plan.fps and at < scene.end:
            return False
    if track.fps != plan.fps or track.group:
        return False
    first, last = _frame_span(scene, plan.fps)
    from src.pipeline import matte
    # Local verified built-in model only. No provider / paid generation.
    if runner is None and not matte.model_ok():
        return False
    points = [track.at(f) for f in range(first, last + 1)]
    if any(point is None or point.conf < matte.FACE_MIN_CONF for point in points):
        return False
    # Face should be sufficiently near the top center and reasonably stable;
    # avoid spending any time segmenting a clearly irrelevant hero.
    if (min(p.h for p in points) < .10 or max(abs(p.cx-.5) for p in points) > .24
            or max(p.cx for p in points)-min(p.cx for p in points) > .08
            or max(p.cy for p in points)-min(p.cy for p in points) > .08):
        return False
    folder = work / 'editorial-hero-masks'
    attempt = work / '.editorial-depth-attempt'
    if folder.exists() or attempt.exists():
        return False
    try:
        attempt.touch(exist_ok=False)  # child may remove its mask directory on refusal
        folder.mkdir()
        if shutil.disk_usage(work).free < 768 * 1024 * 1024:
            return False
        from src.pipeline.lazy import load_lazy
        started = time.monotonic()
        total_timeout = min(float(cfg.matte_timeout), MAX_MASK_TIME)
        width, height, fps = plan.width, plan.height, plan.fps
        unit = min(width, height)
        words = scene.headline.split()
        box_width = min(width - 2 * unit * .058, unit)
        px = min(unit * .155, box_width / (max(map(len, words)) * .80))
        # Same hero typography as Editorial.tsx (two centered lines, .94
        # line-height, top at .022h). Require overlap with only the lower line,
        # and leave first line/upper glyphs readable. Conservative width.
        y = height * .022
        bottom_w = min(box_width, len(words[1]) * px * .73)
        top_w = min(box_width, len(words[0]) * px * .73)
        req = {'video': str(video), 'first': first, 'last': last, 'step': max(1, round(fps / 8)),
               'blend': True, 'frame': [width, height], 'big': [(width-bottom_w)/2, y+px*.94, bottom_w, px*.94],
               'small': [(width-top_w)/2, y, top_w, px*.94], 'letters': len(words[1]), 'shifts': [0],
               'out_dir': str(folder), 'threads': min(3, cfg.matte_threads), 'ffmpeg_threads': cfg.ffmpeg_threads}
        # Decode only the candidate's frames from the lazy edit (do not
        # materialize the whole movie). Both decode and model share one cap.
        raw = folder / 'candidate.rgb'
        if runner is None and load_lazy(video) is not None:
            matte.dump_spans(video, [(first, last)], raw, threads=cfg.ffmpeg_threads,
                             timeout=min(20.0, total_timeout))
            # run_request replaces out_dir; raw must be outside that directory.
            raw = raw.rename(work / 'editorial-depth-candidate.rgb')
            req.update(raw=str(raw), offset=0)
        try:
            remaining = total_timeout - (time.monotonic()-started)
            if remaining <= 1:
                return False
            decision = (runner or matte._in_child)(req, remaining)
        finally:
            if 'raw' in req:
                raw.unlink(missing_ok=True)
        expected = (max(2, round(width*matte.MASK_SCALE)), max(2, round(height*matte.MASK_SCALE)))
        if (not decision.on or decision.dy != 0 or decision.first != first or decision.last != last
                or Path(decision.dir).resolve() != folder.resolve()
                or not _fully_written(folder, first, last, expected, req=req, shots=shots, fps=fps)):
            return False
        plan.editorial_depth = PlanBehind(str(folder.resolve()), first, last)
        return True
    except Exception as exc:
        log.info('editorial depth unavailable (%s)', type(exc).__name__)
        return False
    finally:
        if plan.editorial_depth is None and folder.exists():
            # Keep an empty marker if segmentation failed; no retry.
            for child in folder.iterdir():
                if child.is_file() or child.is_symlink():
                    child.unlink(missing_ok=True)
                elif child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
