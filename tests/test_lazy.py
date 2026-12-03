"""Ленивое видео: кроп не пишет файл, кадры снимаются с исходника на лету.

Обещание режима (`pipeline/lazy.py`) — тот же ролик без промежуточных
пересжатий: те же кадры и тот же звук, что у нарезки с кропом в файл, а любой,
кому нужен файл, получает его через `ensure_real`.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest

from src.pipeline.crop import Detection, autocrop
from src.pipeline.cut import apply_cuts
from src.pipeline.lazy import ensure_real, lazy_path, load_lazy, media_info
from src.pipeline.luma import _decode
from src.pipeline.probe import probe
from src.core.preset import load_preset
from src.core.config import settings
from tests.test_cut_deferred import CUTS, audio_md5, clip, edl_of, frames_of

W, H = 270, 480


class Centered:
    name = "test"

    def detect(self, frame):
        h, w = frame.shape[:2]
        return [Detection(x=0.4 * w, y=0.45 * h, score=0.9, area=0.01 * w * h,
                          w=0.1 * w, h=0.1 * h)]


@pytest.fixture(autouse=True)
def _lazy_on(monkeypatch):
    monkeypatch.setenv("LAZY_VIDEO", "1")
    monkeypatch.setattr("src.pipeline.crop.make_detector", Centered)


def staged(tmp_path: Path, name: str, *, lazy: bool, size: str = "320x180") -> Path:
    work = tmp_path / name
    work.mkdir()
    src = tmp_path / "clip.mp4"
    if not src.exists():
        clip(tmp_path, size=size)
    cut = apply_cuts(edl_of(*CUTS), src, work / "cut.mp4", defer_video=True)
    return autocrop(
        cut, work / "vertical.mp4", work_dir=work, out_width=W, out_height=H,
        preset="bold", framing=[(0.0, 10.0, "wide")], track_out=work / "track.json",
        lazy=lazy,
    )


def raw_frames(args: list[str]) -> np.ndarray:
    raw = subprocess.run(
        ["ffmpeg", "-hide_banner", "-v", "error", *args,
         "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        check=True, capture_output=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.uint8).reshape(-1, H, W)


def test_lazy_crop_writes_a_note_instead_of_a_file(tmp_path):
    out = staged(tmp_path, "lazy", lazy=True)
    assert not out.exists() and lazy_path(out).is_file()
    note = load_lazy(out)
    assert note is not None and (note.width, note.height, note.fps) == (W, H, 30)
    info = media_info(out)
    assert (info.width, info.height, round(info.fps)) == (W, H, 30)
    assert info.has_audio and abs(info.duration - note.frames / 30) < 0.01


def test_without_the_switch_or_the_flag_the_file_is_written(tmp_path, monkeypatch):
    out = staged(tmp_path, "asked-not", lazy=False)
    assert out.exists() and load_lazy(out) is None
    monkeypatch.delenv("LAZY_VIDEO")
    monkeypatch.setenv("CUT_DEFER", "1")
    out = staged(tmp_path, "switched-off", lazy=True)
    assert out.exists() and load_lazy(out) is None


@pytest.mark.parametrize("size", ["320x180", "180x320"])
def test_frames_read_through_the_note_are_the_frames_of_the_file(tmp_path, size):
    real = staged(tmp_path, "real", lazy=False, size=size)
    lazy = staged(tmp_path, "lazy", lazy=True, size=size)
    note = load_lazy(lazy)
    a = raw_frames(["-i", str(real)])
    b = raw_frames(note.inputs())
    assert len(a) == len(b) == note.frames == frames_of(real)
    # Файл прошёл через x264 (crf 18), ленивые кадры — нет: сходство, не тождество.
    diff = np.abs(a.astype(np.int16) - b.astype(np.int16)).mean(axis=(1, 2))
    assert diff.max() < 4, f"кадры разошлись: худший {diff.max():.1f} уровней"


def test_ensure_real_builds_the_same_file_and_drops_the_note(tmp_path):
    real = staged(tmp_path, "real", lazy=False)
    lazy = staged(tmp_path, "lazy", lazy=True)
    ensure_real(lazy)
    assert lazy.exists() and load_lazy(lazy) is None
    assert frames_of(lazy) == frames_of(real)
    assert abs(probe(lazy).duration - probe(real).duration) < 0.05
    assert audio_md5(lazy) == audio_md5(real)
    ensure_real(lazy)  # второй раз — ничего не делает
    ensure_real(None)


def test_luma_reads_the_asked_frames_from_the_source(tmp_path):
    real = staged(tmp_path, "real", lazy=False)
    lazy = staged(tmp_path, "lazy", lazy=True)
    picks = [0, 7, 40, 80]
    a = list(_decode(real, picks, W, H, settings))
    if not a:
        pytest.skip("этот ffmpeg не знает `-vsync`: замер яркости здесь не читает и обычный файл")
    b = list(_decode(lazy, picks, W, H, settings))
    assert len(a) == len(b) == len(picks)
    for x, y in zip(a, b):
        assert np.abs(x.astype(np.int16) - y.astype(np.int16)).mean() < 4


def test_fast_render_takes_its_frames_from_the_source(tmp_path):
    from src.core.render_plan import RenderPlan
    from src.pipeline.fastrender import render_fast

    real = staged(tmp_path, "real", lazy=False)
    lazy = staged(tmp_path, "lazy", lazy=True)
    made = {}
    for name, video in (("real", real), ("lazy", lazy)):
        info = media_info(video)
        plan = RenderPlan(version=1, fps=30, width=W, height=H, duration=info.duration,
                          video=str(video), preset=load_preset("pulse").model_dump())
        made[name] = render_fast(plan, video.parent / "out.mp4", work_dir=video.parent)
    assert not lazy.exists(), "файл видео не понадобился"
    assert frames_of(made["lazy"]) == frames_of(made["real"])
    assert probe(made["lazy"]).has_audio
    a, b = raw_frames(["-i", str(made["real"])]), raw_frames(["-i", str(made["lazy"])])
    assert np.abs(a.astype(np.int16) - b.astype(np.int16)).mean() < 4
