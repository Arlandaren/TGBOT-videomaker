"""Вырезанный спикер в сцене на листе: маски человека, план, быстрая сборка.

Модель подменена: проверяется всё вокруг неё — что маски пишутся на каждый
кадр сцены, что сцене дописывается `cutout`, что любой отказ оставляет сцену с
окном и что быстрая сборка кладёт на лист одного человека, а не прямоугольник.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from src.core.config import Settings
from src.pipeline import fastrender, matte
from src.pipeline.render import _stage_mask_dir

FRAME = (540, 960)
FPS = 30


def cfg(**kw) -> Settings:
    return Settings(_env_file=None, bot_token="x", render_fps=FPS, **kw)


@pytest.fixture(scope="module")
def clip(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("cutout") / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
         "-i", f"color=gray:s={FRAME[0]}x{FRAME[1]}:r={FPS}:d=2",
         "-c:v", "libx264", "-qp", "0", "-pix_fmt", "yuv420p", str(out)],
        check=True,
    )
    return out


def scene(**kw) -> dict:
    base = {
        "layout": "paper", "chrome": "none", "start": 0.5, "end": 1.5,
        "in_frames": 6, "out_frames": 6,
        "window": {"x": 240, "y": 300, "width": 280, "height": 400},
        "radius": 20.0, "tilt": 3.0, "scale": 0.6, "tx": -22.0, "ty": -60.0,
    }
    return base | kw


def plan_of(*scenes: dict) -> SimpleNamespace:
    return SimpleNamespace(
        meta={"visuals": {"scenes": list(scenes)}}, fps=FPS, duration=2.0,
        width=FRAME[0], height=FRAME[1],
    )


def left_half(frames: np.ndarray) -> np.ndarray:
    """«Человек» — левая половина кадра."""
    out = np.zeros(frames.shape[:3], np.float32)
    out[:, :, : frames.shape[2] // 2] = 1.0
    return out


def in_process(estimator):
    calls: list[dict] = []

    def run(request: dict, timeout: float) -> dict:
        calls.append(request)
        return matte.run_cutout(request, estimator=estimator)

    run.calls = calls
    return run


# ------------------------------------------------------------------ маски


def test_every_frame_of_the_scene_gets_a_person_mask(clip, tmp_path):
    seen: list[int] = []

    def estimator(frames):
        seen.append(len(frames))
        return left_half(frames)

    answer = matte.run_cutout(
        {"video": str(clip), "first": 15, "last": 45, "step": 2, "frame": list(FRAME),
         "out_dir": str(tmp_path / "m")},
        estimator=estimator,
    )
    assert answer["ok"], answer
    # Модель идёт через кадр, а файл есть на каждый.
    assert seen == [16]
    names = sorted(p.name for p in (tmp_path / "m").iterdir())
    assert names == [f"{n:05d}.png" for n in range(15, 46)]
    mask = Image.open(tmp_path / "m" / "00016.png")
    assert mask.mode == "LA" and mask.size == (FRAME[0] // 2, FRAME[1] // 2)
    alpha = np.asarray(mask)[..., 1]
    # Альфа — человек: слева непрозрачно, справа пусто.
    assert alpha[:, :100].min() == 255 and alpha[:, -100:].max() == 0


@pytest.mark.parametrize("fill", [0.0, 1.0])
def test_a_matte_without_a_person_is_refused(clip, tmp_path, fill):
    answer = matte.run_cutout(
        {"video": str(clip), "first": 15, "last": 30, "frame": list(FRAME),
         "out_dir": str(tmp_path / "m")},
        estimator=lambda frames: np.full(frames.shape[:3], fill, np.float32),
    )
    assert not answer["ok"]
    assert not (tmp_path / "m").exists()


# ------------------------------------------------------------------ план


def test_a_paper_scene_gets_the_cutout_and_loses_the_window_frame(clip, tmp_path):
    paper, phone = scene(), scene(layout="phone", chrome="phone", start=1.6, end=1.9)
    plan = plan_of(paper, phone)
    run = in_process(left_half)
    assert matte.cut_out_scenes(plan, clip, tmp_path, cfg=cfg(), runner=run) == 1
    assert paper["cutout"] == {"dir": str(tmp_path / "matte-scene-0"), "first": 15, "last": 45}
    assert paper["tilt"] == 0.0 and paper["radius"] == 0.0
    # Телефон — предмет с рамкой: в нём остаётся окно.
    assert "cutout" not in phone and phone["tilt"] == 3.0
    assert len(run.calls) == 1


def test_any_failure_leaves_the_scene_with_its_window(clip, tmp_path):
    def broken(request, timeout):
        raise RuntimeError("модель упала")

    before = scene()
    plan = plan_of(dict(before))
    assert matte.cut_out_scenes(plan, clip, tmp_path, cfg=cfg(), runner=broken) == 0
    assert plan.meta["visuals"]["scenes"][0] == before


def test_the_switches_turn_the_cutout_off(clip, tmp_path, monkeypatch):
    run = in_process(left_half)
    plan = plan_of(scene())
    assert matte.cut_out_scenes(plan, clip, tmp_path, cfg=cfg(matte_enabled=False), runner=run) == 0
    monkeypatch.setenv("SCENE_CUTOUT", "0")
    assert matte.cut_out_scenes(plan, clip, tmp_path, cfg=cfg(), runner=run) == 0
    assert not run.calls and "cutout" not in plan.meta["visuals"]["scenes"][0]


def test_masks_travel_to_the_job_folder_as_a_relative_name(clip, tmp_path):
    plan = plan_of(scene())
    matte.cut_out_scenes(plan, clip, tmp_path / "work", cfg=cfg(), runner=in_process(left_half))
    cut = plan.meta["visuals"]["scenes"][0]["cutout"]
    inside = _stage_mask_dir(Path(cut["dir"]), cut["first"], cut["last"], tmp_path / "work", "x")
    assert inside == "matte-scene-0"
    other = _stage_mask_dir(Path(cut["dir"]), cut["first"], cut["last"], tmp_path / "job", "x")
    assert other == "x" and (tmp_path / "job" / "x" / "00030.png").is_file()
    # Не хватает кадра — вырез снимается целиком.
    (tmp_path / "work" / "matte-scene-0" / "00030.png").unlink()
    assert _stage_mask_dir(Path(cut["dir"]), cut["first"], cut["last"], tmp_path / "work", "x") is None


# ------------------------------------------------------------------ быстрая сборка


def test_the_painter_puts_only_the_person_on_the_sheet(clip, tmp_path):
    import cv2

    w, h = FRAME
    plan = plan_of(scene())
    matte.cut_out_scenes(plan, clip, tmp_path, cfg=cfg(), runner=in_process(left_half))
    painter = fastrender._Painter.__new__(fastrender._Painter)
    painter.cv2, painter.plan, painter.w, painter.h = cv2, plan, w, h
    painter._windows, painter.work_dir = {}, None

    video = (np.full((h, w), 40, np.uint8), np.full((h // 2, w // 2), 128, np.uint8),
             np.full((h // 2, w // 2), 128, np.uint8))
    sheet = (np.full((h, w), 220, np.uint8), np.full((h // 2, w // 2), 128, np.uint8),
             np.full((h // 2, w // 2), 128, np.uint8))
    y, _, _ = painter._in_scene(*video, 30, sheet)  # покой сцены

    win = plan.meta["visuals"]["scenes"][0]["window"]
    cy = int(win["y"] + win["height"] * 0.45)
    # Левая половина кадра видео (человек) стоит в окне: x кадра 270 → 240 − 22 + 270·0.6.
    edge = win["x"] + (-22.0) + 0.6 * (w / 2)
    person = y[cy, int(win["x"] + 40) : int(edge - 12)]
    beside = y[cy, int(edge + 12) : int(win["x"] + win["width"] - 40)]
    assert person.max() <= 45, "человек — пиксели видео"
    assert beside.min() >= 180, "рядом с человеком — лист, а не фон видео"
    # За окном лист нетронут.
    assert y[50, 50] == 220

    # Без масок на диске кадр выходит с окном целиком, а не падает.
    import shutil

    shutil.rmtree(plan.meta["visuals"]["scenes"][0]["cutout"]["dir"])
    painter._windows.clear()
    y2, _, _ = painter._in_scene(*video, 30, sheet)
    assert y2[cy, int(edge + 30)] <= 45
