"""Лишние дорожки исходника снимаются на входе монтажа (`probe.clean_source`).

Прод, 06–07.12.2026: три ролика с iPhone упали на «Кадрирую 9:16» — рядом с
обычным звуком лежала дорожка `apac` и шесть служебных `mebx`, а этап копировал
в mp4 весь звук. 09.12 тот же человек пришёл с тем же файлом в третий раз.
Этапы починили по одному (`test_audio_streams.py`); здесь — страховка для всех
этапов разом: дальше первого шага лишнее не доходит.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.core.proc import ffmpeg, run
from src.pipeline.probe import clean_source, main_streams, probe


def _streams(path: Path) -> list[str]:
    out = run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name",
               "-of", "csv=p=0", str(path)])
    return [line.strip() for line in out.splitlines() if line.strip()]


def crowded(path: Path, *, rotate: int = 0) -> Path:
    """Видео, звук, второй звук (µ-law: mp4 копией не принимает) и субтитры."""
    srt = path.with_suffix(".srt")
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nпривет\n", encoding="utf-8")
    pre = ["-display_rotation:v:0", str(rotate)] if rotate else []
    tmp = path.with_name("plain" + path.suffix)
    ffmpeg([
        "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=8000",
        "-i", str(srt),
        "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:s", "-t", "2",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a:0", "aac", "-c:a:1", "pcm_mulaw", "-c:s", "mov_text", str(tmp),
    ])
    if not rotate:
        tmp.rename(path)
        return path
    # Поворот ставится на входе копией — так его пишет телефон.
    ffmpeg([*pre, "-i", str(tmp), "-map", "0", "-c", "copy", str(path)])
    return path


def test_main_streams_skip_what_ffmpeg_cannot_read():
    """Звук `apac` раньше aac и обложка раньше видео не становятся «главными»."""
    streams = [
        {"index": 0, "codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}},
        {"index": 1, "codec_type": "audio", "codec_name": "unknown"},
        {"index": 2, "codec_type": "video", "codec_name": "h264", "disposition": {"attached_pic": 0}},
        {"index": 3, "codec_type": "audio", "codec_name": "aac"},
        {"index": 4, "codec_type": "data", "codec_name": "unknown"},
    ]
    video, audio = main_streams(streams)
    assert (video["index"], audio["index"]) == (2, 3)


def test_fps_ignores_the_last_frame_jitter_of_a_copy():
    """Файл с iPhone и его копия без пересжатия читаются одной частотой."""
    from src.pipeline.probe import _fps

    assert _fps({"avg_frame_rate": "347600/11587", "r_frame_rate": "30/1"}) == 30.0  # исходник
    assert _fps({"avg_frame_rate": "521400/17371", "r_frame_rate": "30/1"}) == 30.0  # копия
    assert _fps({"avg_frame_rate": "30000/1001", "r_frame_rate": "30000/1001"}) == 29.97
    # Переменная частота остаётся средней: номинал у неё ни при чём.
    assert _fps({"avg_frame_rate": "298/10", "r_frame_rate": "120/1"}) == 29.8
    assert _fps({"avg_frame_rate": "0/0", "r_frame_rate": "25/1"}) == 25.0


def test_main_streams_fall_back_to_the_first_one():
    """Годной дорожки нет — берётся первая: упасть с ошибкой лучше, чем потерять звук."""
    streams = [
        {"index": 0, "codec_type": "video", "codec_name": "h264"},
        {"index": 1, "codec_type": "audio", "codec_name": "unknown"},
    ]
    assert main_streams(streams)[1]["index"] == 1
    assert main_streams([{"index": 0, "codec_type": "audio", "codec_name": "aac"}])[0] is None


@pytest.mark.slow
def test_extra_tracks_are_dropped_without_reencoding(tmp_path):
    src = crowded(tmp_path / "src.mov")
    assert _streams(src) == ["h264,video", "aac,audio", "pcm_mulaw,audio", "mov_text,subtitle"]

    out = clean_source(src, tmp_path)
    assert out != src and out.parent == tmp_path
    assert _streams(out) == ["h264,video", "aac,audio"]
    before, after = probe(src), probe(out)
    assert (after.width, after.height, after.has_audio) == (before.width, before.height, True)
    assert abs(after.duration - before.duration) < 0.1
    # Тот же этап, что падал на проде: копия всего звука в mp4 теперь собирается.
    ffmpeg(["-i", str(out), "-map", "0:v:0", "-map", "0:a?", "-c", "copy", str(tmp_path / "all.mp4")])


@pytest.mark.slow
def test_rotation_survives_the_cleanup(tmp_path):
    """Вертикальное видео с телефона не ложится набок после перекладки."""
    src = crowded(tmp_path / "src.mov", rotate=90)
    before = probe(src)
    assert before.rotation in (90, 270)
    after = probe(clean_source(src, tmp_path))
    assert (after.width, after.height, after.rotation) == (before.width, before.height, before.rotation)


@pytest.mark.slow
def test_a_plain_file_is_left_alone(tmp_path):
    src = tmp_path / "src.mp4"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=320x240:r=30", "-f", "lavfi", "-i", "sine",
            "-t", "1", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", str(src)])
    assert clean_source(src, tmp_path) == src
    assert sorted(p.name for p in tmp_path.iterdir()) == ["src.mp4"]


def test_an_unreadable_file_is_left_for_probe_to_report(tmp_path):
    src = tmp_path / "broken.mp4"
    src.write_bytes(b"not a video")
    assert clean_source(src, tmp_path) == src
