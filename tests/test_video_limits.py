from types import SimpleNamespace

from src.core.config import Settings
from src.core.video_limits import (
    LONG_VIDEO_MAX_MB, MIB, long_profile, long_space_ok, long_video_error,
)
from src.pipeline import join


def test_default_duration_and_long_size_boundaries():
    cfg = Settings(_env_file=None)
    assert cfg.min_video_seconds == 5 and cfg.max_video_seconds == 900
    assert long_video_error(180, 1024 * MIB) is None
    assert long_video_error(180.01, LONG_VIDEO_MAX_MB * MIB) is None
    assert long_video_error(900, LONG_VIDEO_MAX_MB * MIB + 1) == "long_video_size"
    assert long_video_error(900, 1024, SimpleNamespace(width=1080, height=1920, fps=30)) is None
    assert long_video_error(900, 1024, SimpleNamespace(width=2160, height=3840, fps=30)) == "long_video_format"
    assert long_video_error(900, 1024, SimpleNamespace(width=1080, height=1920, fps=60)) == "long_video_format"


def test_long_profile_is_bounded_and_normal_profile_not_changed():
    cfg = Settings(_env_file=None, render_width=1080, render_height=1920,
                   output_fps=60, crop_sample_fps=6, render_concurrency=4)
    assert long_profile(cfg, 180) is cfg
    long = long_profile(cfg, 900)
    assert (long.render_width, long.render_height, long.output_fps) == (720, 1280, 30)
    assert long.crop_sample_fps == 3 and long.render_concurrency == 1
    assert long.result_max_mb == 120 and cfg.render_width == 1080
    small = cfg.model_copy(update={"result_max_mb": 49})
    assert long_profile(small, 900).result_max_mb == 49


def test_space_guard_preserves_reserve(monkeypatch, tmp_path):
    from src.core import video_limits
    monkeypatch.setattr(video_limits.shutil, "disk_usage", lambda p: SimpleNamespace(free=1100 * MIB))
    assert long_space_ok(180, tmp_path)
    assert not long_space_ok(900, tmp_path)  # 500 reserve + 630 scratch
    monkeypatch.setattr(video_limits.shutil, "disk_usage", lambda p: SimpleNamespace(free=1130 * MIB))
    assert long_space_ok(900, tmp_path)


def test_long_join_has_bounded_dimensions_and_encoding(monkeypatch, tmp_path):
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    a.write_bytes(b"a")
    b.write_bytes(b"b")
    info = SimpleNamespace(width=1920, height=1080, fps=30, duration=450, has_audio=True)
    monkeypatch.setattr(join, "probe", lambda p: info)
    calls = []
    monkeypatch.setattr(join, "ffmpeg", lambda args, **kw: calls.append(args))
    join.join_clips([a, b], tmp_path / "out.mp4")
    [args] = calls
    assert "scale=1280:720" in args[args.index("-filter_complex") + 1]
    assert args[args.index("-maxrate") + 1] == "850k"
    assert args[args.index("-r") + 1] == "30"


def test_actual_compressed_fifteen_minute_source_probe(tmp_path):
    """Real tiny encoded 15-minute source, no inference/render/payment."""
    import shutil
    import subprocess
    import pytest
    from src.pipeline.probe import probe
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe unavailable")
    path = tmp_path / "synthetic.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=black:s=16x16:r=1",
                    "-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono",
                    "-t", "900", "-c:v", "libx264", "-preset", "ultrafast",
                    "-threads", "1", "-c:a", "aac", "-b:a", "8k", str(path)],
                   check=True, timeout=45)
    info = probe(path)
    assert info.duration == pytest.approx(900.0, abs=0.1) and info.has_audio
    assert info.duration <= Settings(_env_file=None).max_video_seconds
    assert long_video_error(info.duration, path.stat().st_size, info) is None
