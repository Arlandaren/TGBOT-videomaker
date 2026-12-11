"""Рабочая копия тяжёлого исходника (`pipeline/light.py`).

Обещание: тяжёлый (4K) исходник один раз пересжимается в лёгкую копию, и
дальше монтаж читает её; звук в копии тот же, длина та же; не собралась —
ролик идёт по исходнику, как раньше.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from src.core.config import settings
from src.pipeline import light as light_mod
from src.pipeline.cut import apply_cuts, load_deferred
from src.pipeline.light import (
    LIGHT_HEADROOM, _command, light_enabled, light_fps, light_size, make_light, plan_light,
)
from src.pipeline.probe import MediaInfo, probe
from tests.test_cut_deferred import CUTS, audio_md5, clip, edl_of, frames_of


def info_of(
    width: int, height: int, *, fps: float = 30.0, duration: float = 60.0, transfer: str = "",
) -> MediaInfo:
    return MediaInfo(
        path="x.mp4", duration=duration, width=width, height=height, fps=fps,
        has_audio=True, audio_channels=2, audio_rate=48000, rotation=0,
        video_codec="hevc", bitrate=0, transfer=transfer,
    )


# ------------------------------------------------------------------ размер


def test_vertical_4k_gets_a_copy_with_headroom_over_the_reel_frame():
    w, h = light_size(info_of(2160, 3840), 1080, 1920)  # type: ignore[misc]
    assert (w, h) == (1436, 2554)
    assert w % 2 == 0 and h % 2 == 0
    # Запас: окно укрупнения до 1.33× берётся из копии без растягивания.
    assert w >= 1080 * LIGHT_HEADROOM - 2 and h >= 1920 * LIGHT_HEADROOM - 2
    assert abs(w / h - 2160 / 3840) < 0.002


@pytest.mark.parametrize("size", [(1080, 1920), (1920, 1080), (1440, 2560), (720, 1280)])
def test_ordinary_footage_is_read_as_it_is(size):
    assert light_size(info_of(*size), 1080, 1920) is None


def test_horizontal_4k_is_left_alone_the_vertical_window_needs_its_whole_height():
    assert light_size(info_of(3840, 2160), 1080, 1920) is None


def test_a_broken_probe_never_asks_for_a_copy():
    assert light_size(info_of(0, 0), 1080, 1920) is None
    assert light_size(info_of(2160, 3840), 0, 0) is None


def test_the_copy_drops_frames_the_reel_would_drop_anyway():
    capped = settings.model_copy(update={"output_fps": 0, "output_fps_max": 30})
    assert light_fps(info_of(2160, 3840, fps=59.94), capped) == 30
    assert light_fps(info_of(2160, 3840, fps=29.97), capped) is None
    as_shot = settings.model_copy(update={"output_fps": 0, "output_fps_max": 0})
    assert light_fps(info_of(2160, 3840, fps=60.0), as_shot) is None
    # Ролик просили в 60 к/с, а снят в 30: копия кадров не добавляет.
    smooth = settings.model_copy(update={"output_fps": 60})
    assert light_fps(info_of(2160, 3840, fps=30.0), smooth) is None


def test_the_switch_turns_the_copy_off(monkeypatch, tmp_path):
    info = info_of(2160, 3840)
    assert light_enabled()
    assert plan_light(tmp_path / "a.mp4", tmp_path / "light.mp4", info, settings) is not None
    monkeypatch.setenv("LIGHT_SOURCE", "0")
    assert not light_enabled()
    assert plan_light(tmp_path / "a.mp4", tmp_path / "light.mp4", info, settings) is None


def test_light_footage_asks_for_nothing(tmp_path):
    assert plan_light(tmp_path / "a.mp4", tmp_path / "light.mp4", info_of(1080, 1920), settings) is None
    assert make_light(tmp_path / "a.mp4", tmp_path / "light.mp4", info_of(1080, 1920), settings) is None


# ------------------------------------------------------------------ HDR


@pytest.mark.parametrize("transfer", ["arib-std-b67", "smpte2084"])
def test_light_hdr_footage_still_gets_a_copy_of_the_same_frame(tmp_path, transfer):
    """Айфон снимает и 1080p в HDR: копия нужна ради цвета, а не ради скорости."""
    light = plan_light(tmp_path / "a.mp4", tmp_path / "light.mp4",
                       info_of(1080, 1920, transfer=transfer), settings)
    assert light is not None
    assert light.size == (1080, 1920)
    assert light.hdr == transfer


def test_heavy_hdr_footage_is_shrunk_and_tonemapped_in_one_pass(tmp_path):
    light = plan_light(tmp_path / "a.mp4", tmp_path / "light.mp4",
                       info_of(2160, 3840, transfer="arib-std-b67"), settings)
    assert light is not None and light.size == (1436, 2554) and light.hdr == "arib-std-b67"


def test_ordinary_colour_is_not_tonemapped(tmp_path):
    light = plan_light(tmp_path / "a.mp4", tmp_path / "light.mp4",
                       info_of(2160, 3840, transfer="bt709"), settings)
    assert light is not None and light.hdr == ""
    cmd = _command(Path("a.mp4"), Path("b.mp4"), (1436, 2554), None)
    assert "tonemap" not in " ".join(cmd)


def test_the_hdr_switch_leaves_light_hdr_footage_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("HDR_TONEMAP", "0")
    info = info_of(1080, 1920, transfer="arib-std-b67")
    assert plan_light(tmp_path / "a.mp4", tmp_path / "light.mp4", info, settings) is None
    heavy = plan_light(tmp_path / "a.mp4", tmp_path / "light.mp4",
                       info_of(2160, 3840, transfer="arib-std-b67"), settings)
    assert heavy is not None and heavy.hdr == ""


def test_the_hdr_copy_shrinks_first_and_is_tagged_as_ordinary_colour():
    cmd = _command(Path("a.mp4"), Path("b.mp4"), (1436, 2554), 30, hdr="arib-std-b67")
    chain = cmd[cmd.index("-vf") + 1]
    # Уменьшение — до перевода цвета: float на 4K втрое дольше.
    assert chain.index("scale=1436:2554") < chain.index("tin=arib-std-b67") < chain.index("tonemap=hable")
    assert chain.endswith("format=yuv420p")
    assert cmd[cmd.index("-color_trc") + 1] == "bt709"


# ------------------------------------------------------------------ сборка


@pytest.fixture
def small_is_heavy(monkeypatch):
    """Порог «тяжёлого» опущен: настоящие 4K в тестах гонять незачем."""
    monkeypatch.setattr(light_mod, "LIGHT_MIN_PIXELS", 100 * 100)
    return settings.model_copy(update={"render_width": 90, "render_height": 160})


def test_the_copy_is_smaller_and_keeps_the_length_and_the_sound(tmp_path, small_is_heavy):
    src = clip(tmp_path, size="360x640")
    info = probe(src)
    made = make_light(src, tmp_path / "work" / "light.mp4", info, small_is_heavy)
    assert made is not None
    path, got = made
    assert path.is_file()
    assert (got.width, got.height) == light_size(info, 90, 160) == (120, 212)
    assert abs(got.duration - info.duration) < 0.05
    assert frames_of(path) == frames_of(src)
    # Звук перенесён как есть: времена слов посчитаны по звуку исходника.
    assert audio_md5(path) == audio_md5(src)


def test_a_60_fps_source_is_copied_at_the_reel_rate(tmp_path, small_is_heavy):
    src = clip(tmp_path, size="360x640", rate=60, seconds=2)
    cfg = small_is_heavy.model_copy(update={"output_fps": 0, "output_fps_max": 30})
    made = make_light(src, tmp_path / "light.mp4", probe(src), cfg)
    assert made is not None
    assert round(made[1].fps) == 30
    assert abs(frames_of(made[0]) - 60) <= 1
    assert abs(made[1].duration - 2.0) < 0.05


def _hlg_clip(tmp_path: Path) -> Path:
    """Клип с меткой HLG, как у айфона (картинка та же, метка цвета — HDR)."""
    plain = clip(tmp_path, size="180x320", seconds=2)
    hdr = tmp_path / "hlg.mp4"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-v", "error", "-y", "-i", str(plain),
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
         "-color_primaries", "bt2020", "-color_trc", "arib-std-b67", "-colorspace", "bt2020nc",
         "-c:a", "copy", str(hdr)],
        check=True,
    )
    return hdr


def _has_zscale() -> bool:
    out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    return " zscale " in out and " tonemap " in out


@pytest.mark.skipif(not _has_zscale(), reason="ffmpeg без zscale/tonemap")
def test_an_hdr_source_comes_out_in_ordinary_colour(tmp_path):
    src = _hlg_clip(tmp_path)
    info = probe(src)
    assert info.is_hdr and info.transfer == "arib-std-b67"
    made = make_light(src, tmp_path / "light.mp4", info, settings)
    assert made is not None
    path, got = made
    assert not got.is_hdr and got.transfer == "bt709"
    assert (got.width, got.height) == (180, 320)
    assert abs(got.duration - info.duration) < 0.05
    assert audio_md5(path) == audio_md5(src)


def test_a_rotated_source_comes_out_upright(tmp_path, small_is_heavy):
    """Айфон пишет 3840×2160 с поворотом в метаданных: у копии кадр уже стоит."""
    flat = clip(tmp_path, size="640x360")
    turned = tmp_path / "turned.mp4"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-v", "error", "-y", "-display_rotation", "90",
         "-i", str(flat), "-c", "copy", str(turned)],
        check=True,
    )
    info = probe(turned)
    assert (info.width, info.height) == (360, 640) and info.rotation in (90, 270)
    made = make_light(turned, tmp_path / "light.mp4", info, small_is_heavy)
    assert made is not None
    assert (made[1].width, made[1].height) == (120, 212)
    assert made[1].rotation == 0


def test_the_cut_reads_the_copy_like_any_source(tmp_path, small_is_heavy, monkeypatch):
    monkeypatch.setenv("CUT_DEFER", "1")
    src = clip(tmp_path, size="360x640")
    path, info = make_light(src, tmp_path / "light.mp4", probe(src), small_is_heavy)  # type: ignore[misc]
    cut = apply_cuts(edl_of(*CUTS), path, tmp_path / "cut.mp4", info=info, defer_video=True)
    note = load_deferred(cut)
    assert note is not None
    assert Path(note.src) == path and (note.width, note.height) == (120, 212)
    # Звук нарезки — тот же, что дала бы нарезка исходника.
    plain = apply_cuts(edl_of(*CUTS), src, tmp_path / "plain" / "cut.mp4", defer_video=True)
    assert abs(probe(cut).duration - probe(plain).duration) < 0.03


# ------------------------------------------------------------------ сбои


def test_a_source_that_does_not_decode_falls_back_to_itself(tmp_path, small_is_heavy, caplog):
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video at all")
    with caplog.at_level("WARNING"):
        made = make_light(broken, tmp_path / "light.mp4", info_of(360, 640, duration=4.0), small_is_heavy)
    assert made is None
    assert not (tmp_path / "light.mp4").exists()
    assert "пойдёт по исходнику" in caplog.text


def test_a_copy_of_the_wrong_length_is_thrown_away(tmp_path, small_is_heavy, caplog):
    src = clip(tmp_path, size="360x640")
    info = probe(src)
    lied = MediaInfo(**{**info.to_dict(), "duration": info.duration + 5.0})
    with caplog.at_level("WARNING"):
        assert make_light(src, tmp_path / "light.mp4", lied, small_is_heavy) is None
    assert not (tmp_path / "light.mp4").exists()
    assert "длина" in caplog.text


def test_stop_kills_a_copy_nobody_waits_for(tmp_path, small_is_heavy):
    src = clip(tmp_path, size="360x640", seconds=30)
    light = plan_light(src, tmp_path / "light.mp4", probe(src), small_is_heavy)
    assert light is not None
    light.start()
    proc = light._proc
    assert proc is not None
    light.stop()
    deadline = time.monotonic() + 10
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert proc.poll() is not None
    assert not (tmp_path / "light.mp4").exists()
    light.stop()  # второй раз — безвредно


def test_wait_can_be_asked_twice(tmp_path, small_is_heavy):
    src = clip(tmp_path, size="360x640")
    light = plan_light(src, tmp_path / "light.mp4", probe(src), small_is_heavy)
    assert light is not None
    light.start()
    first = light.wait()
    assert first is not None and light.wait() == first
    light.stop()
    assert first[0].is_file()  # готовую копию `stop` не трогает


# ------------------------------------------------------------------ в сборке


class FakeLight:
    """Двойник копии: помнит, что с ним делали, и отдаёт заранее заданный итог."""

    def __init__(self, result):
        self.result = result
        self.calls: list[str] = []
        self.seconds = 1.5

    def start(self) -> None:
        self.calls.append("start")

    def wait(self):
        self.calls.append("wait")
        return self.result

    def stop(self) -> None:
        self.calls.append("stop")


@pytest.fixture
def job(tmp_path, monkeypatch):
    """Сборка с двойниками тяжёлых этапов (`tests/test_worker_loop.py`): тут
    важно одно — какой файл уходит в нарезку."""
    import shutil

    from src.pipeline.asr import ASRResult
    from tests.test_worker_loop import edl_of as whole_edl

    edl = whole_edl()
    src = tmp_path / "src.mp4"
    src.write_bytes(b"\0" * 1024)
    copy = tmp_path / "copy.mp4"
    copy.write_bytes(b"\1" * 512)
    heavy = info_of(2160, 3840, duration=12.0)
    cut_from: dict[str, object] = {}

    def fake_apply_cuts(e, s, d, **k):
        cut_from.update(src=Path(s), info=k.get("info"))
        shutil.copy2(s, d)

    def fake_autocrop(s, d, **k):
        shutil.copy2(s, d)
        return d

    async def fake_direct(*a, **k):
        return edl

    async def fake_metadata(*a, **k):
        return None

    async def fake_render(plan, out, **k):
        Path(out).write_bytes(b"\0" * 64)

    monkeypatch.setattr(
        "src.pipeline.job.transcribe",
        lambda *a, **k: ASRResult(words=list(edl.words), language="ru", backend="test", model="—"),
    )
    monkeypatch.setattr("src.pipeline.job.apply_cuts", fake_apply_cuts)
    monkeypatch.setattr("src.pipeline.job.autocrop", fake_autocrop)
    monkeypatch.setattr("src.pipeline.job.probe", lambda *a, **k: heavy)
    monkeypatch.setattr("src.pipeline.job.is_playable", lambda *a, **k: True)
    monkeypatch.setattr("src.pipeline.job.measure_bg_luma", lambda *a, **k: None)
    monkeypatch.setattr("src.pipeline.job.direct", fake_direct)
    monkeypatch.setattr("src.pipeline.job.make_metadata", fake_metadata)
    monkeypatch.setattr("src.pipeline.job.arender_remotion", fake_render)
    cfg = type(settings)(_env_file=None, audio_post_enabled=False)
    return src, copy, heavy, edl, cut_from, cfg, tmp_path / "work"


async def test_the_job_cuts_the_copy_and_reports_the_source(job, monkeypatch):
    from src.pipeline.job import process_video

    src, copy, heavy, _, cut_from, cfg, work = job
    copy_info = info_of(1436, 2554, duration=12.0)
    fake = FakeLight((copy, copy_info))
    asked: list[tuple] = []
    monkeypatch.setattr(
        "src.pipeline.job.plan_light", lambda s, d, i, c: (asked.append((Path(s), Path(d), i)), fake)[1]
    )

    result = await process_video(src, work, preset="pulse", cfg=cfg)

    assert asked == [(src, work / "light.mp4", heavy)]
    # Копия запущена до распознавания, а ждут её только перед нарезкой.
    assert fake.calls == ["start", "wait", "stop"]
    assert cut_from == {"src": copy, "info": copy_info}
    # В отчёте — исходник человека, а не наша копия.
    assert result.info is heavy
    assert result.timings["light"] == 1.5 and "light_wait" in result.timings


async def test_the_job_goes_on_with_the_source_when_the_copy_fails(job, monkeypatch):
    from src.pipeline.job import process_video

    src, _, heavy, _, cut_from, cfg, work = job
    fake = FakeLight(None)
    monkeypatch.setattr("src.pipeline.job.plan_light", lambda *a: fake)

    await process_video(src, work, preset="pulse", cfg=cfg)

    assert cut_from == {"src": src, "info": heavy}
    assert fake.calls == ["start", "wait", "stop"]


async def test_light_footage_never_starts_a_copy(job, monkeypatch):
    from src.pipeline.job import process_video

    src, _, _, _, cut_from, cfg, work = job
    plain = info_of(1080, 1920, duration=12.0)
    monkeypatch.setattr("src.pipeline.job.probe", lambda *a, **k: plain)

    result = await process_video(src, work, preset="pulse", cfg=cfg)

    assert cut_from == {"src": src, "info": plain}
    assert "light" not in result.timings and not (work / "light.mp4").exists()


async def test_a_job_that_dies_early_stops_the_copy(job, monkeypatch):
    from src.pipeline.job import process_video

    src, copy, _, _, cut_from, cfg, work = job
    fake = FakeLight((copy, info_of(1436, 2554, duration=12.0)))
    monkeypatch.setattr("src.pipeline.job.plan_light", lambda *a: fake)

    def no_speech(*a, **k):
        raise RuntimeError("распознавание упало")

    monkeypatch.setattr("src.pipeline.job.transcribe", no_speech)
    with pytest.raises(RuntimeError):
        await process_video(src, work, preset="pulse", cfg=cfg)

    assert fake.calls == ["start", "stop"] and not cut_from


async def test_a_rebuild_from_the_sheet_reads_the_copy_too(job, monkeypatch):
    from src.pipeline.job import process_from_edl

    src, copy, heavy, edl, cut_from, cfg, work = job
    copy_info = info_of(1436, 2554, duration=12.0)
    asked: list[tuple] = []
    monkeypatch.setattr(
        "src.pipeline.job.make_light",
        lambda s, d, i, c: (asked.append((Path(s), Path(d), i)), (copy, copy_info))[1],
    )

    result = await process_from_edl(src, work, edl, cfg=cfg)

    assert asked == [(src, work / "light.mp4", heavy)]
    assert cut_from == {"src": copy, "info": copy_info}
    assert result.info is heavy and "light" in result.timings


async def test_a_rebuild_without_a_copy_reads_the_source(job, monkeypatch):
    from src.pipeline.job import process_from_edl

    src, _, heavy, edl, cut_from, cfg, work = job
    monkeypatch.setattr("src.pipeline.job.make_light", lambda *a: None)

    await process_from_edl(src, work, edl, cfg=cfg)

    assert cut_from == {"src": src, "info": heavy}
