"""Голос «как с петлички» платным сервисом: ElevenLabs Voice Isolator через fal.

Владелец 09.12.2026 после бесплатной чистки (RNNoise, `audio_post`):
«подключай платный сервис для звука». Сервис оставляет один голос — без
шума, музыки и эха комнаты, — и звучит он близко, как с петлички.

Почему через fal: ключ fal на проде уже есть (на нём работает режиссёр,
`llm_provider = fal`), отдельного аккаунта и ключа не нужно. Цена — $0.10 за
минуту звука (fal, 09.12.2026), ролик до трёх минут — до 30 центов.

Как устроено:
- голос нарезанного ролика уходит сервису одним запросом (mp3 data URI);
- ответ (mp3) декодируется и СДВИГАЕТСЯ к исходнику по взаимной корреляции
  огибающих: у mp3 есть задержка кодека, а субтитры и губы стоят на времени
  исходника. Сдвиг больше `MAX_LAG` — ответ не тот, берётся обычный звук;
- готовая дорожка ложится в кеш по содержимому звука: повторная сборка того
  же ролика (перерендер в другой теме) не платит второй раз.

Любой сбой — `None`, и звук собирается как раньше (`audio_post.build_audio`).
"""

from __future__ import annotations

import base64
import hashlib
import logging
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

from src.core.config import Settings, settings as default_settings
from src.core.proc import ffmpeg

log = logging.getLogger(__name__)

FAL_ISOLATE_URL = "https://fal.run/fal-ai/elevenlabs/audio-isolation"
PRICE_PER_MIN = 0.10  # $, fal, 09.12.2026
# Звук, что уходит сервису: моно mp3. 128 кбит/с на голос — без слышимых
# потерь, а ролик в три минуты — 2.9 МБ (3.8 МБ в base64): один запрос.
SEND_BITRATE = "128k"
# Сколько ждём ответ. Сервис обрабатывает минуту звука за секунды-десятки
# секунд; дольше — что-то не так, ролик важнее.
TIMEOUT = 240.0
# Сдвиг ответа относительно исходника, дальше которого не верим: это уже не
# задержка кодека, а другой звук.
MAX_LAG = 0.25
_ENV_RATE = 1000  # Гц огибающей для поиска сдвига: точность — миллисекунда
SAMPLE_RATE = 48_000
# Кеш нужен на перерендер того же ролика, а не навсегда: минута — 5.5 МБ.
CACHE_DAYS = 3.0


def enabled(cfg: Settings | None = None) -> bool:
    cfg = cfg or default_settings
    return cfg.voice_ai == "fal" and bool((cfg.fal_api_key or "").strip())


def cache_path(audio_key: str, cfg: Settings) -> Path:
    return Path(cfg.work_dir) / "voice-ai-cache" / f"{audio_key}.wav"


def prune_cache(cfg: Settings, *, now: float | None = None) -> int:
    """Убрать из кеша дорожки старше `CACHE_DAYS`; вернуть, сколько убрано."""
    folder = Path(cfg.work_dir) / "voice-ai-cache"
    if not folder.is_dir():
        return 0
    edge = (time.time() if now is None else now) - CACHE_DAYS * 86400
    gone = 0
    for f in folder.iterdir():
        try:
            if f.is_file() and f.stat().st_mtime < edge:
                f.unlink()
                gone += 1
        except OSError:
            continue
    return gone


def _decode_mono(src: Path, dst: Path, *, start: float = 0.0) -> Path:
    """Звук файла → моно WAV 48 кГц (с `start` секунд, если сдвиг положительный)."""
    args = ["-y", "-v", "error"]
    if start > 0:
        args += ["-ss", f"{start:.4f}"]
    ffmpeg([*args, "-i", str(src), "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
            "-c:a", "pcm_s16le", str(dst)], timeout=600)
    return dst


def _read(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as f:
        data = np.frombuffer(f.readframes(f.getnframes()), np.int16).astype(np.float32)
    return data / 32768.0


def _envelope(x: np.ndarray) -> np.ndarray:
    step = SAMPLE_RATE // _ENV_RATE
    n = len(x) // step
    env = np.abs(x[: n * step]).reshape(n, step).mean(1)
    return env - env.mean()


def find_lag(original: np.ndarray, cleaned: np.ndarray) -> float | None:
    """На сколько секунд `cleaned` опаздывает относительно `original`.

    Взаимная корреляция огибающих (1 кГц) по первым 60 с. `None` — сходства нет:
    ответ сервиса не про этот звук.
    """
    a = _envelope(original[: SAMPLE_RATE * 60])
    b = _envelope(cleaned[: SAMPLE_RATE * 60])
    if len(a) < _ENV_RATE or len(b) < _ENV_RATE:
        return None
    reach = int(MAX_LAG * 2 * _ENV_RATE)
    # Окно с отступом `reach` с обеих сторон: при любом сдвиге оно целиком
    # внутри обоих сигналов.
    n = min(len(a), len(b)) - 2 * reach
    if n <= _ENV_RATE // 2:
        return None
    best, best_lag = -1.0, 0
    for lag in range(-reach, reach + 1):
        x = a[reach : reach + n]
        y = b[reach + lag : reach + lag + n]
        denom = float(np.linalg.norm(x) * np.linalg.norm(y))
        if denom <= 0:
            continue
        score = float(np.dot(x, y)) / denom
        if score > best:
            best, best_lag = score, lag
    if best < 0.5:
        return None
    return best_lag / _ENV_RATE


def _post(data_uri: str, key: str) -> str | None:
    """Один запрос к сервису → ссылка на очищенный звук или None."""
    import httpx

    r = httpx.post(
        FAL_ISOLATE_URL,
        json={"audio_url": data_uri},
        headers={"Authorization": f"Key {key}", "Content-Type": "application/json"},
        timeout=TIMEOUT,
    )
    if r.status_code != 200:
        log.warning("голос ИИ: сервис ответил %s: %s", r.status_code, r.text[:300])
        return None
    url = ((r.json() or {}).get("audio") or {}).get("url")
    return url if isinstance(url, str) and url.startswith("http") else None


def _download(url: str, dst: Path) -> Path:
    import httpx

    with httpx.stream("GET", url, timeout=TIMEOUT, follow_redirects=True) as r:
        r.raise_for_status()
        with dst.open("wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)
    return dst


def isolate_voice(video: str | Path, cfg: Settings | None = None) -> tuple[Path, float] | None:
    """Голос ролика без шума и эха → (WAV 48 кГц моно на времени исходника, цена $).

    Цена 0.0 — дорожка из кеша. `None` — сервис выключен, нет ключа или сбой:
    звук собирается обычной чисткой.
    """
    cfg = cfg or default_settings
    if not enabled(cfg):
        return None
    video = Path(video)
    tmp = Path(tempfile.mkdtemp(prefix="reelbot-voice-ai-"))
    try:
        original = _decode_mono(video, tmp / "original.wav")
        raw = _read(original)
        seconds = len(raw) / SAMPLE_RATE
        if seconds < 0.5:
            return None
        if seconds > cfg.voice_ai_max_minutes * 60:
            log.info("голос ИИ: ролик %.0f с длиннее потолка — обычная чистка", seconds)
            return None
        key = hashlib.sha1(raw.tobytes()).hexdigest()[:24]
        cached = cache_path(key, cfg)
        if cached.exists() and cached.stat().st_size > 1024:
            log.info("голос ИИ: дорожка из кеша (%s)", cached.name)
            return cached, 0.0

        sent = tmp / "send.mp3"
        ffmpeg(["-y", "-v", "error", "-i", str(original), "-c:a", "libmp3lame",
                "-b:a", SEND_BITRATE, str(sent)], timeout=600)
        data_uri = "data:audio/mpeg;base64," + base64.b64encode(sent.read_bytes()).decode("ascii")
        url = _post(data_uri, cfg.fal_api_key.strip())
        if not url:
            return None
        cost = round(seconds / 60.0 * PRICE_PER_MIN, 4)
        answer = _download(url, tmp / "answer.bin")
        decoded = _read(_decode_mono(answer, tmp / "answer.wav"))
        lag = find_lag(raw, decoded)
        if lag is None:
            log.warning("голос ИИ: ответ не совпал со звуком ролика — обычная чистка")
            return None
        # Опаздывает — срезаем начало; спешит — подкладываем тишину спереди.
        if lag > 0:
            decoded = decoded[int(round(lag * SAMPLE_RATE)):]
        elif lag < 0:
            decoded = np.concatenate([np.zeros(int(round(-lag * SAMPLE_RATE)), np.float32), decoded])
        # Длина — ровно как у исходника: дорожка ложится на тот же таймлайн.
        if len(decoded) < len(raw):
            decoded = np.concatenate([decoded, np.zeros(len(raw) - len(decoded), np.float32)])
        decoded = decoded[: len(raw)]
        cached.parent.mkdir(parents=True, exist_ok=True)
        prune_cache(cfg)
        part = cached.with_suffix(".part")
        with wave.open(str(part), "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(SAMPLE_RATE)
            f.writeframes((np.clip(decoded, -1.0, 1.0) * 32767).astype(np.int16).tobytes())
        part.replace(cached)
        log.info("голос ИИ: дорожка готова — %.0f с, сдвиг %+.3f с, $%.3f", seconds, lag, cost)
        return cached, cost
    except Exception as err:  # noqa: BLE001 — платный звук необязателен, ролик важнее
        log.warning("голос ИИ не сработал (%s: %s) — обычная чистка", type(err).__name__, err)
        return None
    finally:
        for p in tmp.glob("*"):
            p.unlink(missing_ok=True)
        tmp.rmdir()
