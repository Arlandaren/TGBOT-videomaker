"""Ф2: звуковой пост между нарезкой и рендером. Отдельная дорожка, целиком ffmpeg.

До этой фазы в пайплайне было восемь этапов и ни одного про звук: ролик отдавался
с той громкостью, с какой человек его записал, без подложки и без акцентов.

Что делает этап:

0. чистка голоса и «студийный звук» — срез гула, шумоподавление, де-эссер,
   тембр, компрессия (`voice_clean_filter`, `voice_studio_filter`);
1. `loudnorm` голоса на `preset.audio.target_lufs` — речь ровная по громкости;
2. подложка из `assets/music/` (`preset.audio.music`), зациклённая под длину
   ролика, с фейдами `preset.audio.music_fade_s` на входе и выходе;
3. дакинг подложки под голос через `sidechaincompress` на `preset.audio.duck_db`;
4. `whoosh` на входе картинки и `swish` на резе с укрупнением — из `assets/sfx/`;
5. щелчок клавиши на появлении слов субтитра (`KEY_CLICKS`) — все щелчки ролика
   сводятся заранее в одну дорожку и подмешиваются одним входом.

Результат кладётся в `RenderPlan.audio`; оба рендерера (Remotion и ASS) глушат
звук видео и берут эту дорожку.

Расстановку эффектов делает Python по УЖЕ ГОТОВОМУ монтажу (§0: LLM не решает
того, что однозначно выводится из резов и картинок).

⚠ Музыки в репозитории нет и не будет: чужой трек нельзя положить в продукт, не
разобравшись с лицензией. Свой файл кладут в `assets/music/` (там же README) и
включают строкой `"music": "<имя файла>"` в секции `audio` пресета. Пока файла
нет, этап аккуратно пропускает подложку и дакинг, оставляя loudnorm и эффекты.
Эффекты, наоборот, синтезируются процедурно (розовый шум → полосы → огибающая),
поэтому с лицензией у них чисто, а в репозитории они лежат обычными ассетами.
"""

from __future__ import annotations

import functools
import logging
import math
import os
import re
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from src.core.config import Settings, settings as default_settings
from src.core.edl import EDL, Emphasis, Music, Sfx, Timeline, Word, broll_window, music_gain_db, music_muted
from src.core.preset import Preset, load_preset
from src.core.proc import capture, ffmpeg
from src.pipeline import voice_ai
from src.pipeline.audio import AUDIO_PASS_TIMEOUT, loudnorm_filter, measure_loudness
from src.pipeline.probe import PROBE_TIMEOUT

log = logging.getLogger(__name__)

# Всё сводится к одному формату: иначе amix спорит о раскладке каналов, а
# loudnorm в динамическом режиме отдаёт 192 кГц, которых не ждёт ни один рендерер.
SAMPLE_RATE = 48_000
AFORMAT = f"aformat=sample_fmts=fltp:sample_rates={SAMPLE_RATE}:channel_layouts=stereo"

SFX_WHOOSH = "whoosh"
SFX_SWISH = "swish"
SFX_TICK = "tick"
# Щелчок клавиши: четыре варианта одного звука (чуть разная высота и длина),
# чтобы подряд не звучал один и тот же сэмпл — ухо узнаёт повтор за три щелчка.
SFX_KEYS = ("key1", "key2", "key3", "key4")
MUSIC_SUFFIXES = (".mp3", ".m4a", ".wav", ".ogg", ".opus", ".flac", ".aac")
SFX_SUFFIXES = (".flac", ".wav", ".mp3", ".m4a", ".ogg")
# Whoosh на входе картинки. Выключен по просьбе пользователя (03.12.2026: «убери
# этот фоновый "вжух" когда появляется картинка»): в образце, под который
# подгоняется монтаж, вставка входит молча. Рез с укрупнением звучит как раньше.
BROLL_WHOOSH = False
# Эффекты лежат в репозитории во flac, а не в wav: сжатие тут ни при чём —
# `*.wav` перечислен в .gitignore (туда сыплются временные дорожки джобов), и
# wav-эффект просто не доехал бы до чужой машины. Flac побитово тот же звук.
SFX_ASSET_SUFFIX = ".flac"

# Рез тише картинки: укрупнение — рядовое событие монтажа, картинка — редкое.
SWISH_TRIM_DB = 4.0
# Ближе этого две метки сливаются в кашу; whoosh важнее, swish уступает.
SFX_MIN_GAP_S = 1.0

# Щелчок субтитра. Порог частоты у него СВОЙ и больше общего: `SFX_MIN_GAP_S`
# про «две метки слились в кашу», а здесь задача другая — не превратить ролик в
# стрекот. Блок субтитра живёт 2-3 с, и порог в секунду не проредил бы ничего.
CAPTION_SFX_MIN_GAP_S = 1.5
# Щелчок уходит в тишину ПЕРЕД словом: блок начинается на первом слове, то есть
# ровно на атаке слога — худшее место с точки зрения разборчивости речи.
CAPTION_SFX_LEAD_S = 0.04
# Щелчок на каждом субтитре выключен по просьбе владельца (19.11.2026): нынешний
# шумовой тик режет слух. Звук приятнее пришёл 08.12.2026, и другим путём:
# владелец показал ролики конкурента — «приятный звук местами, когда появляются
# субтитры, будто механическая клавиатура кликает». Это щелчок клавиши
# (`KEY_CLICKS` ниже): свой звук и своя расстановка — по словам, а не по блокам.
# Шумовой тик остаётся выключенным, механизм его цел. Резы (swish) как раньше.
CAPTION_TICKS = False

# Щелчок клавиши на появлении слова субтитра (просьба владельца 08.12.2026, см.
# выше). В разобранном образце он стоит на КАЖДОМ слове первого блока ролика и
# блоков, идущих поверх картинки-вставки, а в остальных блоках одиночный — та же
# расстановка и здесь (`_key_clicks`). Звук синтезирован своим кодом
# (`SFX_PROFILES`), из чужого ролика не взято ни сэмпла.
# Выключить только щелчки, не трогая остальные акценты: `KEY_CLICKS=0` в
# окружении воркера (`key_clicks_enabled`) или константа здесь. Галочка
# «звуковые эффекты» в задании снимает их вместе со всеми акцентами.
KEY_CLICKS = True
# Ближе этого два щелчка сливаются в стрекот: на быстрой речи и там, где блок
# встаёт сразу с несколькими уже сказанными словами, лишние пропускаются.
KEY_MIN_GAP_S = 0.07
# Щелчок сидит ПОД голосом: он должен ощущаться, а не спорить с речью. Эффекты
# нормированы на пик −3 dBFS, `sfx_gain_db` темы −6 — вместе с этой поправкой
# пик щелчка выходит около −25 dBFS, на 20+ дБ ниже пиков голоса при −16 LUFS
# (мерено на миксе: пик голоса −4.5 dBFS, щелчки от −26 до −24).
KEY_TRIM_DB = 16.0
# Щелчки чуть разной громкости (±столько дБ, от номера слова): ровная строчка
# одинаковых ударов звучит как метроном, а не как клавиатура.
KEY_GAIN_SPREAD_DB = 1.0

# Дакинг. sidechaincompress не умеет «убавь ровно на N дБ»: он давит на
# over_db * (1 - 1/ratio), где over_db — насколько ключ выше порога. Порог
# −40 dBFS, а голос после loudnorm живёт ровно на `preset.audio.target_lufs` —
# значит запас над порогом считается из пресета, а не берётся константой. Раньше
# тут стояли зашитые 24 дБ (то есть молчаливое «target_lufs всегда −16»), и на
# пресете с целью −20 запрошенные −12 дБ давали фактические −10.
DUCK_THRESHOLD_DB = -40.0
# Ниже этого запаса компрессор уже нечем давить: ratio улетает в потолок.
DUCK_MIN_HEADROOM_DB = 6.0
DUCK_ATTACK_MS = 20  # успеть убрать музыку к первому слогу
DUCK_RELEASE_MS = 350  # вернуть между фразами, но не дёргать на каждой паузе
# Потолок микса. Голос нормализован по TP −1.5 dBTP, музыка и эффекты
# добавляются сверху — без потолка сумма изредка вылезает за 0 dBFS и щёлкает.
# Потолок тот же −1.5 dB, а не «чуть ниже нуля»: прежние 0.97 (−0.26 dB) сводили
# на нет тот самый запас, ради которого loudnorm держит TP, и ролик уезжал в
# соцсеть с пиком выше −1 dBTP — там его дожмёт уже чужой кодек.
LIMITER_CEILING = 0.8414  # 10^(-1.5/20)
LIMITER_ATTACK_MS = 1  # лукахед лимитера = задержка всей дорожки, 1 мс не слышно


# --------------------------------------------------------------------------- эффекты


@dataclass(frozen=True, slots=True)
class Band:
    """Полоса шума со своей огибающей.

    Огибающая собирается двумя `afade` (подъём, спад) вместо `volume` с
    выражением: afade считается по сэмплам, а `volume=eval=frame` ступеньками по
    аудиокадру (~21 мс), и на шуме эти ступеньки слышны как треск.
    """

    freq: float
    start: float
    rise: float
    fall: float

    @property
    def peak(self) -> float:
        return self.start + self.rise

    @property
    def end(self) -> float:
        return self.peak + self.fall


@dataclass(frozen=True, slots=True)
class SfxProfile:
    """Рецепт эффекта: полосы поднимаются по очереди снизу вверх.

    Это и есть whoosh: спектральный центр едет вверх, амплитуда идёт горбом.
    Никакой записи не нужно, лицензия чистая, звук настоящий.
    """

    bands: tuple[Band, ...]
    seeds: tuple[int, int]  # два независимых шума → стерео без искусственной ширины
    color: str = "pink"

    @property
    def duration(self) -> float:
        return max(b.end for b in self.bands)

    @property
    def peak_at(self) -> float:
        """Момент удара внутри файла: по нему эффект выравнивается на событие."""
        return max(self.bands, key=lambda b: b.freq).peak


SFX_NOISE_PROFILES: dict[str, SfxProfile] = {
    SFX_WHOOSH: SfxProfile(
        bands=(
            Band(320, 0.00, 0.26, 0.30),
            Band(800, 0.04, 0.26, 0.28),
            Band(2000, 0.08, 0.26, 0.24),
            Band(4500, 0.12, 0.25, 0.20),
        ),
        seeds=(1301, 4703),
    ),
    SFX_SWISH: SfxProfile(
        bands=(
            Band(350, 0.00, 0.13, 0.16),
            Band(1100, 0.02, 0.13, 0.14),
            Band(2600, 0.05, 0.12, 0.12),
        ),
        seeds=(2609, 8117),
    ),
    # Щелчок субтитра: две узкие полосы, 45 мс всего. Коротко и высоко —
    # намеренно. Он звучит на каждом блоке, то есть раз в две-три секунды, и
    # обязан читаться как отметка, а не как событие: длинный свуш на такой
    # частоте превратил бы ролик в стрекот, а низкая полоса села бы прямо на
    # форманты речи (300-2500 Гц) и съела бы разборчивость.
    SFX_TICK: SfxProfile(
        bands=(
            Band(2600, 0.000, 0.008, 0.022),
            Band(5200, 0.004, 0.006, 0.035),
        ),
        seeds=(3761, 9043),
    ),
}


@dataclass(frozen=True, slots=True)
class KeyProfile:
    """Рецепт щелчка клавиши: низкий «ток» корпуса и короткий удар сверху.

    Две части, как у настоящей клавиши. Удар — шум в двух полосах, 3-6 и
    6-9.3 кГц, с подъёмом за миллисекунду и спадом за несколько: это и есть
    «клик». Корпус — два затухающих тона в 150-400 Гц, которые звучат втрое
    дольше и дают звуку тело; без них остаётся голый высокий тик, тот самый, что
    «режет слух» (владелец, 19.11.2026). Между ними пусто намеренно: 500-3000 Гц
    — форманты речи, щелчку там делать нечего. Выше 10 кГц пусто тоже — там
    живёт шип, а не клавиша.

    Считается numpy, а не шумом ffmpeg, как whoosh: у 30 мс узкополосного шума
    доля полосы гуляет от зерна к зерну в разы (мерено: низ от 29 % до 77 %), а
    здесь доли энергии задаются числом — `KEY_ENERGY`. Шум берётся из сырого
    выхода PCG64 с зерном: он не меняется от версии numpy, и один и тот же
    рецепт всегда даёт один и тот же файл.

    `pitch` и `stretch` двигают высоту и длину варианта на несколько процентов.
    """

    pitch: float
    stretch: float
    # Зерно шума удара. Каналы одинаковые: щелчок слушают с динамика телефона,
    # а в моно-сумме независимые шумы потеряли бы половину энергии и баланс
    # съехал бы к корпусу. Зёрна отобраны так, чтобы при общем пике −3 dBFS
    # варианты были равны и по энергии (в пределах 1 дБ).
    seed: int

    @property
    def duration(self) -> float:
        return round(KEY_LENGTH_S * self.stretch, 4)

    @property
    def peak_at(self) -> float:
        """Момент удара внутри файла: вершина огибающей клика."""
        return KEY_ATTACK_S


KEY_LENGTH_S = 0.032  # весь щелчок; варианты — от 29 до 36 мс
KEY_ATTACK_S = 0.001  # подъём удара: короче — треск, длиннее — уже не клик
KEY_BODY_HZ = (215.0, 330.0)  # тоны корпуса
KEY_BODY_ATTACK_S = 0.003
KEY_BODY_DECAY_S = 0.008  # постоянная спада корпуса
KEY_CLICK_BANDS = ((3000.0, 6000.0, 0.0035), (6000.0, 9300.0, 0.0025))  # от, до, спад
KEY_BAND_EDGE_HZ = 400.0  # ширина плавного края полосы
KEY_TOP_HZ = 9500.0  # выше не поднимается ни один вариант
# Доли энергии: корпус, полоса 3-6 кГц, полоса 6-9.3 кГц. Пропорция образца
# (22 : 28 : 38 при замере его щелчка), пересчитанная на эти три части.
KEY_ENERGY = (0.25, 0.32, 0.43)

SFX_PROFILES: dict[str, SfxProfile | KeyProfile] = {
    **SFX_NOISE_PROFILES,
    SFX_KEYS[0]: KeyProfile(1.00, 1.00, 1006),
    SFX_KEYS[1]: KeyProfile(0.93, 1.12, 1027),
    SFX_KEYS[2]: KeyProfile(1.06, 0.90, 1038),
    SFX_KEYS[3]: KeyProfile(0.97, 1.05, 1067),
}


def _band_noise(n: int, seed: int, low: float, high: float) -> np.ndarray:
    """`n` сэмплов шума в полосе `low`-`high` Гц с плавными краями."""
    size = 1 << (max(n, 1) * 4 - 1).bit_length()  # с запасом: фильтр в частотах кольцевой
    raw = np.random.PCG64(seed).random_raw(size)
    white = (raw >> np.uint64(11)).astype(np.float64) / float(1 << 53) * 2.0 - 1.0
    freqs = np.fft.rfftfreq(size, 1.0 / SAMPLE_RATE)
    edge = KEY_BAND_EDGE_HZ
    rise = np.clip((freqs - (low - edge)) / edge, 0.0, 1.0)
    fall = np.clip(((high + edge) - freqs) / edge, 0.0, 1.0)
    mask = np.sin(rise * np.pi / 2) ** 2 * np.sin(fall * np.pi / 2) ** 2
    shaped = np.fft.irfft(np.fft.rfft(white) * mask, size)
    start = (size - n) // 2
    return shaped[start : start + n]


def _key_samples(profile: KeyProfile) -> np.ndarray:
    """Щелчок клавиши: float64, форма (сэмплы, 2), пик не нормирован."""
    n = round(profile.duration * SAMPLE_RATE)
    t = np.arange(n) / SAMPLE_RATE
    out_fade = np.clip((profile.duration - t) / 0.004, 0.0, 1.0) ** 2  # в ноль к концу файла

    def scaled(x: np.ndarray, share: float) -> np.ndarray:
        energy = float(np.sum(x * x))
        return x * math.sqrt(share / energy) if energy > 0 else x

    attack = np.sin(np.clip(t / KEY_BODY_ATTACK_S, 0.0, 1.0) * np.pi / 2) ** 2
    decay = np.exp(-t / (KEY_BODY_DECAY_S * profile.stretch))
    body = sum(
        np.sin(2 * np.pi * hz * profile.pitch * t) / (i + 1) for i, hz in enumerate(KEY_BODY_HZ)
    )
    body = scaled(body * attack * decay * out_fade, KEY_ENERGY[0])

    rise = np.sin(np.clip(t / KEY_ATTACK_S, 0.0, 1.0) * np.pi / 2) ** 2
    click = np.zeros(n)
    for i, (low, high, tau) in enumerate(KEY_CLICK_BANDS):
        low, high = low * profile.pitch, min(high * profile.pitch, KEY_TOP_HZ - KEY_BAND_EDGE_HZ)
        fall = np.exp(-np.maximum(t - KEY_ATTACK_S, 0.0) / (tau * profile.stretch))
        noise = _band_noise(n, profile.seed + i, low, high)
        click += scaled(noise * rise * fall * out_fade, KEY_ENERGY[1 + i])
    mono = body + click
    return np.stack([mono, mono], axis=1)


def _write_wav(path: Path, samples: np.ndarray) -> None:
    """Стерео float (−1…1) → wav s16 на `SAMPLE_RATE`."""
    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).round().astype("<i2")
    with wave.open(str(path), "wb") as f:
        f.setnchannels(pcm.shape[1])
        f.setsampwidth(2)
        f.setframerate(SAMPLE_RATE)
        f.writeframes(pcm.tobytes())


def _peak_dbfs(path: Path) -> float | None:
    """Пик дорожки в dBFS через volumedetect. None, если замерить не удалось."""
    code, out, err = capture(
        ["ffmpeg", "-hide_banner", "-nostdin", "-i", str(path), "-vn", "-af", "volumedetect",
         "-f", "null", "-"],
        timeout=AUDIO_PASS_TIMEOUT,
    )
    if code != 0:
        return None
    m = re.search(r"max_volume:\s*(-?[\d.]+)\s*dB", out + err)
    return float(m.group(1)) if m else None


def _audio_duration(path: str | Path) -> float | None:
    """Длительность звука файла в секундах. None — потока нет или он не читается.

    Спрашиваем и поток, и контейнер: у ogg/opus длительность потока сплошь и
    рядом «N/A», и проверка «читается ли файл» по одному только потоку забраковала
    бы совершенно живую подложку.
    """
    code, out, _ = capture(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=codec_type,duration:format=duration",
         "-of", "default=nw=1", str(path)],
        timeout=PROBE_TIMEOUT,
    )
    if code != 0 or "codec_type=audio" not in out:
        return None
    for line in out.splitlines():
        if not line.startswith("duration="):
            continue
        try:
            value = float(line.split("=", 1)[1])
        except ValueError:
            continue
        if value > 0:
            return value
    return None


def _synth_channel(profile: SfxProfile, stream: int, out_label: str) -> list[str]:
    """Цепочка filter_complex для одного канала эффекта."""
    parts: list[str] = []
    labels = [f"b{stream}_{i}" for i in range(len(profile.bands))]
    parts.append(
        f"[{stream}:a]asplit={len(profile.bands)}"
        + "".join(f"[n{stream}_{i}]" for i in range(len(profile.bands)))
    )
    for i, band in enumerate(profile.bands):
        parts.append(
            f"[n{stream}_{i}]bandpass=f={band.freq:g}:width_type=o:w=1.6,"
            f"afade=t=in:st={band.start:g}:d={band.rise:g}:curve=qsin,"
            f"afade=t=out:st={band.peak:g}:d={band.fall:g}:curve=qsin[{labels[i]}]"
        )
    parts.append(
        "".join(f"[{x}]" for x in labels)
        + f"amix=inputs={len(labels)}:normalize=0[{out_label}]"
    )
    return parts


def synth_sfx(dst: str | Path, *, kind: str = SFX_WHOOSH, peak_dbfs: float = -3.0) -> Path:
    """Синтез эффекта: шум → полосы → огибающая → нормировка по пику.

    Щелчок клавиши (`KeyProfile`) считается numpy, остальное — шумом ffmpeg;
    нормировка и запись у них общие.

    Два прохода, потому что уровень суммы полос заранее неизвестен, а эффект с
    предсказуемым пиком нужен: только тогда `gain_db` в пресете означает одно и
    то же для всех эффектов.
    """
    profile = SFX_PROFILES.get(kind)
    if profile is None:
        raise ValueError(f"нет профиля эффекта {kind!r}; есть: {', '.join(SFX_PROFILES)}")
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)

    inputs: list[str] = []
    parts: list[str] = []
    for stream, seed in enumerate(profile.seeds if isinstance(profile, SfxProfile) else ()):
        source = (
            f"anoisesrc=d={profile.duration:g}:c={profile.color}"
            f":r={SAMPLE_RATE}:a=0.8:seed={seed}"
        )
        inputs += ["-f", "lavfi", "-i", source]
        parts += _synth_channel(profile, stream, "L" if stream == 0 else "R")
    parts.append(f"[L][R]amerge=inputs=2,{AFORMAT}[out]")

    codec = "flac" if dst.suffix.lower() == ".flac" else "pcm_s16le"
    # Пишем рядом с целью и переименовываем: assets/sfx — общая папка, куда
    # смотрят все джобы. Пиши ffmpeg прямо в `dst`, и убитый на середине воркер
    # (kill, полный диск, гонка двух воркеров) оставил бы там обрезанный файл
    # НАВСЕГДА — а он валит весь звуковой пост, а не одну метку.
    staged = dst.with_suffix(f".{os.getpid()}.tmp{dst.suffix or '.wav'}")
    try:
        with tempfile.TemporaryDirectory(prefix="reelbot-sfx-") as tmp:
            raw = Path(tmp) / "raw.wav"
            if isinstance(profile, KeyProfile):
                # Пик известен точно — нормируем сразу, без прохода замера.
                samples = _key_samples(profile)
                top = max(1e-9, float(np.abs(samples).max()))
                _write_wav(raw, samples * (10 ** (peak_dbfs / 20) / top))
                gain = 0.0
            else:
                ffmpeg([*inputs, "-filter_complex", ";".join(parts), "-map", "[out]",
                        "-c:a", "pcm_s16le", str(raw)], timeout=120)
                peak = _peak_dbfs(raw)
                gain = 0.0 if peak is None else peak_dbfs - peak
            # sample_fmt задаём явно: flac по умолчанию берёт разрядность из фильтра
            # (float32) и файл выходит больше исходного wav при том же звуке.
            ffmpeg(["-i", str(raw), "-af", f"volume={gain:.2f}dB", "-c:a", codec,
                    "-sample_fmt", "s16", str(staged)], timeout=120)
        os.replace(staged, dst)
    finally:
        staged.unlink(missing_ok=True)
    log.info("эффект %s собран: %s (%.2f с)", kind, dst, profile.duration)
    return dst


def sfx_path(name: str, *, cfg: Settings | None = None) -> Path | None:
    """Путь к ЧИТАЕМОМУ эффекту. Штатный эффект синтезируется, если файла нет.

    Найденный файл проверяется тем же `_audio_duration`, что и подложка, и по той
    же причине: `assets/sfx` — папка, куда кладут руками (см. её README), и туда
    же пишет `synth_sfx`. Битый файл в ней раньше валил `filter_complex`, а
    вместе с ним весь этап: ролик уезжал в рендер без loudnorm, музыки и
    эффектов. Одна метка эффекта не стоит всего звукового поста.
    """
    cfg = cfg or default_settings
    found = _find_asset(name, cfg.sfx_dir, SFX_SUFFIXES)
    if found is not None and _audio_duration(found) is not None:
        return found
    if found is not None:
        log.warning("эффект %s не читается — пробуем пересобрать", found)
    if name not in SFX_PROFILES:
        log.warning("эффект %r не найден (или не читается) в %s", name, cfg.sfx_dir)
        return None
    try:
        made = synth_sfx(cfg.sfx_dir / f"{name}{SFX_ASSET_SUFFIX}", kind=name)
    except Exception as e:  # noqa: BLE001 — звук не повод ронять ролик
        log.warning("не удалось синтезировать эффект %r: %s", name, e)
        return None
    if _audio_duration(made) is None:
        log.warning("собранный эффект %s не читается — метка пропущена", made)
        return None
    return made


# --------------------------------------------------------------------------- ассеты


def _find_asset(name: str, root: Path, suffixes: tuple[str, ...]) -> Path | None:
    """Имя файла (с расширением или без) или путь → существующий файл."""
    if not name:
        return None
    candidate = Path(name)
    roots = [candidate] if candidate.is_absolute() or candidate.parent != Path(".") else []
    roots.append(root / name)
    for base in roots:
        if base.suffix and base.exists():
            return base
        for suf in suffixes:
            probe_path = base.with_suffix(suf) if base.suffix else Path(f"{base}{suf}")
            if probe_path.exists():
                return probe_path
    return None


def resolve_music(
    edl: EDL, *, preset: Preset, cfg: Settings | None = None, music_file: Path | None = None
) -> tuple[Path, Music] | None:
    """Подложка для ролика: EDL, трек задачи, потом пресет. None — без музыки.

    Трек из библиотеки, выбранный в редакторе, заменяет трек исходной задачи.
    Если в листе нет подложки, `music_file` (звук по ссылке) главнее трека темы.
    Лист с меткой `reel` без самого файла играет без музыки.
    """
    cfg = cfg or default_settings
    spec = edl.music
    if spec is not None and music_muted(spec):
        # Музыку выключили в редакторе (`core/edit.py`): ни трек листа, ни
        # звук рилса, ни трек темы.
        log.info("музыка выключена в редакторе — ролик соберётся без неё")
        return None
    if music_file is not None and (spec is None or spec.source == "reel"):
        if _audio_duration(music_file) is None:
            log.warning("трек из рилса %s не читается — ролик соберётся без музыки", music_file)
            return None
        # Громкость звука рилса правится в редакторе и живёт в листе.
        return Path(music_file), (spec.model_copy(update={"duck_db": REEL_DUCK_DB})
                                  if spec is not None else Music(
                                      source="reel", track="reel", gain_db=0.0, duck_db=REEL_DUCK_DB
                                  ))
    if spec is not None and spec.source == "reel":
        log.warning("в листе трек из рилса, а файла нет — ролик соберётся без музыки")
        return None
    if spec is None and preset.audio.music:
        spec = Music(
            track=preset.audio.music,
            gain_db=preset.audio.music_gain_db,
            duck_db=preset.audio.duck_db,
        )
    if spec is None:
        return None
    path = _find_asset(spec.track, cfg.music_dir, MUSIC_SUFFIXES)
    if path is None:
        log.warning(
            "подложка %r не найдена в %s — ролик соберётся без музыки", spec.track, cfg.music_dir
        )
        return None
    # Файл в assets/music кладёт человек, и он может положить что угодно: обрезанный
    # mp3, переименованный zip, пустышку. Раньше такой файл валил весь filter_complex,
    # а вместе с ним и loudnorm с эффектами — ролик уезжал в рендер с сырым звуком.
    # Дешевле проверить один раз ffprobe, чем терять весь этап из-за подложки.
    if _audio_duration(path) is None:
        log.warning("подложка %s не читается — ролик соберётся без музыки", path)
        return None
    # В EDL уезжает ИМЯ ассета, а не строка спецификации: `_find_asset` принимает
    # и абсолютный путь, а `EDL.music.track` по контракту (edl.py) — имя файла в
    # assets/music. Абсолютный путь в edl.json — это машинно-локальный артефакт:
    # на другой машине тот же EDL молча остался бы без музыки, а сам путь ещё и
    # утекал в отчёт джоба.
    if spec.track != path.name:
        log.info("подложка %s → в EDL пишем имя %s", spec.track, path.name)
        spec = spec.model_copy(update={"track": path.name})
    return path, spec


# --------------------------------------------------------------------------- расстановка


def _timeline(edl: EDL, *, apply_cuts: bool) -> Timeline:
    """Таймлайн, на котором живёт дорожка. Тот же переключатель, что в плане.

    `apply_cuts=False` (`cut_pauses=False` в джобе) значит, что видео не резали,
    а скопировали: картинка и субтитры остаются на исходном таймлайне, и звук
    обязан остаться там же. `render_plan.build_plan` делает ровно это.
    """
    return edl.timeline() if apply_cuts else Timeline([], edl.source_duration)


def _first_word_in(edl: EDL, start: float, end: float) -> Word | None:
    """Первое слово внутри куска исходника. None — в куске слов нет.

    Принадлежность считается по середине слова — так же, как её считает
    `kept_word_indices`: слово, начавшееся до реза и попавшее в кусок серединой,
    остаётся в ролике, и пропускать его нельзя.

    Верхняя граница обязательна: без неё в немом куске нашлось бы слово из
    следующего, и звук реза уехал бы на несколько секунд вперёд.
    """
    for w in edl.words:
        if start - 1e-6 <= w.mid <= end + 1e-6:
            return w
    return None


def _punch_ins(edl: EDL, tl: Timeline) -> list[tuple[int, float]]:
    """Резы с укрупнением: (слово-ссылка, момент РЕЗА на выходном таймлайне).

    Якорь — именно рез, а не первое слово после него. Крупность меняет
    `crop.framing_spans` по накопленным длительностям кусков, то есть ровно в
    `tl.map(cut.src_in)`; эффект, подчёркивающий рез, обязан ударить туда же.
    Привязка к слову опаздывала на всю паузу между резом и первым словом.
    """
    out: list[tuple[int, float]] = []
    kept = sorted(edl.kept_cuts, key=lambda c: c.src_in)
    for prev, cur in zip(kept, kept[1:]):
        if not (prev.framing == "wide" and cur.framing == "tight"):
            continue  # укрупнение, а не любой рез: пулбэк звуком не подчёркиваем
        w = _first_word_in(edl, cur.src_in, cur.src_out)
        at = tl.map(cur.src_in, clamp=False)
        if w is None or at is None:
            continue
        out.append((w.idx, at))
    return out


def plan_sfx(
    edl: EDL,
    *,
    preset: Preset,
    apply_cuts: bool = True,
    caption_ticks: bool | None = None,
    key_clicks: bool | None = None,
    cfg: Settings | None = None,
) -> list[Sfx]:
    """Куда ставить звуковые акценты. Чистая функция от готового монтажа.

    Акцента заслуживают два события: вход картинки и рез с укрупнением
    (wide → tight). Оба — смена того, что зритель видит; звук её только
    подтверждает. Реза «в тот же план» и конца фразы это не касается: whoosh на
    каждом стыке превращается в стрекот.

    При `apply_cuts=False` резов в картинке нет вообще (кроп ведёт весь ролик
    одной крупностью — `crop.framing_spans`), поэтому и подчёркивать нечего:
    остаются только картинки.

    `caption_ticks` — щелчок на появлении субтитра; `None` — как в
    `CAPTION_TICKS`. `key_clicks` — щелчок клавиши на появлении слов
    (`_key_clicks`); `None` — как решит `key_clicks_enabled`. `cfg` нужен только
    ему: задержка блока субтитров (`sub_hold`) сдвигает появление слов.
    """
    if caption_ticks is None:
        caption_ticks = CAPTION_TICKS
    if key_clicks is None:
        key_clicks = key_clicks_enabled()
    tl = _timeline(edl, apply_cuts=apply_cuts)
    by_idx = {w.idx: w for w in edl.words}
    gain = preset.audio.sfx_gain_db
    accepted: list[tuple[float, Sfx]] = []

    for b in edl.broll if BROLL_WHOOSH else ():
        w = by_idx.get(b.word_idx)
        win = tl.word_window(w) if w is not None else None
        if win is None:
            continue
        accepted.append((win[0], Sfx(at_word_idx=b.word_idx, name=SFX_WHOOSH, gain_db=gain)))
    accepted.sort(key=lambda item: item[0])

    # Укрупнения выключены целиком (`FRAMING_NO_PUNCH=1`) — на резе в кадре
    # ничего не меняется, и въезд сбоку становится вспышкой: подчёркивать звуком
    # нечего. Кадр на двоих (`FaceTrack.group`) сюда не попадает: звук сводится
    # РАЗОМ с кропом (`job.py`), и про двоих в кадре ещё не известно — там
    # `swish` на резе остаётся.
    from src.core.framing import no_punch

    moving = not no_punch()
    if apply_cuts and moving:
        for w_idx, at in _punch_ins(edl, tl):
            if any(abs(at - t) < SFX_MIN_GAP_S for t, _ in accepted):
                continue
            accepted.append(
                (at, Sfx(at_word_idx=w_idx, name=SFX_SWISH, gain_db=gain - SWISH_TRIM_DB))
            )
            accepted.sort(key=lambda item: item[0])

    # Въезд кадра сбоку (переход `slide_*` листа графики) — тот же `swish`:
    # движение без звука читается как сбой. Наезд, вспышка и тряска молчат —
    # звук на каждом переходе превратил бы ролик в стрекот, как щелчки субтитров.
    from src.core.transitions import transition_swishes

    for w_idx in transition_swishes(edl, ("slide_left", "slide_right")) if moving else ():
        w = by_idx.get(w_idx)
        win = tl.word_window(w) if w is not None else None
        if win is None or any(abs(win[0] - t) < SFX_MIN_GAP_S for t, _ in accepted):
            continue
        accepted.append(
            (win[0], Sfx(at_word_idx=w_idx, name=SFX_SWISH, gain_db=gain - SWISH_TRIM_DB))
        )
        accepted.sort(key=lambda item: item[0])

    # Щелчки — ПОСЛЕДНИМИ, и это не стиль, а приоритет: порядок добавления в
    # `accepted` решает, кто кому уступает. Блок, уже подчёркнутый картинкой или
    # резом, второго звука не получает.
    for block in edl.captions if caption_ticks else ():
        first = next(
            (
                (w, win)
                for w in (by_idx.get(cw.word_idx) for cw in block.words)
                if w is not None and (win := tl.word_window(w)) is not None
            ),
            None,
        )
        if first is None:
            continue  # блок вырезан целиком — его нет и в кадре (`build_plan`)
        w, win = first
        if any(abs(win[0] - t) < CAPTION_SFX_MIN_GAP_S for t, _ in accepted):
            continue
        accepted.append(
            (win[0], Sfx(at_word_idx=w.idx, name=SFX_TICK, gain_db=preset.audio.caption_gain_db))
        )
        accepted.sort(key=lambda item: item[0])

    # Щелчки клавиш никому не уступают и никого не вытесняют: они на 16 дБ тише
    # остальных акцентов и живут своим зазором, а не общим.
    if key_clicks:
        accepted += _key_clicks(edl, tl, preset=preset, apply_cuts=apply_cuts, cfg=cfg)
        accepted.sort(key=lambda item: item[0])

    return [s for _, s in accepted]


def key_clicks_enabled() -> bool:
    """Ставить ли щелчки клавиш. Выключатель без выкладки: `KEY_CLICKS=0` воркеру."""
    return KEY_CLICKS and os.environ.get("KEY_CLICKS", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _insert_windows(
    edl: EDL, tl: Timeline, *, preset: Preset, cfg: Settings
) -> list[tuple[float, float]]:
    """Когда в кадре стоит картинка-вставка или сцена: окна на таймлайне ролика.

    Вставка — по общей формуле `edl.broll_window`, той же, что у плана
    (`render_plan.build_plan`): картинка входит раньше своего слова и держится,
    пока оно звучит. Сцена — по тем же правилам времени, что и в сборке графики
    (`overlays`): сцена, которой время не досталось, не считается.
    """
    from src.core import overlays

    window_of = overlays._word_windows(edl, tl)
    out: list[tuple[float, float]] = []
    for item in edl.broll:
        win = window_of(item.word_idx)
        if win is not None:
            out.append(broll_window(win, item.duration, tl.duration))
    sheet = overlays._sheet(edl.visuals)
    if sheet is not None and sheet.scenes:
        blocked = overlays._blockers(edl, window_of, tl.duration, preset, cfg)
        out += [win for _, _, win in overlays._live_scenes(sheet, window_of, tl.duration, blocked)]
    return sorted(out)


def _key_clicks(
    edl: EDL, tl: Timeline, *, preset: Preset, apply_cuts: bool, cfg: Settings | None
) -> list[tuple[float, Sfx]]:
    """Щелчки клавиш: (секунда ролика, метка). Расстановка — как в образце.

    На КАЖДОЕ слово щёлкают два рода блоков: первый блок ролика (хук — зритель
    решает, смотреть ли дальше, и набор текста под звук держит взгляд) и блоки
    поверх картинки-вставки или сцены (лица в кадре нет или оно в стороне,
    читают текст). Блок считается «поверх», если на картинку пришлась хотя бы
    половина его слов: блок, задевший вставку одним словом, не стрекочет целиком.
    В остальных блоках щелчок один — на главном (крупном) слове, а где такого
    нет, на первом: речь идёт сплошь, и щелчок на каждом слове спорил бы с ней.

    Время щелчка — появление слова в кадре, а не его звук
    (`render_plan.word_reveals`). Вариант звука и поправка громкости берутся от
    номера слова, без `random`: перерендер листа обязан дать тот же звук.
    """
    from src.core.render_plan import word_reveals

    cfg = cfg or default_settings
    inserts = _insert_windows(edl, tl, preset=preset, cfg=cfg)
    wanted: list[tuple[float, int]] = []
    hook = True
    for block, shown in zip(
        edl.captions, word_reveals(edl, apply_cuts=apply_cuts, cfg=cfg, preset=preset)
    ):
        if not shown:
            continue  # блок вырезан целиком
        covered = sum(
            1 for _, at in shown if any(a <= at < b for a, b in inserts)
        )
        if hook or covered * 2 >= len(shown):
            wanted += [(at, idx) for idx, at in shown]
        else:
            loud = {cw.word_idx for cw in block.words if cw.emphasis != Emphasis.NONE}
            idx, at = next((item for item in shown if item[0] in loud), shown[0])
            wanted.append((at, idx))
        hook = False

    base = preset.audio.sfx_gain_db - KEY_TRIM_DB
    out: list[tuple[float, Sfx]] = []
    last_at: float | None = None
    last_name = ""
    for at, idx in sorted(wanted):
        if last_at is not None and at - last_at < KEY_MIN_GAP_S - 1e-6:
            continue  # быстрая речь или слова, вставшие разом с блоком
        mixed = (idx * 2654435761) & 0xFFFFFFFF  # перемешать соседние номера слов
        pick = (mixed >> 16) % len(SFX_KEYS)
        if SFX_KEYS[pick] == last_name:
            pick = (pick + 1) % len(SFX_KEYS)  # один и тот же сэмпл подряд не звучит
        spread = ((mixed >> 8) % 5 - 2) / 2 * KEY_GAIN_SPREAD_DB
        last_at, last_name = at, SFX_KEYS[pick]
        out.append((at, Sfx(at_word_idx=idx, name=last_name, gain_db=round(base + spread, 1))))
    return out


@dataclass(frozen=True, slots=True)
class SfxMark:
    """Метка эффекта на выходном таймлайне, готовая к сборке фильтра."""

    at: float  # когда начать ФАЙЛ
    path: Path
    gain_db: float
    head_trim: float = 0.0  # сколько срезать с начала файла, чтобы удар попал в кадр
    # Сводится заранее в общую дорожку (`_bake_marks`), а не идёт своим входом
    # ffmpeg: щелчков клавиш в ролике десятки.
    baked: bool = False


def sfx_marks(
    edl: EDL, sfx: list[Sfx], *, cfg: Settings | None = None, apply_cuts: bool = True,
    preset: Preset | None = None,
) -> list[SfxMark]:
    """`Sfx` → метки на выходном таймлайне.

    Эффект стартует раньше события ровно на свой пик: whoosh должен ударить в
    кадр, а не начаться на нём. Событие ближе к нулю, чем пик (картинка на первом
    слове — штатный хук), — срезаем голову файла на недостающее: иначе старт
    упирался бы в ноль, а удар уезжал вперёд на всю разницу.

    Swish привязан к резу, а не к слову: `at_word_idx` в контракте `Sfx` — это
    ссылка на событие, а точное время реза берётся из таймлайна (`_punch_ins`).
    Щелчок клавиши привязан к ПОЯВЛЕНИЮ слова в кадре: оно расходится со звуком
    слова на опережение темы, лесенку хвоста и задержку блока
    (`render_plan.word_reveals`; `preset` нужен только для этого).
    """
    cfg = cfg or default_settings
    tl = _timeline(edl, apply_cuts=apply_cuts)
    by_idx = {w.idx: w for w in edl.words}
    punch_at = dict(_punch_ins(edl, tl)) if apply_cuts else {}
    shown_at: dict[int, float] = {}
    if any(s.name in SFX_KEYS for s in sfx):
        from src.core.render_plan import word_reveals

        shown_at = {
            idx: at
            for block in word_reveals(edl, apply_cuts=apply_cuts, cfg=cfg, preset=preset)
            for idx, at in block
        }
    # Файл эффекта ищется (и проверяется `ffprobe`) ОДИН раз на имя: щелчков
    # клавиш в ролике десятки, а файлов у них четыре — проверка на каждую метку
    # стоила бы отдельного процесса на каждый щелчок.
    paths: dict[str, Path | None] = {}
    marks: list[SfxMark] = []
    for s in sfx:
        w = by_idx.get(s.at_word_idx)
        win = tl.word_window(w) if w is not None else None
        if win is None:
            continue
        at = punch_at.get(s.at_word_idx, win[0]) if s.name == SFX_SWISH else win[0]
        if s.name in SFX_KEYS:
            at = shown_at.get(s.at_word_idx, at)
        if s.name not in paths:
            paths[s.name] = sfx_path(s.name, cfg=cfg)
        path = paths[s.name]
        if path is None:
            continue
        lead = SFX_PROFILES[s.name].peak_at if s.name in SFX_PROFILES else 0.0
        if s.name == SFX_TICK:
            lead += CAPTION_SFX_LEAD_S  # в тишину перед словом, а не в атаку слога
        start = at - lead
        marks.append(
            SfxMark(
                at=max(0.0, start),
                path=path,
                gain_db=s.gain_db,
                head_trim=max(0.0, -start),
                baked=s.name in SFX_KEYS,
            )
        )
    marks.sort(key=lambda m: m.at)
    return marks


def _read_wav(path: Path) -> np.ndarray:
    """Стерео wav s16 → float32 (−1…1), форма (сэмплы, 2)."""
    with wave.open(str(path), "rb") as f:
        pcm = np.frombuffer(f.readframes(f.getnframes()), dtype="<i2")
    return pcm.reshape(-1, 2).astype(np.float32) / 32768.0


def _bake_marks(marks: list[SfxMark], dst: Path) -> Path:
    """Все метки — одной дорожкой wav: щелчки клавиш одним входом ffmpeg.

    Свой вход с `adelay` на каждый щелчок — это полсотни входов и полсотни
    цепочек в `filter_complex` на минутный ролик: командная строка на килобайты,
    полсотни открытых файлов и `amix` на полсотни ног. Дорожка считается здесь:
    каждый файл читается один раз, щелчки раскладываются по сэмплам с точностью,
    какой `adelay` (целые миллисекунды) не даёт.

    Пишется потоком, без массива на всю длину ролика: тишина между щелчками
    уходит в файл нулями, в памяти живёт только хвост последнего щелчка. Дорожка
    кончается последним щелчком — длину микса задаёт голос (`amix duration=first`).
    """
    marks = sorted(marks, key=lambda m: m.at)
    paths = list(dict.fromkeys(m.path for m in marks))
    with tempfile.TemporaryDirectory(prefix="reelbot-keys-") as tmp:
        args: list[str] = []
        for path in paths:
            args += ["-i", str(path)]
        for i in range(len(paths)):
            args += ["-map", f"{i}:a:0", "-ar", str(SAMPLE_RATE), "-ac", "2",
                     "-c:a", "pcm_s16le", str(Path(tmp) / f"{i}.wav")]
        ffmpeg(args, timeout=120)  # один вызов на все варианты звука
        sounds = {path: _read_wav(Path(tmp) / f"{i}.wav") for i, path in enumerate(paths)}

    def frames(x: np.ndarray) -> bytes:
        return (np.clip(x, -1.0, 1.0) * 32767.0).round().astype("<i2").tobytes()

    dst.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(dst), "wb") as f:
        f.setnchannels(2)
        f.setsampwidth(2)
        f.setframerate(SAMPLE_RATE)
        cursor = 0  # сколько сэмплов уже записано
        tail = np.zeros((0, 2), dtype=np.float32)  # звук с `cursor`, ещё не записанный
        for m in marks:
            clip = sounds[m.path][round(m.head_trim * SAMPLE_RATE):] * 10 ** (m.gain_db / 20)
            ahead = max(0, round(m.at * SAMPLE_RATE) - cursor)
            if ahead >= len(tail):
                f.writeframes(frames(tail))
                f.writeframes(bytes(4 * (ahead - len(tail))))
                tail = clip
            else:
                # Метки наложились (свой длинный файл вместо щелчка): складываем.
                f.writeframes(frames(tail[:ahead]))
                both = np.zeros((max(len(tail) - ahead, len(clip)), 2), dtype=np.float32)
                both[: len(tail) - ahead] += tail[ahead:]
                both[: len(clip)] += clip
                tail = both
            cursor += ahead
        f.writeframes(frames(tail))
    return dst


# --------------------------------------------------------------------------- сведение


# Насколько трек из рилса тише голоса ДО дакинга, и насколько он приседает под
# речью. Человек просил «трек тихо играет фоном ПОД речью» — значит, его слышно
# и пока говорят. Мерено на живой речи (samples/phase-0) с треком из рилса:
# при 16 LU и дакинге темы −12 трек под голосом не добавлял к миксу ни десятой
# децибела, то есть пропадал. 14 LU и −6 оставляют его на ~20 LU под голосом.
REEL_MUSIC_BELOW_VOICE_DB = 14.0
REEL_DUCK_DB = -6.0


def duck_ratio(duck_db: float, *, target_lufs: float = -16.0) -> float:
    """Коэффициент компрессии, дающий примерно `duck_db` подавления музыки.

    Запас считается от цели громкости голоса: после loudnorm речь живёт на
    `target_lufs`, порог сайдчейна стоит на `DUCK_THRESHOLD_DB`, разница между
    ними — это те самые over_db, из которых компрессор делает подавление. Оба
    числа приходят из пресета, поэтому и глубина следует за пресетом: смените
    `target_lufs` на −20, и `duck_db` продолжит означать ровно то, что написано.

    Именно «примерно»: компрессор давит по огибающей, поэтому на тихой фразе
    музыка приседает меньше, чем на громкой. Это не баг, а то, ради чего берут
    компрессор, а не выключатель: дакинг фиксированной глубины слышно как
    дыхание фона на каждой паузе между словами.
    """
    headroom = max(DUCK_MIN_HEADROOM_DB, target_lufs - DUCK_THRESHOLD_DB)
    want = min(abs(duck_db), headroom - 2.0)
    return max(1.0, min(20.0, 1.0 / (1.0 - want / headroom)))


@dataclass(slots=True)
class AudioTrack:
    path: Path
    duration: float
    music: str | None = None
    sfx: int = 0
    lufs_in: float | None = None
    target_lufs: float = -16.0
    voice_ai: bool = False  # голос — дорожка платного сервиса (`voice_ai`)
    voice_ai_cost: float = 0.0


def voice_clean_filter(cfg: Settings | None = None, *, rnnoise: bool = True) -> str:
    """Чистка голоса перед нормализацией: срез гула, RNNoise и мягкое шумоподавление.

    Ролики снимают на телефон в комнате: гудит холодильник, шумит улица, шипит
    сам микрофон. Нормализация громкости поднимает этот фон вместе с голосом, и
    в готовом ролике он слышен сильнее, чем в исходнике.

    Три звена, все встроены в ffmpeg (новых зависимостей нет):
    - `highpass` срезает всё ниже голоса — гул, удары по столу, ветер;
    - `arnndn` (RNNoise, `rnnoise_link`) — нейросеть, что оставляет голос и
      убирает неровный посторонний шум: улицу, чужие голоса, посуду;
    - `afftdn` вычитает ровный шум. Подавление намеренно мягкое: сильное даёт
      «булькающий» голос, который хуже любого шипения. `tn=1` — фильтр сам
      следит за уровнем шума, поэтому ему не нужен участок тишины для замера.

    Стоит ДО `loudnorm`: тот должен выравнивать уже чистый голос. Возвращает
    звенья с запятой на конце или пустую строку, если чистка выключена.
    """
    cfg = cfg or default_settings
    links: list[str] = []
    if cfg.voice_highpass_hz > 0:
        links.append(f"highpass=f={cfg.voice_highpass_hz:g}")
    neural = rnnoise_link(cfg) if rnnoise else ""
    if neural:
        links.append(neural)
    if cfg.voice_denoise_db > 0:
        links.append(f"afftdn=nr={cfg.voice_denoise_db:g}:nf={VOICE_NOISE_FLOOR_DB:g}:tn=1")
    return "".join(link + "," for link in links)


# Модель RNNoise — «голос на фоне любого шума» (`leavened-quisling` из
# github.com/GregorR/rnnoise-models; автор пишет, что модели не объект
# авторского права). Замер 09.12.2026 на уличной записи (ночь, парковка у ТЦ):
# зазор между речью и фоном 22.0 дБ в исходнике, 21.8 после прежней чистки
# (`afftdn` неровный шум не берёт), 28.7 с RNNoise и 30.4 с RNNoise и `afftdn`
# следом; речь не просела ни на одной (90-й процентиль −10.0…−10.2 дБ).
# Из трёх моделей того же набора `lq` дала лучший зазор (`cb` 28.0, `bd` 28.5).


@functools.lru_cache(maxsize=4)
def _arnndn_works(link: str) -> bool:
    """Открывает ли этот ffmpeg модель: прогон десятой доли секунды тишины.

    Звено с моделью, которую ffmpeg не открыл (нет фильтра в сборке, битый
    файл, путь, который он не читает), роняет ВСЮ цепочку звука ролика. Лучше
    чистка послабее, чем ролик без звука: такое звено просто не ставится.
    """
    try:
        code, _, err = capture(
            ["ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
             "anullsrc=r=48000:cl=mono", "-t", "0.1", "-filter_complex", f"[0:a]{link}[a]",
             "-map", "[a]", "-f", "null", "-"],
            timeout=PROBE_TIMEOUT,
        )
    except Exception as err:  # noqa: BLE001 — нет ответа: звена нет
        log.warning("звук: проба RNNoise не удалась (%s: %s)", type(err).__name__, err)
        return False
    if code != 0:
        log.warning("звук: RNNoise не встаёт в цепочку — чистка без него: %s", err.strip()[-300:])
    return code == 0


def _filter_path(path: Path) -> str:
    """Путь для параметра фильтра в цепочке ffmpeg: экранирование в два слоя.

    Первый слой — значение параметра (двоеточие разделяет параметры), второй —
    описание цепочки (`-filter_complex`), которое снимает один слой обратных
    косых до разбора параметров. Без второго слоя путь `C:/…` на Windows
    рвался на двоеточии; на Linux в пути таких знаков обычно нет.
    """
    text = path.as_posix()
    for ch in ("\\", ":", "'"):
        text = text.replace(ch, "\\" + ch)
    for ch in ("\\", "'", "[", "]", ",", ";"):
        text = text.replace(ch, "\\" + ch)
    return text


def rnnoise_link(cfg: Settings | None = None) -> str:
    """Звено RNNoise или пустая строка: модели нет, файла нет, фильтра в ffmpeg нет."""
    cfg = cfg or default_settings
    model = getattr(cfg, "voice_rnnoise_model", None)
    if not model:
        return ""
    model = Path(model)
    if not model.is_file():
        log.info("звук: RNNoise пропущен — нет файла модели %s", model)
        return ""
    link = f"arnndn=m={_filter_path(model)}"
    if not _arnndn_works(link):
        return ""
    return f"{link},highshelf=f={RNNOISE_AIR_HZ:g}:g={RNNOISE_AIR_DB:g}"


# Сколько громкости RNNoise вправе срезать с записи. Нейросеть оставляет голос
# и убирает всё остальное — значит, и музыку, и песню в исходнике. Замер
# 09.12.2026: речь с уличным шумом теряет 0.2 дБ, тихая речь в комнате 0.8,
# трек без голоса 9.8, речь поверх музыки 10.0. Срезал больше — значит, съел
# сам материал ролика, и для этой записи RNNoise не ставится.
RNNOISE_MAX_LOSS_DB = 3.0
# RNNoise вместе с шумом снимает «воздух» голоса: на сыром исходнике владельца
# (пустой бетонный зал, телефон в паре метров, 09.12.2026) полоса 8-12 кГц
# проседала на 5.5 дБ, 12-16 кГц — на 8 дБ, и голос выходил глуховатым —
# «как будто звук нечёткий». Полка после неё возвращает верх к уровню
# исходника (8-12 кГц: −30.0 в записи, −28.0 после), а эхо зала остаётся
# снятым: провалы между слогами 12.0 дБ в записи, 20 дБ после — сухо, как
# с петлички. Стоит в звене RNNoise, а не в тембре: без нейросети верх цел.
# Тот же предохранитель для платного голоса (`voice_ai`): он тоже оставляет
# один голос. Порог чуть шире: сервис снимает и громкий уличный фон.
VOICE_AI_MAX_LOSS_DB = 4.0
RNNOISE_AIR_HZ = 7000.0
RNNOISE_AIR_DB = 6.0


def rnnoise_eats_the_content(
    raw: dict[str, float] | None,
    cleaned: dict[str, float] | None,
    limit: float = RNNOISE_MAX_LOSS_DB,
) -> bool:
    """Чистка срезала с записи больше `limit` дБ: там не только голос."""
    if not raw or not cleaned or "input_i" not in raw or "input_i" not in cleaned:
        return True  # не измерилось — не рискуем звуком ролика
    if raw["input_i"] <= -70.0:
        return True  # тишина: чистить нечего
    return raw["input_i"] - cleaned["input_i"] > limit


# Откуда фильтр начинает считать сигнал шумом. Ниже −40 dB в записи с телефона
# лежит фон; речь туда не опускается даже на тихих окончаниях.
VOICE_NOISE_FLOOR_DB = -40.0

# «Студийный звук». Числа намеренно скромные: обработку слышно на сравнении, а
# не в лоб. Голос, который «звучит обработанным», хуже голоса с телефона.
#
# Сильнее этого запись не подтягивается перед обработкой: тише −40 LUFS это уже
# не голос, а фон, и усиливать его до уровня речи незачем.
STUDIO_GAIN_LIMIT_DB = 24.0
# Де-эссер: насколько охотно срабатывает и насколько приглушает свистящие.
# Сила подобрана замером (samples/phase-0-source.mp4, 27.11.2026, полоса
# 6-9 кГц): 0.4 снимает 1.5 дБ свиста и 0.7 дБ разборчивости; 0.7 — уже 6.4 и
# 4.6 дБ, то есть шепелявость. Шкала крутая, выше 0.5 не поднимать.
STUDIO_DEESS_INTENSITY = 0.4
STUDIO_DEESS_MAX = 0.5
# Тембр: (частота, Гц; усиление, дБ; добротность). Гул коробки вниз, разборчивость
# согласных вверх. Подъёма «воздуха» выше 8 кГц нет намеренно: на замере
# (samples/, 27.11.2026) полка +1.5 дБ вместе с компрессией поднимала свистящие
# на 2.2-2.7 дБ, а микрофон телефона и без того резкий.
#
# 09.12.2026 владелец: «надо будто прям они с микрофона говорят, с петлички».
# Петличка — это близкий голос: телом (160 Гц, грудь), без «коробки» комнаты
# (350 Гц). Подъём 3.5 кГц снят, а на 5 кГц — провал: компрессия с полкой
# верха давала +4.5 дБ резкости на 4-6 кГц против записи; с провалом +2.5,
# 6-8 кГц вровень с записью (замер на исходнике владельца, сборка звука
# целиком). Разборчивость держит возвращённый верх (`RNNOISE_AIR_*`).
STUDIO_EQ: tuple[tuple[float, float, float], ...] = (
    (160.0, 2.0, 0.8),
    (350.0, -3.0, 1.2),
    (5000.0, -2.5, 1.0),
)
# Компрессор. Порог считается от полной шкалы и имеет смысл только потому, что
# голос к этому месту уже подтянут к цели громкости (`voice_studio_filter`):
# речь тогда идёт выше порога на 5-10 дБ и теряет две трети превышения.
# Замер на живой речи (samples/phase-0-source.mp4, 27.11.2026): при пороге −20
# и 2.5:1 разброс громкости (LRA) менялся с 6.0 до 5.8 LU — обработки по сути
# не было; нынешние числа — обычные для дикторского голоса.
STUDIO_COMP_THRESHOLD_DB = -24.0
STUDIO_COMP_RATIO = 3.0
STUDIO_COMP_ATTACK_MS = 10
STUDIO_COMP_RELEASE_MS = 150
STUDIO_COMP_KNEE_DB = 4.0


def voice_studio_filter(
    cfg: Settings | None,
    measured: dict[str, float] | None,
    *,
    target_lufs: float,
) -> str:
    """«Студийный звук»: де-эссер, тембр и мягкая компрессия голоса.

    Стоит после чистки и перед `loudnorm`. Три звена, все встроены в ffmpeg:

    - `deesser` приглушает свистящие — их же поднимает звено тембра ниже;
    - эквалайзер убирает «коробку» комнаты и добавляет разборчивости;
    - `acompressor` сближает громкие и тихие слоги: голос звучит плотнее, а
      окончания фраз не проваливаются под музыку.

    Перед ними голос подтягивается к цели громкости (`volume`). Без этого порог
    компрессора ничего не значил бы: записи приходят от −8 до −30 LUFS, и одна
    и та же настройка одну давила бы вдвое, а другую не трогала вовсе. Поэтому
    нужен замер сырого звука; нет замера или в записи тишина — обработки нет,
    остаются чистка и нормализация, как до появления этого звена.

    `aformat` в начале — чтобы `volume` считал в плавающей точке: на целых
    отсчётах усиление тихой записи обрезало бы пики ещё до компрессора.

    Возвращает звенья с запятой на конце или пустую строку.
    """
    cfg = cfg or default_settings
    if not cfg.voice_studio:
        return ""
    level = (measured or {}).get("input_i")
    if level is None or not math.isfinite(level) or level <= -70.0:
        return ""
    gain = max(-STUDIO_GAIN_LIMIT_DB, min(STUDIO_GAIN_LIMIT_DB, target_lufs - level))
    links = [
        "aformat=sample_fmts=fltp",
        f"volume={gain:.2f}dB",
        *(f"equalizer=f={hz:g}:t=q:w={q:g}:g={db:g}" for hz, db, q in STUDIO_EQ),
        f"acompressor=threshold={10 ** (STUDIO_COMP_THRESHOLD_DB / 20):.4f}"
        f":ratio={STUDIO_COMP_RATIO:g}:attack={STUDIO_COMP_ATTACK_MS}"
        f":release={STUDIO_COMP_RELEASE_MS}:knee={10 ** (STUDIO_COMP_KNEE_DB / 20):.4f}:makeup=1",
        # Де-эссер последним: свистящие поднимают и верх после RNNoise, и
        # компрессор — приглушать их надо после обоих.
        f"deesser=i={STUDIO_DEESS_INTENSITY:g}:m={STUDIO_DEESS_MAX:g}:f=0.5",
    ]
    return "".join(link + "," for link in links)


def build_audio(
    edl: EDL,
    video: str | Path,
    out: str | Path,
    *,
    preset: Preset | None = None,
    apply_cuts: bool = True,
    sfx: bool = True,
    cfg: Settings | None = None,
    music_file: Path | None = None,
) -> AudioTrack | None:
    """Нарезанное видео + EDL → готовая звуковая дорожка. None, если звука нет.

    Вход — именно `cut.mp4`: дорожка обязана лежать на выходном таймлайне, том
    же, по которому построен `RenderPlan`. Кроп длительность не меняет, поэтому
    считать звук до него можно и нужно (кроп его всё равно не трогает).

    `apply_cuts` — тот же переключатель, что у `build_plan`: `False` значит, что
    паузы не вырезали (джоб просто скопировал исходник), и звук остаётся на
    исходном таймлайне вместе с картинкой и субтитрами. Передавать сюда надо то
    же самое, что и в план, иначе эффекты уедут на суммарную длину вырезанного.

    Побочный эффект: заполняет `edl.sfx`, если он пуст, и проставляет
    `edl.music` по факту резолва (в том числе сбрасывает в None, когда подложка
    не нашлась) — чтобы `edl.json` описывал то, что реально в миксе. Повторный
    вызов на том же EDL с другим пресетом переиспользует уже сохранённую
    расстановку эффектов.
    """
    cfg = cfg or default_settings
    preset = preset or load_preset(edl.preset)
    video, out = Path(video), Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)

    from src.pipeline.probe import probe  # локально: probe тянет ffprobe, а он нужен не всем

    info = probe(video)
    if not info.has_audio:
        log.warning("в %s нет звуковой дорожки — звуковой пост пропущен", video.name)
        return None
    # Длину берём по максимуму из файла и плана, а не «как получится».
    # `info.duration` — длина контейнера, и она бывает короче того, что рисует
    # рендерер: план строит длительность из EDL (`Timeline.duration`), а звуковой
    # поток внутри mp4 нередко на кадр-другой короче видеопотока. Дорожка короче
    # ролика — это тишина в хвосте, которую никто не заметит на приёмке и заметит
    # зритель.
    # ⚠ Обратная сторона: дорожка бывает на десяток миллисекунд ДЛИННЕЕ
    # видеопотока. Remotion это переживает (длина задана `durationInFrames`), а
    # `subs_ass.burn` мультиплексирует `-map 0:v -map 1:a` без `-shortest` — и
    # хвост уезжает в отданный mp4: контейнер длиннее картинки. Лечится в
    # `subs_ass` одним флагом (чужой лейн), укорачивать звук под это нельзя.
    tl = _timeline(edl, apply_cuts=apply_cuts)
    total = max(info.duration, tl.duration)
    if total <= 0:
        return None

    # `sfx=False` — пользователь снял галочку «звуковые эффекты». Громкость и
    # подложка при этом остаются: выключаются только акценты. EDL тоже очищается,
    # чтобы сохранённый лист описывал реальный микс, а не отвергнутые эффекты.
    if not sfx:
        edl.sfx = []
    elif not edl.sfx:
        edl.sfx = plan_sfx(edl, preset=preset, apply_cuts=apply_cuts, cfg=cfg)
    elif not key_clicks_enabled():
        # Лист пришёл с готовой расстановкой (перерендер), а щелчки с тех пор
        # выключили: выключатель обязан действовать и на старые листы.
        edl.sfx = [s for s in edl.sfx if s.name not in SFX_KEYS]
    marks = sfx_marks(edl, edl.sfx, cfg=cfg, apply_cuts=apply_cuts, preset=preset)
    # Щелчки клавиш — одной дорожкой, остальные акценты — своими входами.
    key_track: Path | None = None
    if any(m.baked for m in marks):
        try:
            key_track = _bake_marks(
                [m for m in marks if m.baked], out.with_name(f"{out.stem}.keys.wav")
            )
        except Exception as e:  # noqa: BLE001 — щелчки не повод ронять звук ролика
            log.warning("дорожка щелчков не собрана (%s) — ролик выйдет без них", e)
            edl.sfx = [s for s in edl.sfx if s.name not in SFX_KEYS]
    clicks = sum(1 for m in marks if m.baked) if key_track is not None else 0
    marks = [m for m in marks if not m.baked]
    music = resolve_music(edl, preset=preset, cfg=cfg, music_file=music_file)
    # edl.json — артефакт джоба, и он обязан описывать РЕАЛЬНЫЙ микс. Раньше
    # незарезолвленная подложка оставалась в EDL, и два артефакта одного джоба
    # противоречили друг другу: отчёт писал music=None, а edl.json — имя трека.
    # Выключенная в редакторе остаётся: следующая версия обязана её помнить.
    muted = edl.music is not None and music_muted(edl.music)
    edl.music = music[1] if music is not None else (edl.music if muted else None)

    target = preset.audio.target_lufs
    record = raw = measured = measure_loudness(video, target_lufs=target)
    # Платный голос (`voice_ai`): дорожка без шума и эха на том же таймлайне.
    # Срезал музыку или песню записи — не годится, как и RNNoise ниже.
    voice_src: Path = Path(video)
    voice_ai_cost = 0.0
    isolated = voice_ai.isolate_voice(video, cfg) if voice_ai.enabled(cfg) else None
    if isolated is not None:
        path, voice_ai_cost = isolated
        clean = measure_loudness(path, target_lufs=target)
        if rnnoise_eats_the_content(record, clean, VOICE_AI_MAX_LOSS_DB):
            log.info("звук: голос ИИ срезал бы музыку или песню записи — обычная чистка")
        else:
            voice_src = path
            raw = measured = clean
    # Что стоит перед нормализацией: чистка и, если включён, «студийный звук».
    # Студийные звенья меняют громкость, поэтому замер для loudnorm с ними
    # снимается заново — уже с того звука, который он получит. Без них замер
    # прежний, один: чистка громкость речи не двигает.
    by_ai = voice_src != Path(video)
    voice_pre = voice_clean_filter(cfg, rnnoise=not by_ai)
    neural = "" if by_ai else rnnoise_link(cfg)
    if neural and rnnoise_eats_the_content(
        raw, measure_loudness(video, target_lufs=target, pre=neural + ",")
    ):
        log.info("звук: RNNoise срезал бы музыку или песню записи — чистка без него")
        voice_pre = voice_clean_filter(cfg, rnnoise=False)
    studio = voice_studio_filter(cfg, raw, target_lufs=target)
    if studio:
        voice_pre += studio
        measured = measure_loudness(voice_src, target_lufs=target, pre=voice_pre)
    inputs: list[str] = ["-i", str(voice_src)]
    # `apad` + `atrim` фиксируют длину голоса на `total` ДО микса. Без них длину
    # задавал только `-t`, а он умеет резать, но не умеет добавлять: если звуковой
    # поток входа кончался раньше видео (обычное дело после concat), ролик получал
    # дорожку короче себя. Плюс `amix=duration=first` меряет длину микса по первому
    # входу — то есть ровно по этому голосу.
    parts: list[str] = [
        f"[0:a]{voice_pre}{loudnorm_filter(measured, target_lufs=target)},{AFORMAT},"
        f"atrim=0:{total:.3f},asetpts=N/SR/TB,apad=whole_dur={total:.3f}[voice]"
    ]
    mix: list[str] = ["[voice]"]
    stream = 1

    if music is not None:
        path, spec = music
        fade = max(0.0, min(preset.audio.music_fade_s, total / 2.0))
        # -stream_loop вместо aloop: демуксер повторяет файл сам, без буфера в
        # памяти на всю длину трека.
        inputs += ["-stream_loop", "-1", "-i", str(path)]
        chain = [AFORMAT, f"atrim=0:{total:.3f}", "asetpts=N/SR/TB"]
        if spec.source == "reel":
            # Трендовые треки мастерят как попало: у одного −8 LUFS, у другого
            # −20. Фиксированное «−20 дБ от исходного» давало бы то мешающий,
            # то неслышный фон, поэтому трек сперва выравнивается к уровню на
            # REEL_MUSIC_BELOW_VOICE_DB под голосом, а дакинг ниже приглушает
            # его ещё, пока человек говорит.
            chain += [
                f"loudnorm=I={target - REEL_MUSIC_BELOW_VOICE_DB:g}:TP=-6:LRA=11",
                AFORMAT,
            ]
        # For a custom track this MUST come after loudnorm, otherwise
        # normalization undoes the user's adjustment. Catalog tracks are
        # pre-normalized and use exactly the same absolute gain calculation.
        chain.append(f"volume={music_gain_db(spec):g}dB")
        if fade > 0:
            chain.append(f"afade=t=in:st=0:d={fade:g}")
            chain.append(f"afade=t=out:st={max(0.0, total - fade):.3f}:d={fade:g}")
        parts.append(f"[{stream}:a]" + ",".join(chain) + "[music]")
        parts.append("[voice]asplit=2[voice_mix][voice_key]")
        parts.append(
            f"[music][voice_key]sidechaincompress"
            f"=threshold={10 ** (DUCK_THRESHOLD_DB / 20):.4f}"
            f":ratio={duck_ratio(spec.duck_db, target_lufs=target):.2f}"
            f":attack={DUCK_ATTACK_MS}:release={DUCK_RELEASE_MS}:level_sc=1[music_duck]"
        )
        mix = ["[voice_mix]", "[music_duck]"]
        stream += 1

    for i, m in enumerate(marks):
        inputs += ["-i", str(m.path)]
        chain = [AFORMAT]
        if m.head_trim > 1e-3:
            # Событие ближе к началу ролика, чем пик эффекта: старт упёрся в
            # ноль, и без подрезки головы удар прозвучал бы ПОСЛЕ картинки.
            chain += [f"atrim=start={m.head_trim:.3f}", "asetpts=N/SR/TB"]
        chain.append(f"volume={m.gain_db:g}dB")
        chain.append(f"adelay={round(m.at * 1000)}:all=1")
        parts.append(f"[{stream}:a]" + ",".join(chain) + f"[sfx{i}]")
        mix.append(f"[sfx{i}]")
        stream += 1

    if key_track is not None:
        inputs += ["-i", str(key_track)]
        parts.append(f"[{stream}:a]{AFORMAT}[keys]")
        mix.append("[keys]")
        stream += 1

    tail = mix[0]
    if len(mix) > 1:
        # normalize=0: amix иначе делит на число входов, и голос проседает от
        # самого факта появления музыки. duration=first — длина по голосу.
        parts.append("".join(mix) + f"amix=inputs={len(mix)}:normalize=0:duration=first[mixed]")
        tail = "[mixed]"
    # level=0 обязателен: с включённым автоуровнем alimiter тянет дорожку обратно
    # к 0 dBFS и стирает всё, что только что сделал loudnorm.
    parts.append(
        f"{tail}alimiter=limit={LIMITER_CEILING}:attack={LIMITER_ATTACK_MS}:level=0[out]"
    )

    graph = ";".join(parts)

    def mixdown(graph: str) -> None:
        ffmpeg(
            [*inputs, "-filter_complex", graph, "-map", "[out]", "-t", f"{total:.3f}",
             "-c:a", "pcm_s16le", "-ar", str(SAMPLE_RATE), "-ac", "2", str(out)],
            timeout=3600,
        )

    try:
        try:
            mixdown(graph)
        except Exception as err:  # noqa: BLE001 — ниже повтор без нейросети или проброс
            # На проверке 09.12.2026 ffmpeg однажды упал (0xC0000005) на цепочке
            # с RNNoise и не повторил падения в 15 прогонах. Чистка не повод
            # терять звук ролика: второй раз — без неё.
            if not (neural and neural + "," in graph):
                raise
            log.warning("звук: сборка с RNNoise упала (%s) — повтор без него", err)
            mixdown(graph.replace(neural + ",", ""))
    finally:
        if key_track is not None:
            key_track.unlink(missing_ok=True)  # в папке задания она больше не нужна
    # Длину читаем с готового файла, а не повторяем то, что просили: рассинхрон
    # звука с видео — самый дорогой дефект этапа (субтитры уезжают от речи), и
    # узнавать о нём надо здесь, а не по жалобе на ролик.
    real = _audio_duration(out)
    if real is not None and abs(real - total) > 0.05:
        log.warning(
            "дорожка %s вышла %.3f с вместо %.3f — звук разъедется с видео",
            out.name, real, total,
        )
    lufs_in = (record or {}).get("input_i")  # громкость записи, а не обработанного голоса
    # На немом входе loudnorm печатает «-inf»: в отчёте джоба это превращается в
    # `-Infinity`, которого нет в JSON и который ломает любого читателя отчёта.
    if lufs_in is not None and not math.isfinite(lufs_in):
        lufs_in = None
    track = AudioTrack(
        path=out,
        duration=real if real is not None else total,
        music=music[1].track if music else None,
        sfx=len(marks) + clicks,
        lufs_in=lufs_in,
        target_lufs=target,
        voice_ai=by_ai,
        voice_ai_cost=voice_ai_cost if by_ai else 0.0,
    )
    log.info(
        "звук сведён: %s (%.2f с), вход %.1f LUFS → цель %.1f LUFS, музыка=%s, эффектов=%d",
        out.name, track.duration, lufs_in if lufs_in is not None else float("nan"),
        target, track.music or "нет", track.sfx,
    )
    return track


if __name__ == "__main__":  # python -m src.pipeline.audio_post cut.mp4 edl.json audio.wav
    import json
    import sys

    from src.core.logging import setup_logging

    setup_logging(default_settings.log_level)
    if len(sys.argv) < 4:
        raise SystemExit("usage: python -m src.pipeline.audio_post <video> <edl.json> <out.wav>")
    edl_obj = EDL(**json.loads(Path(sys.argv[2]).read_text(encoding="utf-8")))
    print(build_audio(edl_obj, sys.argv[1], sys.argv[3]))
