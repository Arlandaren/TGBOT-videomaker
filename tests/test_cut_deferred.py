"""Отложенная нарезка: картинку режет кроп, одним проходом по исходнику.

Смысл режима — скорость (`pipeline/cut.py`, докстринг), а обещание — что ролик
выходит тем же: те же кадры, та же длина, тот же звук, что у нарезки с
последующим кропом.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from src.core.edl import EDL, Cut
from src.pipeline.crop import Detection, Segment, autocrop, build_crop_filter
from src.pipeline.cut import DeferredCut, apply_cuts, deferred_path, load_deferred
from src.pipeline.probe import probe


@pytest.fixture(autouse=True)
def _deferred_on(monkeypatch):
    """Режим выключен по умолчанию (`cut.defer_enabled`); здесь проверяется он сам."""
    monkeypatch.setenv("CUT_DEFER", "1")


def test_the_deferred_cut_is_off_unless_asked_for(tmp_path, monkeypatch):
    """03.12.2026 режим уронил живой ролик на проде: пока не починен — выключен."""
    monkeypatch.delenv("CUT_DEFER", raising=False)
    src = clip(tmp_path)
    cut = apply_cuts(edl_of(*CUTS), src, tmp_path / "cut.mp4", defer_video=True)
    assert load_deferred(cut) is None
    assert (probe(cut).width, probe(cut).height) == (320, 180)


def clip(tmp_path: Path, *, size: str = "320x180", rate: int = 30, seconds: int = 4) -> Path:
    src = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-v", "error", "-y",
         "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}:duration={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", str(src)],
        check=True,
    )
    return src


def edl_of(*cuts: tuple[float, float]) -> EDL:
    return EDL.model_construct(cuts=[Cut(src_in=a, src_out=b, reason="keep") for a, b in cuts])


def frames_of(path: Path) -> int:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
         "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    return int(out.strip().strip(","))


def audio_md5(path: Path) -> str:
    raw = subprocess.run(
        ["ffmpeg", "-hide_banner", "-v", "error", "-i", str(path), "-vn",
         "-f", "s16le", "-"],
        check=True, capture_output=True,
    ).stdout
    return hashlib.md5(raw).hexdigest()


CUTS = ((0.2, 1.137), (1.4, 2.25), (2.6, 3.731))


def test_the_deferred_cut_leaves_sound_probes_and_a_note(tmp_path):
    src = clip(tmp_path)
    plain = apply_cuts(edl_of(*CUTS), src, tmp_path / "plain.mp4")
    assert load_deferred(plain) is None

    cut = apply_cuts(edl_of(*CUTS), src, tmp_path / "cut.mp4", defer_video=True)
    note = load_deferred(cut)
    assert note is not None and note.src == str(src)
    assert note.segments == [tuple(c) for c in CUTS] and note.fps == 30
    assert (note.width, note.height) == (320, 180)
    # Кадров столько же, сколько дала бы обычная нарезка, а звук — тот же самый:
    # по нему сводится дорожка ролика (`audio_post.build_audio`).
    assert note.frames == frames_of(plain)
    info = probe(cut)
    assert info.has_audio and abs(info.duration - probe(plain).duration) < 0.05
    assert audio_md5(cut) == audio_md5(plain)
    # В файле — пробы для детектора: каждый пятый кадр в его растре.
    assert note.step == 5 and frames_of(cut) == -(-note.frames // note.step)
    assert (info.width, info.height) == (note.proxy_w, note.proxy_h)
    assert Path(note.thumbs).stat().st_size == note.frames * note.thumb_w * note.thumb_h


def test_an_ordinary_cut_drops_a_stale_note(tmp_path):
    """Та же папка, второй вызов без флага: кроп не должен принять настоящую
    нарезку за отложенную и полезть в исходник."""
    src = clip(tmp_path)
    cut = apply_cuts(edl_of(*CUTS), src, tmp_path / "cut.mp4", defer_video=True)
    assert deferred_path(cut).is_file()
    apply_cuts(edl_of(*CUTS), src, cut)
    assert load_deferred(cut) is None and (probe(cut).width, probe(cut).height) == (320, 180)


def test_a_note_without_its_files_is_an_error_not_a_silent_fallback(tmp_path):
    src = clip(tmp_path)
    cut = apply_cuts(edl_of(*CUTS), src, tmp_path / "cut.mp4", defer_video=True)
    Path(load_deferred(cut).thumbs).unlink()
    with pytest.raises(RuntimeError):
        load_deferred(cut)


def test_the_cut_graph_feeds_the_crop_filter():
    note = DeferredCut(
        src="s.mp4", segments=[(0.0, 1.0), (2.0, 3.5)], fps=30, width=1920, height=1080,
        frames=75, step=5, proxy_w=1138, proxy_h=640, thumbs="t", thumb_w=32, thumb_h=18,
    )
    graph = note.graph(video="[vcut]")
    # Звук участвует в склейке (сетка кусков), но наружу не выходит.
    assert "concat=n=2:v=1:a=1[vc][ac]" in graph and "[ac]anullsink" in graph
    assert graph.endswith("[vc]fps=30,format=yuv420p[vcut]")
    seg = Segment(0.0, 2.5, "wide", 608, 1080, [0.0], [100], [0])
    vf = build_crop_filter(
        [seg], frame_w=1920, frame_h=1080, out_w=1080, out_h=1920, source="[vcut]"
    )
    assert vf.startswith("[vcut]crop@c0=") and "[0:v]" not in vf


@pytest.mark.parametrize("size", ["320x180", "180x320"])
def test_cut_and_crop_in_one_pass_give_the_same_clip(tmp_path, monkeypatch, size):
    """Горизонтальный вход — окно кропа уже кадра; вертикальный — застывшее окно."""

    class Centered:
        """Лицо в одной и той же точке кадра, какого бы размера он ни пришёл."""

        name = "test"
        seen: list[tuple[int, int]] = []

        def detect(self, frame):
            h, w = frame.shape[:2]
            self.seen.append((w, h))
            return [Detection(x=0.4 * w, y=0.45 * h, score=0.9, area=0.01 * w * h,
                              w=0.1 * w, h=0.1 * h)]

    monkeypatch.setattr("src.pipeline.crop.make_detector", Centered)
    src = clip(tmp_path, size=size)
    made = {}
    for name, defer in (("old", False), ("new", True)):
        work = tmp_path / name
        work.mkdir()
        cut = apply_cuts(edl_of(*CUTS), src, work / "cut.mp4", defer_video=defer)
        out = autocrop(
            cut, work / "vertical.mp4", work_dir=work, out_width=270, out_height=480,
            preset="bold", framing=[(0.0, 10.0, "wide")], track_out=work / "track.json",
        )
        made[name] = out
    old, new = probe(made["old"]), probe(made["new"])
    assert (new.width, new.height, round(new.fps)) == (270, 480, 30)
    assert frames_of(made["new"]) == frames_of(made["old"])
    assert abs(new.duration - old.duration) < 0.05
    assert new.has_audio and audio_md5(made["new"]) == audio_md5(made["old"])
    # Лицо найдено там же: трек в координатах кадра совпадает до долей процента,
    # хотя детектор смотрел уже ужатые пробы, а не кадры нарезки.
    old_pts = json.loads((tmp_path / "old" / "track.json").read_text(encoding="utf-8"))["points"]
    new_pts = json.loads((tmp_path / "new" / "track.json").read_text(encoding="utf-8"))["points"]
    assert abs(len(old_pts) - len(new_pts)) <= 1
    for a, b in zip(old_pts, new_pts):
        assert abs(a["cx"] - b["cx"]) < 0.01 and abs(a["cy"] - b["cy"]) < 0.01
    assert len(set(Centered.seen)) == 1, "растр детектора один на обоих путях"
