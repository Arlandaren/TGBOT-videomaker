"""Голос платным сервисом (`pipeline/voice_ai.py`): без сети и без денег.

Сервис подменён: «ответ» — тот же звук со сдвигом, как его возвращает mp3
с задержкой кодека. Проверяется, что дорожка встаёт на время исходника, что
повторная сборка берёт её из кеша и что любой сбой — обычная чистка.
"""

from __future__ import annotations

import os
import time
import wave

import numpy as np
import pytest

from src.core.config import settings as default_settings
from src.core.proc import ffmpeg
from src.pipeline import voice_ai

RATE = voice_ai.SAMPLE_RATE


def _speechlike(seconds: float, seed: int = 1) -> np.ndarray:
    """Шум с «слогами»: огибающая неровная, сдвиг по ней находится однозначно."""
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    syll = np.repeat(rng.random(int(seconds * 8) + 1) > 0.4, RATE // 8)[:n]
    return (rng.standard_normal(n) * 0.2 * syll).astype(np.float32)


def _write(path, x: np.ndarray):
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(RATE)
        f.writeframes((np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes())
    return path


def _cfg(tmp_path, **kw):
    base = dict(voice_ai="fal", fal_api_key="test-key", work_dir=tmp_path / "work")
    base.update(kw)
    return default_settings.model_copy(update=base)


def test_off_without_a_key_or_when_switched_off(tmp_path):
    assert voice_ai.enabled(_cfg(tmp_path))
    assert not voice_ai.enabled(_cfg(tmp_path, fal_api_key=""))
    assert not voice_ai.enabled(_cfg(tmp_path, voice_ai="off"))
    assert voice_ai.isolate_voice(tmp_path / "нет.mp4", _cfg(tmp_path, voice_ai="off")) is None


@pytest.mark.parametrize("lag", [0.0, 0.05, -0.03])
def test_the_lag_of_the_answer_is_found(lag):
    x = _speechlike(8.0)
    shift = int(abs(lag) * RATE)
    y = np.concatenate([np.zeros(shift, np.float32), x]) if lag > 0 else x[shift:]
    assert voice_ai.find_lag(x, y) == pytest.approx(lag, abs=0.002)


def test_a_foreign_answer_has_no_lag():
    assert voice_ai.find_lag(_speechlike(8.0, seed=1), _speechlike(8.0, seed=2)) is None


@pytest.fixture
def fake_service(tmp_path, monkeypatch):
    """Сервис, который возвращает тот же звук с опозданием 40 мс (как mp3)."""
    calls = []

    def post(data_uri, key):
        assert data_uri.startswith("data:audio/mpeg;base64,")
        calls.append(key)
        return "https://fal.media/answer.mp3"

    def download(url, dst):
        src = tmp_path / "sent.wav"
        x = voice_ai._read(src)
        late = np.concatenate([np.zeros(int(0.04 * RATE), np.float32), x])
        _write(tmp_path / "late.wav", late)
        ffmpeg(["-y", "-v", "error", "-i", str(tmp_path / "late.wav"), "-c:a", "pcm_s16le",
                "-f", "wav", str(dst)], timeout=60)
        return dst

    monkeypatch.setattr(voice_ai, "_post", post)
    monkeypatch.setattr(voice_ai, "_download", download)
    return calls


def test_the_clean_track_lands_on_the_source_timeline_and_is_cached(tmp_path, fake_service):
    x = _speechlike(6.0)
    _write(tmp_path / "sent.wav", x)
    cfg = _cfg(tmp_path)
    got = voice_ai.isolate_voice(tmp_path / "sent.wav", cfg)
    assert got is not None
    path, cost = got
    assert cost == pytest.approx(6.0 / 60 * voice_ai.PRICE_PER_MIN, abs=1e-3)
    y = voice_ai._read(path)
    assert len(y) == len(x)
    assert voice_ai.find_lag(x, y) == pytest.approx(0.0, abs=0.002)
    assert fake_service == ["test-key"]

    again = voice_ai.isolate_voice(tmp_path / "sent.wav", cfg)
    assert again == (path, 0.0)
    assert fake_service == ["test-key"], "перерендер не платит второй раз"


def test_any_failure_falls_back(tmp_path, monkeypatch):
    _write(tmp_path / "sent.wav", _speechlike(4.0))

    def boom(*a, **k):
        raise RuntimeError("сеть упала")

    monkeypatch.setattr(voice_ai, "_post", boom)
    assert voice_ai.isolate_voice(tmp_path / "sent.wav", _cfg(tmp_path)) is None
    monkeypatch.setattr(voice_ai, "_post", lambda uri, key: None)
    assert voice_ai.isolate_voice(tmp_path / "sent.wav", _cfg(tmp_path)) is None


def test_a_long_video_is_not_sent(tmp_path, monkeypatch):
    _write(tmp_path / "sent.wav", _speechlike(4.0))
    monkeypatch.setattr(voice_ai, "_post", lambda uri, key: pytest.fail("ушло сервису"))
    assert voice_ai.isolate_voice(tmp_path / "sent.wav", _cfg(tmp_path, voice_ai_max_minutes=0.05)) is None


def test_old_cache_is_pruned(tmp_path):
    cfg = _cfg(tmp_path)
    folder = cfg.work_dir / "voice-ai-cache"
    folder.mkdir(parents=True)
    old, new = folder / "old.wav", folder / "new.wav"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    week_ago = time.time() - 7 * 86400
    os.utime(old, (week_ago, week_ago))
    assert voice_ai.prune_cache(cfg) == 1
    assert not old.exists() and new.exists()
