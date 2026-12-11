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


# ------------------------------------------------------------------ человек крупнее


def person_on_screen(made: dict, box: list[float]) -> tuple[float, float, float, float]:
    w, h = FRAME
    win, s = made["window"], made["scale"]
    vx, vy = win["x"] + made["tx"], win["y"] + made["ty"]
    return (max(win["x"], vx + s * w * box[0]), max(win["y"], vy + s * h * box[1]),
            min(win["x"] + win["width"], vx + s * w * box[2]),
            min(win["y"] + win["height"], vy + s * h * box[3]))


BOX = [0.3, 0.2, 0.7, 1.0]


def test_the_cut_out_speaker_grows_into_the_free_sheet():
    made = scene()
    before = person_on_screen(made, BOX)
    k = matte.grow_cutout(made, BOX, FRAME)
    after = person_on_screen(made, BOX)
    assert k >= 1.5
    assert (after[2] - after[0]) / (before[2] - before[0]) == pytest.approx(k, rel=0.02)
    # Низ на месте: под человеком субтитр и плашки.
    assert after[3] == pytest.approx(before[3], abs=1.0)
    # Человек и окно — в кадре, видео накрывает окно целиком.
    w, h = FRAME
    win = made["window"]
    assert after[0] >= 0.02 * w - 1 and after[2] <= 0.98 * w + 1 and after[1] >= 0.05 * h - 1
    assert win["x"] >= 0 and win["y"] >= 0
    assert win["x"] + win["width"] <= w and win["y"] + win["height"] <= h
    assert made["tx"] <= 0 and made["ty"] <= 0 and made["scale"] <= 1.0
    assert made["tx"] + made["scale"] * w >= win["width"]
    assert made["ty"] + made["scale"] * h >= win["height"]


def test_the_speaker_stops_at_the_heading_and_the_items():
    heading = {"rect": {"x": 30, "y": 150, "width": 480, "height": 60}}
    sticker = {"rect": {"x": 30, "y": 330, "width": 190, "height": 190}}
    free, busy = scene(), scene(heading=heading, items=[sticker])
    k_free, k_busy = matte.grow_cutout(free, BOX, FRAME), matte.grow_cutout(busy, BOX, FRAME)
    assert 1.0 < k_busy < k_free
    x0, y0, x1, y1 = person_on_screen(busy, BOX)
    for item in (heading, sticker):
        r = item["rect"]
        apart = (x0 >= r["x"] + r["width"] or x1 <= r["x"]
                 or y0 >= r["y"] + r["height"] or y1 <= r["y"])
        assert apart, "человек лёг на содержимое сцены"


def test_without_room_or_without_a_box_the_scene_stays_as_it_was():
    for made, box in (
        (scene(), None),
        (scene(heading={"rect": {"x": 0, "y": 0, "width": 540, "height": 960}}), BOX),
    ):
        was = {k: made[k] for k in ("window", "scale", "tx", "ty")}
        assert matte.grow_cutout(made, box, FRAME) == 1.0
        assert {k: made[k] for k in was} == was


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

    made = plan.meta["visuals"]["scenes"][0]
    win = made["window"]
    cy = int(win["y"] + win["height"] * 0.45)
    # Левая половина кадра видео (человек) стоит в окне: до середины блока видео.
    edge = win["x"] + made["tx"] + made["scale"] * (w / 2)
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


# ------------------------------------------------------------------ модель для видео (RVM)


def test_the_video_model_file_is_the_one_the_cutout_was_tuned_on():
    assert matte.video_model_ok(), "файл RVM не тот или его нет"


def test_the_video_model_sees_every_frame_in_order_with_a_warm_up(clip, tmp_path):
    """RVM связывает кадры: идёт по каждому, подряд, и смотрит разгон до сцены."""
    seen: list[int] = []

    def estimator(frames):
        seen.append(len(frames))
        return left_half(frames)

    answer = matte.run_cutout(
        {"video": str(clip), "first": 15, "last": 45, "frame": list(FRAME),
         "out_dir": str(tmp_path / "m"), "video_model": "rvm.onnx"},
        estimator=estimator,
    )
    assert answer["ok"], answer
    assert seen == [31 + matte.CUTOUT_WARMUP]
    names = sorted(p.name for p in (tmp_path / "m").iterdir())
    assert names == [f"{n:05d}.png" for n in range(15, 46)]


def test_the_real_video_model_finds_a_person_shaped_blob(tmp_path):
    """Настоящий RVM на синтетике: светлая «фигура» на тёмном фоне не ломает
    расчёт, маска — числа 0..1 нужного размера."""
    est = matte.make_video_estimator(threads=1)
    frames = np.zeros((3, 192, 108, 3), np.uint8)
    frames[:, 40:180, 30:78] = 200
    got = est(frames)
    assert got.shape == (3, 192, 108) and float(got.min()) >= 0.0 and float(got.max()) <= 1.0


def test_switching_back_to_modnet_is_one_variable(monkeypatch):
    monkeypatch.setenv("SCENE_MATTE", "modnet")
    assert not matte.video_model_ok()
