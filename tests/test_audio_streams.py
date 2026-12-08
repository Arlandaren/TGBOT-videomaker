"""Исходник с лишней звуковой дорожкой.

Прод, 06–07.12.2026: три ролика подряд упали на «Кадрирую 9:16». iPhone пишет
рядом с обычным звуком вторую дорожку (`apac`, пространственный звук); этапы
копировали в mp4 ВСЕ дорожки (`-map 0:a?`), а эту mp4 копией не принимает —
ffmpeg выходил с кодом 234. В ролик идёт только первая дорожка.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.core.proc import ffmpeg, run


def two_tracks(path: Path) -> Path:
    """Видео с двумя дорожками звука; вторую (µ-law) mp4 копией не принимает."""
    ffmpeg([
        "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=8000",
        "-map", "0:v", "-map", "1:a", "-map", "2:a", "-t", "2",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a:0", "aac", "-c:a:1", "pcm_mulaw", str(path),
    ])
    return path


def audio_codecs(path: Path) -> list[str]:
    out = run(["ffprobe", "-v", "error", "-select_streams", "a",
               "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(path)])
    return out.split()


@pytest.mark.slow
def test_the_fixture_breaks_a_blind_copy(tmp_path):
    """Сама причина: копия всех дорожек такого файла в mp4 не собирается."""
    from src.core.proc import ProcError

    src = two_tracks(tmp_path / "src.mov")
    assert audio_codecs(src) == ["aac", "pcm_mulaw"]
    with pytest.raises(ProcError):
        ffmpeg(["-i", str(src), "-map", "0:v:0", "-map", "0:a?", "-c", "copy",
                str(tmp_path / "all.mp4")])


@pytest.mark.slow
def test_autocrop_takes_only_the_first_audio_track(tmp_path):
    from src.pipeline.crop import autocrop
    from src.pipeline.probe import probe

    src = two_tracks(tmp_path / "src.mov")
    out = autocrop(src, tmp_path / "vertical.mp4", work_dir=tmp_path)
    assert probe(out).has_audio
    assert audio_codecs(out) == ["aac"]


@pytest.mark.slow
def test_fps_conversion_takes_only_the_first_audio_track(tmp_path):
    from src.pipeline.fps import _plain
    from src.pipeline.probe import probe

    src = two_tracks(tmp_path / "src.mov")
    out = _plain(src, tmp_path / "fps.mp4", probe(src), 25)
    assert audio_codecs(out) == ["aac"]


def test_no_stage_copies_every_audio_track():
    """Ни один этап не просит «все дорожки звука» — только первую."""
    root = Path(__file__).resolve().parents[1] / "src" / "pipeline"
    bad = [f"{p.name}:{n}" for p in sorted(root.glob("*.py"))
           for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
           if ':a?"' in line and not line.lstrip().startswith("#")]
    assert bad == []
