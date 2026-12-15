"""M1: ASR с пословным выравниванием → list[Word].

Бэкенд выбирается один раз и абстрагирован, потому что стек Whisper ломается
на мажорных апдейтах (§5 M1 ⚠), а версии зафиксированы в pyproject.toml.

- `whisperx`     — форсированное выравнивание wav2vec2: границы слов считаются
                   отдельной моделью по звуку, а не берутся у Whisper. Требует
                   torch, но CPU ему достаточно — замеры в `pick_backend`.
                   Это рабочий бэкенд по умолчанию.
- `faster_whisper` — CTranslate2, работает на CPU, тайминги слов берутся из
                   cross-attention самой модели. Втрое легче по памяти, но
                   промахивается по границам слов вчетверо сильнее (216 мс
                   против 46 на фикстуре, замеры в `pick_backend`). Фолбэк.
- `openai`       — Whisper API (`whisper-1`): распознавание на стороне OpenAI,
                   на сервере ни модели в памяти, ни минут процессора. Платно
                   ($0.006 за минуту звука). При любом отказе API ролик
                   считается локально на faster_whisper (см. `_transcribe_openai`).
                   Текст поверх его таймингов (или таймингов отката) пишет
                   gpt-transcribe (+$0.0045/мин, раздел «текст поверх таймингов»).

CLI: python -m src.pipeline.asr <file> > words.json
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import functools
import shutil
import tempfile
import threading
import time
import unicodedata
import wave
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Sequence
from typing import Any, Literal

import numpy as np

from src.core.config import settings
from src.core.edl import Word
from src.pipeline.audio import ASR_SAMPLE_RATE, extract_wav

log = logging.getLogger(__name__)

Backend = Literal["whisperx", "faster_whisper", "openai"]

# Загрузка весов с CDN умеет вставать намертво: соединение живо, данные не идут.
# Без таймаута это вешает задачу целиком, и пользователь смотрит на замерший
# прогресс-бар. Пусть лучше упадёт — сработает откат на другой бэкенд.
os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "20")

# Модели тяжёлые (сотни МБ) — грузим один раз на процесс.
_MODEL_CACHE: dict[tuple, Any] = {}

# Локальное распознавание — строго по одному на процесс. Воркер берёт
# несколько роликов сразу (`MAX_CONCURRENT_JOBS`), и это потоки одного
# процесса: без замка две задачи одновременно грузили бы модель (по 1.7 ГБ
# каждая, кеш ещё пуст) и гоняли бы её из двух потоков. Модель и так занимает
# все ядра (`WHISPER_CPU_THREADS`), так что очередь здесь ничего не стоит.
# Повторно входимый: whisperx при сбое сам зовёт faster-whisper.
_LOCAL_ASR_LOCK = threading.RLock()


def _one_at_a_time(fn):
    @functools.wraps(fn)
    def locked(*args, **kwargs):
        with _LOCAL_ASR_LOCK:
            return fn(*args, **kwargs)

    return locked


@dataclass(slots=True)
class ASRResult:
    words: list[Word]
    language: str
    backend: str
    model: str
    duration: float = 0.0
    dropped_segments: int = 0  # отброшенные галлюцинации
    raw_text: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "language": self.language,
            "backend": self.backend,
            "model": self.model,
            "duration": self.duration,
            "dropped_segments": self.dropped_segments,
            "text": self.raw_text,
            "words": [w.model_dump() for w in self.words],
        }

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


# ------------------------------------------------------------------ выбор бэкенда


def _cuda_available() -> bool:
    try:
        import ctranslate2

        return ctranslate2.get_cuda_device_count() > 0
    except Exception:  # noqa: BLE001 — отсутствие CUDA не должно ронять пайплайн
        return False


def _has_whisperx() -> bool:
    from importlib.util import find_spec

    return find_spec("whisperx") is not None


def pick_backend(requested: str = "auto") -> Backend:
    if requested == "whisperx":
        if not _has_whisperx():
            raise RuntimeError("asr_backend=whisperx, но пакет whisperx не установлен")
        return "whisperx"
    if requested == "faster_whisper":
        return "faster_whisper"
    if requested == "openai":
        # Без ключа тоже "openai": `_transcribe_openai` сам уйдёт на локальный
        # бэкенд и скажет об этом в логе, а не молча подменит выбор здесь.
        return "openai"
    # auto: whisperx, если установлен — даже на CPU.
    #
    # Все числа ниже сняты при ASR_TRIM_WORD_SILENCE=1, то есть на той самой
    # конфигурации, которая уезжает в прод; колонка «без обрезки» оставлена
    # рядом, чтобы сравнение не смешивало два разных изменения.
    #
    # Точность границ фраз на фикстуре tests/fixtures/speech.mp4 (15.5 с,
    # английский синтез, эталон размечен при её генерации; tests/asr_accuracy.py),
    # среднее |Δ| / максимум:
    #
    #   бэкенд/модель          без обрезки      с обрезкой (дефолт)
    #   faster_whisper/small   234 / 829 мс      216 / 829 мс
    #   faster_whisper/medium  185 / 669 мс      119 / 272 мс
    #   whisperx/small          46 / 101 мс       46 / 101 мс
    #   whisperx/medium         46 / 101 мс       46 / 101 мс
    #
    # То же на РАБОЧЕМ языке (samples/phase-0-source.mp4, русский, 20 с; эталон —
    # возобновление речи после паузы по энергии, `asr_accuracy.py --media`).
    # Отклонение НАЧАЛА первого слова после паузы:
    #
    #   бэкенд/модель          без обрезки      с обрезкой (дефолт)
    #   faster_whisper/small   277 / 949 мс       88 / 264 мс  (+1 пауза без слова)
    #   faster_whisper/medium  149 / 349 мс      104 / 349 мс
    #   whisperx/small          25 /  53 мс       25 /  53 мс
    #   whisperx/medium         25 /  53 мс       25 /  53 мс
    #
    # Разрыв на поставляемых настройках — 4.7× на фикстуре (216 против 46) и
    # 3.5× на русском (88 против 25), а не «пятикратный/четырнадцатикратный»:
    # прежние числа сравнивали whisperx с обрезкой против faster_whisper без неё
    # и считались измерителем, который брал БЛИЖАЙШЕЕ слово вместо того, которое
    # стоит после паузы. Сверх среднего у faster_whisper/small есть отказ, какого
    # у whisperx нет вовсе: одно слово он растянул через паузу целиком, и точки
    # эталона там просто не к чему приложить.
    #
    # Отдельно про faster_whisper/medium — это честный конкурент (104/349 мс на
    # русском, 119/272 на фикстуре, 2.0 ГБ, без torch и без модели выравнивания).
    # Выбран всё-таки whisperx/small: вчетверо точнее (25/53) при сопоставимом
    # времени, ценой лишнего гигабайта памяти и разовой закачки весов выравнивания.
    #
    # Границы слов у whisperx считает wav2vec2 по звуку, а не Whisper по своему
    # кросс-аттеншену, поэтому НА ОДНОМ И ТОМ ЖЕ ТЕКСТЕ размер модели Whisper на
    # них не влияет: на английской фикстуре small и medium дали побуквенно
    # одинаковые списки слов (29 слов, те же тайминги до миллисекунды). На
    # русском medium меняет сам текст — 38 слов против 39 («насчет того» против
    # «о том», «в этой мире» против «в этом мире»), и вместе с текстом едет
    # сегментация; там, где слова совпали, тайминги снова совпадают точно.
    # Отсюда whisper_model="small": medium вдвое дороже, попадание в речь не
    # улучшает (25/53 мс у обоих), а текст на этом ролике портит.
    #
    # Цена — на том же 20-секундном ролике (12 ядер, без GPU, int8, 4 потока;
    # «тёплый» = модели уже загружены прогревом воркера, машина под нагрузкой,
    # разброс по времени до двух раз; пик RSS снят /usr/bin/time на ОДНОМ прогоне
    # в чистом процессе — от загрузки машины он почти не зависит):
    #
    #   бэкенд/модель          холодный   тёплый   пик RSS
    #   faster_whisper/small      7.2 с     3.7 с    1.0 ГБ
    #   faster_whisper/medium    16.3 с    12.3 с    2.0 ГБ
    #   whisperx/small           21.6 с    11.3 с    2.7 ГБ
    #   whisperx/medium          31.4 с    16.3 с    3.5 ГБ
    if _has_whisperx():
        return "whisperx"
    return "faster_whisper"


def _device_and_compute() -> tuple[str, str]:
    device = settings.whisper_device
    if device == "auto":
        device = "cuda" if _cuda_available() else "cpu"
    compute = settings.whisper_compute_type
    if compute == "auto":
        compute = "float16" if device == "cuda" else "int8"
    return device, compute


# ------------------------------------------------------------------ нормализация


def _clean(text: str) -> str:
    return text.strip()


def _finalize(raw: list[tuple[str, float, float, float]], *, duration: float) -> list[Word]:
    """Из сырых (text, start, end, prob) в list[Word]: чистка, монотонность, индексы.

    Индекс равен позиции в списке — на этот инвариант опирается весь EDL (§3).

    ⚠ Пола длительности здесь нет намеренно: 20 мс на слове «в» — это настоящая
    длительность звука, и врать про неё нарезке нельзя. Но у whisperx такие слова
    появляются (у faster_whisper их нет: он режет по своим сегментам), а 20 мс
    при 30 fps — 0.6 кадра, то есть подсветка слова физически не видна. Место
    этому ограничению — на выводе, в render_plan.word_window, а не здесь; там
    сейчас пол 40 мс ставится только при b <= a. Известное расхождение, чужой лейн.
    """
    words: list[Word] = []
    prev_end = 0.0
    for text, start, end, prob in raw:
        t = _clean(text)
        if not t:
            continue
        s = max(0.0, float(start))
        e = float(end)
        if e <= s:
            e = s + 0.06
        # ASR иногда отдаёт перекрывающиеся границы — выпрямляем, иначе субтитры дрожат.
        if s < prev_end:
            s = prev_end
            if e <= s:
                e = s + 0.06
        if duration > 0:
            s = min(s, duration)
            e = min(e, duration)
            if e <= s:
                continue
        words.append(
            Word(
                idx=len(words),
                text=t,
                start=round(s, 3),
                end=round(e, 3),
                prob=round(float(prob), 3),
            )
        )
        prev_end = e
    return words


# ------------------------------------------------- обрезка тишины на краях слова
#
# Оба бэкенда растягивают ПОСЛЕДНЕЕ слово перед паузой на саму паузу: на эталонном
# ролике whisperx отдаёт «других» 10.80..13.00, хотя речь там кончается на 11.17
# (замер энергии, tests/asr_accuracy.py --media). Для подсветки это ещё терпимо
# (слово просто висит), а вот для нарезки пауз — нет: director.build_cuts считает
# паузу как `w.start - prev.end`, и проглоченная словом тишина в неё не попадает.
# Пауза остаётся в ролике, причём внутри «ядра» куска, которое нельзя трогать.
#
# Поэтому границы слова подрезаются по энергии сигнала. Только внутрь: время речи
# мы не выдумываем, а отдаём назад то, что бэкенд прихватил из тишины.
#
# ⚠ Проверять обрезку метрикой «отклонение конца слова от энергии» нельзя: это
# тот же RMS по тому же wav, и она обязана улучшиться (537 → 14 мс на русском —
# согласие двух замеров энергии, а не независимая точность). Независимые
# подтверждения два: на фикстуре с РАЗМЕЧЕННЫМИ границами faster_whisper/medium
# идёт 185 → 119 мс, /small 234 → 216 (whisperx там не трогается вовсе — обрезать
# нечего); и нарезка пауз: build_cuts на том же ролике вырезает 0.98 с без
# обрезки против 3.44 с с ней — те самые паузы, спрятанные внутрь слов.

_ENV_HOP = 0.010  # шаг огибающей, с
_ENV_WIN = 0.020  # окно RMS, с
# Короче 150 мс — не пауза, а придыхание или атака согласной; трогать её значит
# резать речь ради статистики.
_TRIM_MIN = 0.15
_TRIM_MIN_WORD = 0.06  # столько слово живёт даже после обрезки
# Порог «речь/тишина» ставится между шумовым полом и уровнем речи самой записи:
# абсолютных дБ тут быть не может, громкость исходника не нормирована.
_TRIM_FLOOR_Q, _TRIM_SPEECH_Q = 10.0, 90.0
# Доля пути от шумового пола к уровню речи. Это ПОДГОНКА ПОД ОДИН РОЛИК, и знать
# об этом важнее, чем само значение: свип по samples/phase-0-source.mp4 даёт
# 0.2 → 273 мс, 0.35 → 132, 0.5 → 14, 0.65 → 54 (отклонение конца речи). Разброс
# в 20 раз от шага 0.15, n=1 — и мерено энергией по тому же wav, по которому
# считает сама обрезка, то есть замер согласованный, а не независимый.
# Второй ролик (фикстура, эталон размечен независимо) оптимума не подтверждает и
# не опровергает: там порог уходит на −66 дБ при шумовом поле −120, обрезка почти
# не срабатывает, и метрика от 0.2 до 0.8 только улучшается (218 → 168 мс на
# faster_whisper/small). Менять значение без третьего ролика с настоящим шумовым
# полом смысла нет; считать его найденным оптимумом — тоже.
_TRIM_MIX = 0.50
# Потолок в абсолютных дБ: на записи с громким фоном относительный порог поднялся
# бы внутрь речи. Выше него тишины не бывает — лучше не обрезать вовсе.
_TRIM_MAX_DB = -40.0
# Меньший разброс уровней — на записи нет тишины, отделять нечего.
_TRIM_MIN_RANGE_DB = 12.0
# Одиночный щелчок не должен держать границу: речью считается серия кадров.
_TRIM_RUN = 3
_TRIM_RUN_MIN = 3


def _envelope(wav: Path) -> tuple[np.ndarray, float] | None:
    """RMS-огибающая моно-wav в дБ и шаг кадра. None — если файл не PCM.

    Читается stdlib-модулем `wave`: ASR всё равно работает с wav, который сам же
    и извлёк (моно 16 кГц PCM16), а лишний запуск ffmpeg ради замера энергии —
    это ещё один процесс на каждый ролик.
    """
    # Разбор целиком внутри try: обещание «битый файл — просто без обрезки»
    # держится только так. У усечённого wav (файл дописан не до конца) нечётное
    # число байт, и np.frombuffer роняет ValueError уже ПОСЛЕ распознавания —
    # то есть задача падала бы на ровном месте, с готовым транскриптом в руках.
    try:
        with wave.open(str(wav), "rb") as f:
            if f.getsampwidth() != 2:
                return None
            sr, channels = f.getframerate(), f.getnchannels()
            raw = f.readframes(f.getnframes())
        samples = np.frombuffer(raw[: len(raw) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
        if channels > 1:
            samples = (
                samples[: len(samples) // channels * channels].reshape(-1, channels).mean(axis=1)
            )
    except Exception as e:  # noqa: BLE001 — не PCM, битый файл: обрезки просто не будет
        log.debug("огибающая недоступна (%s): %s", type(e).__name__, e)
        return None

    hop, win = int(sr * _ENV_HOP), int(sr * _ENV_WIN)
    if hop <= 0 or len(samples) < win:
        return None
    # Скользящее окно через кумулятивную сумму квадратов: матрица кадров на
    # трёхминутном ролике весила бы под полсотни мегабайт, а нужен один RMS.
    squares = np.concatenate(([0.0], np.cumsum(samples.astype(np.float64) ** 2)))
    starts = np.arange(1 + (len(samples) - win) // hop) * hop
    rms = np.sqrt((squares[starts + win] - squares[starts]) / win + 1e-12)
    return 20.0 * np.log10(rms + 1e-12), hop / sr


def _loud_mask(db: np.ndarray, threshold: float) -> np.ndarray:
    """Кадры, попавшие в серию из `_TRIM_RUN`, где громких не меньше `_TRIM_RUN_MIN`."""
    loud = (db > threshold).astype(np.float32)
    if len(loud) < _TRIM_RUN:
        return loud > 0
    kernel = np.ones(_TRIM_RUN, dtype=np.float32)
    return np.convolve(loud, kernel, mode="same") >= _TRIM_RUN_MIN


def trim_word_silence(words: list[Word], wav: Path) -> int:
    """Подрезать края слов до фактической речи. Правит список на месте.

    Возвращает число изменённых слов. Границы только сдвигаются ВНУТРЬ слова,
    поэтому монотонность (end[i] <= start[i+1]) сохраняется по построению.
    """
    env = _envelope(wav)
    if env is None or not words:
        return 0
    db, hop = env
    floor, speech = np.percentile(db, [_TRIM_FLOOR_Q, _TRIM_SPEECH_Q])
    if speech - floor < _TRIM_MIN_RANGE_DB:
        # Ровный уровень: либо сплошная речь без пауз, либо запись без динамики.
        # Порога, отделяющего тишину, здесь просто нет — не выдумываем его.
        log.debug("обрезка тишины пропущена: разброс уровней %.1f дБ", speech - floor)
        return 0
    threshold = min(float(floor + _TRIM_MIX * (speech - floor)), _TRIM_MAX_DB)
    mask = _loud_mask(db, threshold)

    changed = 0
    for w in words:
        i0 = max(0, round(w.start / hop))
        # Правая граница исключающая: кадр, начинающийся ровно на конце слова,
        # принадлежит уже следующему — иначе его речь удержала бы границу на месте.
        i1 = min(len(mask), round(w.end / hop))
        if i1 - i0 < 2:
            continue
        loud = np.nonzero(mask[i0:i1])[0]
        if len(loud) == 0:
            # Слово целиком под порогом — скорее ошибка порога, чем слова.
            continue
        # Время считается по НОМЕРУ кадра, а не от начала слова: слово начинается
        # между кадрами, и отсчёт от него сдвинул бы обе границы на полкадра.
        start = float(i0 + loud[0]) * hop
        end = float(i0 + loud[-1] + 1) * hop
        new_start = start if start - w.start >= _TRIM_MIN else w.start
        new_end = end if w.end - end >= _TRIM_MIN else w.end
        new_end = max(new_end, new_start + _TRIM_MIN_WORD)
        new_start = min(new_start, new_end - _TRIM_MIN_WORD)
        # Наружу не выпускаем: обрезка не имеет права ДОБАВИТЬ слову времени.
        new_start, new_end = max(new_start, w.start), min(new_end, w.end)
        if new_end - new_start < _TRIM_MIN_WORD:
            continue
        if new_start != w.start or new_end != w.end:
            w.start, w.end = round(new_start, 3), round(new_end, 3)
            changed += 1
    return changed


# ------------------------------------------------------------------ начало слова по звуку

# Субтитр обязан появиться вместе со звуком (ТЗ Cliply 1.0, P0: отклонение не
# больше 100 мс). Whisper — и API, и локальный — ставит начало слова после паузы
# неточно: на шести роликах прода 04.12.2026 у 28 % таких слов метка позже звука
# больше чем на 100 мс (до +300), у 9 % — раньше. Обрезка (`trim_word_silence`)
# двигает границу только внутрь слова и опоздавшее начало не лечит.
#
# Здесь начало слова ставится на фактическое начало речи по той же огибающей:
# это выравнивание по готовой дорожке там, где оно проверяемо, — на входе в
# речь после тишины. Внутри слитной фразы энергия границ слов не показывает, и
# метки распознавателя остаются как есть.
_SNAP_QUIET = 0.20  # столько тишины перед звуком — это начало речи, а не слог
_SNAP_REACH = 0.40  # дальше метку не двигаем: это уже другое слово или шум
_SNAP_MIN = 0.03  # меньшую поправку не видно: полтора кадра огибающей


def speech_onsets(mask: np.ndarray, hop: float) -> np.ndarray:
    """Моменты, где после тишины `_SNAP_QUIET` начинается речь, с."""
    quiet = max(1, round(_SNAP_QUIET / hop))
    loud = np.nonzero(mask)[0]
    out = [
        i * hop for i in loud
        if not mask[max(0, i - quiet):i].any() and (i >= quiet or i == loud[0])
    ]
    return np.asarray(out, dtype=np.float64)


def snap_word_onsets(words: list[Word], wav: Path) -> int:
    """Поставить начало слова на начало его звука. Правит список на месте.

    Возвращает число сдвинутых слов. Сдвиг — в обе стороны, но не раньше конца
    предыдущего слова и не позже собственного конца: порядок слов не меняется.
    """
    env = _envelope(wav)
    if env is None or not words:
        return 0
    db, hop = env
    floor, speech = np.percentile(db, [_TRIM_FLOOR_Q, _TRIM_SPEECH_Q])
    if speech - floor < _TRIM_MIN_RANGE_DB:
        return 0  # тишины на записи нет — входов в речь не видно
    threshold = min(float(floor + _TRIM_MIX * (speech - floor)), _TRIM_MAX_DB)
    onsets = speech_onsets(_loud_mask(db, threshold), hop)
    if len(onsets) == 0:
        return 0

    changed = 0
    for k, w in enumerate(words):
        at = float(onsets[int(np.abs(onsets - w.start).argmin())])
        shift = at - w.start
        if abs(shift) < _SNAP_MIN or abs(shift) > _SNAP_REACH:
            continue
        if k and at < words[k - 1].end:
            continue  # этот звук уже отдан предыдущему слову
        if k + 1 < len(words) and abs(words[k + 1].start - at) < abs(shift):
            continue  # вход в речь ближе к следующему слову — он его
        if at > w.end - _TRIM_MIN_WORD:
            continue
        w.start = round(at, 3)
        changed += 1
    return changed


# ------------------------------------------------------------------ сжатые слова

# Whisper (и API, и локальный) в слитной речи систематически отдаёт время слова
# стоящему перед ним предлогу: «с» звучит 0.60 с, а «Магой» за ним — 0.06;
# «в» — 0.36, «таком» — 0.04; «с» — 2.74, «нами» — 0.14 (ролик владельца
# 06.12.2026, 12 таких пар на 160 слов). Субтитр проявляет слово по его метке —
# главное слово фразы вставало на полсекунды позже звука и тут же уходило.
# Энергия здесь не помощник: речь слитная, границы слов в огибающей не видно.
# Поэтому мерило — сколько слово ДОЛЖНО звучать по числу букв: сжатое слово
# забирает недостающее у раздутого соседа, а предлог, растянутый на секунды,
# встаёт вплотную к своему слову (он проклитика и отдельно не произносится).
_SPEECH_BASE = 0.06  # с на слово: смычка, пауза между словами
_SPEECH_PER_LETTER = 0.065  # с на букву: ~15 букв в секунду, обычная речь
_SQUEEZED_SHARE = 0.5  # короче этой доли ожидаемого — слово сжато
_SQUEEZED_MAX = 0.16  # и короче этого: скороговорку длинного слова не трогаем
_TOUCH = 0.05  # слова «вплотную»: между ними нет паузы
_KEEP_SHARE = 0.8  # столько от ожидаемого сосед оставляет себе
# Служебные слова, которые произносятся слитно со следующим и сами не тянутся.
# Местоимения («мы», «я») сюда не входят: их говорят и отдельно, с паузой после.
_PROCLITICS = frozenset(
    "в во с со к ко у о об и а на по за от из до не ни но да для при про над под без".split()
)
_PROCLITIC_STRETCH = 0.3  # предлог длиннее — в его окне сидит пауза
_PROCLITIC_ROOM = 1.5  # столько ожидаемых длительностей ему остаётся


def expected_duration(text: str) -> float:
    """Сколько слово звучит в обычной речи, с. Цифра читается словом (≈3 буквы)."""
    letters = sum(3 if ch.isdigit() else 1 for ch in text if ch.isalnum())
    return min(0.9, _SPEECH_BASE + _SPEECH_PER_LETTER * max(1, letters))


def repair_squeezed_words(words: list[Word]) -> int:
    """Вернуть сжатым словам их время. Правит список на месте, порядок не меняет.

    Возвращает число передвинутых границ.
    """
    changed = 0
    for k, w in enumerate(words):
        want = expected_duration(w.text)
        short = want - (w.end - w.start)
        if (w.end - w.start) >= min(_SQUEEZED_MAX, _SQUEEZED_SHARE * want):
            continue
        prev = words[k - 1] if k else None
        nxt = words[k + 1] if k + 1 < len(words) else None
        if prev is not None and w.start - prev.end < _TOUCH:
            # Конец сжатого слова верен (с него начинается следующее), граница
            # с предыдущим уехала вправо — возвращаем её.
            spare = (prev.end - prev.start) - max(_TRIM_MIN_WORD, _KEEP_SHARE * expected_duration(prev.text))
            take = min(short, spare)
            if take >= _SNAP_MIN:
                cut = round(w.start - take, 3)
                prev.end, w.start = min(prev.end, cut), cut
                changed += 1
                continue
        if nxt is not None and nxt.start - w.end < _TOUCH:
            # Слово после паузы: его начало верно, а конец отдан следующему.
            spare = (nxt.end - nxt.start) - max(_TRIM_MIN_WORD, _KEEP_SHARE * expected_duration(nxt.text))
            take = min(short, spare)
            if take >= _SNAP_MIN:
                cut = round(w.end + take, 3)
                w.end, nxt.start = cut, max(nxt.start, cut)
                changed += 1
                continue
        if prev is not None:
            # Соседям отдать нечего — слово растёт назад, в паузу перед собой.
            room = w.start - prev.end
            take = min(short, room)
            if take >= _SNAP_MIN:
                w.start = round(w.start - take, 3)
                changed += 1
    for k, w in enumerate(words[:-1]):
        # Предлог, растянутый на паузу, встаёт к слову, к которому он относится.
        nxt = words[k + 1]
        if (
            w.text.strip().lower() in _PROCLITICS
            and w.end - w.start > _PROCLITIC_STRETCH
            and nxt.start - w.end < _TOUCH
        ):
            start = round(w.end - _PROCLITIC_ROOM * expected_duration(w.text), 3)
            if start - w.start >= _SNAP_MIN:
                w.start = start
                changed += 1
    return changed


# ------------------------------------------------------------------ неуслышанная речь

# Whisper слушает запись на ОДНОМ языке. Ролик владельца 07.12.2026 (58 с):
# 46 секунд узбекской речи, потом 12 русской — слова вышли только у русского
# хвоста, и монтаж вырезал первые 38.6 с как «тишину». Тишина там, где не
# говорят, а не там, где распознавание не поняло: детектор голоса (Silero из
# faster-whisper, локальный и бесплатный) языка не знает и слышит речь любую.
# Куски речи без единого слова уходят режиссёру как неприкосновенные
# (`director.keep_unheard_speech`).
UNHEARD_MIN = 2.0  # короче — мычание, смех, вдох: их резать можно, как раньше
# Кусок без слов, который уже стоит показать модели текста. Короче, чем
# `UNHEARD_MIN`: владелец 09.12.2026 — «когда говорят на одном языке и на
# русском, то русский не показывает субтитры». Короткую русскую реплику (1-2 с)
# между фразами на другом языке первый проход пропускает, а порог в 2 с
# оставлял её без субтитра. Не вырезается такой кусок по-прежнему только от
# 2 с: секундный смех или вздох монтаж режет, как раньше.
FILL_MIN = 1.0
UNHEARD_WORD_PAD = 0.25  # край слова неточен — речь у самого слова «услышана»
_UNHEARD_JOIN_MS = 500  # пауза короче — та же реплика


def _speech_spans(wav: Path, join_ms: int = _UNHEARD_JOIN_MS) -> list[tuple[float, float]]:
    """Отрезки речи по детектору голоса, секунды. `join_ms` — пауза, что их делит."""
    stat = wav.stat()
    return list(_speech_spans_cached(str(wav), stat.st_size, stat.st_mtime_ns, join_ms))


@functools.lru_cache(maxsize=4)
def _speech_spans_cached(
    path: str, _size: int, _mtime: int, join_ms: int
) -> tuple[tuple[float, float], ...]:
    from faster_whisper.audio import decode_audio
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    audio = decode_audio(path, sampling_rate=16000)
    stamps = get_speech_timestamps(
        audio, VadOptions(min_silence_duration_ms=join_ms, speech_pad_ms=100)
    )
    return tuple((float(s["start"]) / 16000, float(s["end"]) / 16000) for s in stamps)


def unheard_speech(
    words: Sequence[Word], spans: Sequence[tuple[float, float]], min_len: float = UNHEARD_MIN
) -> list[tuple[float, float]]:
    """Отрезки речи не короче `min_len`, в которых распознавание не дало ни слова."""
    taken = sorted((w.start - UNHEARD_WORD_PAD, w.end + UNHEARD_WORD_PAD) for w in words)
    out: list[tuple[float, float]] = []
    for start, end in spans:
        cursor = start
        for a, b in taken:
            if b <= cursor:
                continue
            if a >= end:
                break
            if a - cursor >= min_len:
                out.append((round(cursor, 3), round(a, 3)))
            cursor = max(cursor, b)
        if end - cursor >= min_len:
            out.append((round(cursor, 3), round(end, 3)))
    return out


def find_unheard_speech(
    words: Sequence[Word], wav: Path, min_len: float = UNHEARD_MIN
) -> list[tuple[float, float]]:
    """То же по файлу. Любой сбой детектора — пустой список: монтаж как раньше."""
    if os.environ.get("KEEP_UNHEARD_SPEECH", "1") == "0":
        return []
    try:
        return unheard_speech(words, _speech_spans(wav), min_len)
    except Exception as e:  # noqa: BLE001 — защита не должна ронять распознавание
        log.warning("детектор голоса не справился (%s: %s) — неуслышанная речь не ищется",
                    type(e).__name__, e)
        return []


# ------------------------------------------------------------------ слова на речь без слов
#
# Речь, которую основной проход не понял (другой язык), распознаётся заново —
# кусками, моделью текста (просьба владельца 08.12.2026: «узбекский всё равно
# не отображается, именно субтитры»; в его ролике оказался таджикский
# вперемешку с русским). Проба на этом ролике 08.12.2026:
# - gpt-transcribe без подсказки языка сам слышит язык КАЖДОГО куска и пишет
#   таджикский кириллицей («Ҳама касам мешинем, бозӣ мекунем, братя»);
#   неразборчивое отмечает многоточием, а не выдумывает;
# - подсказку из нескольких языков (`languages[]` = ru, uz, tg) API отклоняет
#   (400 invalid_value) — поэтому куски уходят без подсказки;
# - локальный Whisper на той же речи даёт бессмыслицу и с uz, и с tg (и семь
#   минут процессора на минуту звука) — бесплатного пути нет.
#
# Кусок короткий, чтобы слова встали у своего звука: модель текста границ слов
# не отдаёт, и текст куска раскладывается по его отрезкам речи пропорционально
# буквам; дальше их уточняет выравнивание по звуку (`align.py`), если оно есть.
#
# Цена — цена модели текста за минуту такой речи (gpt-transcribe: $0.0045).
# `ASR_FILL_UNHEARD=off` — речь остаётся в монтаже без субтитров.
FILL_CHUNK = 12.0  # кусок длиннее режется по паузам: дальше слова уплывают от звука
_FILL_PIECE_MS = 250  # пауза, которая делит реплику на отрезки
_FILL_EDGE = 0.15  # запас звука по краям куска
_FILL_MAX_RATE = 26.0  # букв в секунду речи; больше человек не говорит — выдумка
_FILL_PROB = 0.7  # уверенность слов без своих границ: ниже расслышанных, выше порога
_FILL_APOSTROPHES = str.maketrans({"ʻ": "'", "ʼ": "'", "‘": "'", "’": "'", "`": "'"})
_FILL_UNCLEAR = re.compile(r"\s*(?:\.{2,}|…)")  # так модель текста отмечает неразборчивое


_FILL_NEAR = 4.0  # с: так далеко Whisper уносит фразу от её звука
_FILL_SAME = 0.6  # доля слов куска, уже стоящих рядом: кусок — повтор, а не новая речь


def fill_mode() -> str:
    mode = os.environ.get("ASR_FILL_UNHEARD", "api").strip().lower()
    return "off" if mode in ("off", "0", "false", "no", "none") else "api"


def fill_chunks(
    unheard: Sequence[tuple[float, float]], pieces: Sequence[tuple[float, float]]
) -> list[list[tuple[float, float]]]:
    """Отрезки речи внутри неуслышанного → куски не длиннее `FILL_CHUNK`."""
    chunks: list[list[tuple[float, float]]] = []
    for start, end in unheard:
        inside = [(max(a, start), min(b, end)) for a, b in pieces if min(b, end) - max(a, start) > 0.2]
        chunk: list[tuple[float, float]] = []
        for piece in inside or [(start, end)]:
            if chunk and piece[1] - chunk[0][0] > FILL_CHUNK:
                chunks.append(chunk)
                chunk = []
            chunk.append(piece)
        if chunk:
            chunks.append(chunk)
    return chunks


def lay_on_speech(
    tokens: Sequence[str], pieces: Sequence[tuple[float, float]], prob: float = _FILL_PROB
) -> list[tuple[str, float, float, float]]:
    """Слова куска по его отрезкам речи: времени — по буквам, паузы пропускаются."""
    weights = [max(1, len(_key(t))) for t in tokens]
    total = float(sum(weights))
    lengths = [b - a for a, b in pieces]
    speech = sum(lengths)
    out: list[tuple[str, float, float, float]] = []
    acc = 0.0
    for token, weight in zip(tokens, weights):
        x0 = speech * acc / total
        acc += weight
        x1 = speech * acc / total
        # Слово живёт в отрезке, где лежит его середина: через паузу не тянется.
        mid, i, before = (x0 + x1) / 2, 0, 0.0
        while i < len(pieces) - 1 and mid > before + lengths[i]:
            before += lengths[i]
            i += 1
        a = pieces[i][0]
        start = a + max(0.0, x0 - before)
        stop = a + min(lengths[i], x1 - before)
        out.append((token, round(start, 3), round(max(stop, start + 0.06), 3), prob))
    return out


def _believable(tokens: Sequence[str], speech: float) -> bool:
    """Текст куска похож на то, что в нём сказано: читаемое письмо, людской темп."""
    letters = [ch for t in tokens for ch in t if ch.isalpha()]
    if not letters or speech <= 0:
        return False
    foreign = sum(1 for ch in letters
                  if not unicodedata.name(ch, "").startswith(("LATIN", "CYRILLIC")))
    return foreign / len(letters) <= 0.2 and len(letters) / speech <= _FILL_MAX_RATE


def _already_heard(tokens: Sequence[str], words: Sequence[Word], start: float, end: float) -> bool:
    """Слова куска уже стоят рядом: Whisper унёс фразу от её звука.

    Без выравнивания по звуку слова бывают на 2-3 с раньше речи, и сама речь
    тогда выглядит «речью без слов». Второй раз те же слова в субтитры не идут.
    """
    near = [_key(w.text) for w in words if start - _FILL_NEAR <= w.mid <= end + _FILL_NEAR]
    mine = [_key(t) for t in tokens]
    if not near or not mine:
        return False
    from difflib import SequenceMatcher

    blocks = SequenceMatcher(None, near, mine, autojunk=False).get_matching_blocks()
    return sum(block.size for block in blocks) >= _FILL_SAME * len(mine)


def _slice_wav(wav: Path, start: float, end: float, dst: Path) -> Path:
    with wave.open(str(wav), "rb") as f:
        sr, width, channels = f.getframerate(), f.getsampwidth(), f.getnchannels()
        f.setpos(min(f.getnframes(), max(0, int(start * sr))))
        raw = f.readframes(max(0, int((end - start) * sr)))
    with wave.open(str(dst), "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(width)
        out.setframerate(sr)
        out.writeframes(raw)
    return dst


def _fill_text(clip: Path, client: Any, prompt: str | None = None) -> tuple[str, set[str]]:
    """Кусок моделью текста: её текст и языки, которые она в нём назвала."""
    # Подсказка — только когда она есть: без неё запрос тот же, что и раньше.
    hint = {"prompt": prompt} if prompt else {}
    payload = _text_request(clip, "audio/wav", language=None, client=client, **hint)
    text = _FILL_UNCLEAR.sub("", str(payload.get("text") or "")).translate(_FILL_APOSTROPHES)
    heard = {
        str(item.get("code") or "").strip().lower()
        for item in payload.get("languages") or [] if isinstance(item, dict)
    }
    return text, heard - {""}


def _ask_in_cyrillic(clip: Path, client: Any) -> tuple[str, set[str]]:
    """Тот же кусок ещё раз, с подсказкой письма. Пустой текст — ответ не годится."""
    text, heard = _fill_text(clip, client, _TAJIK_PROMPT)
    latin, cyrillic = _scripts(text)
    if not cyrillic or latin > cyrillic:
        return "", heard
    # Модель, которой нечего сказать о звуке, возвращает саму подсказку.
    hint = {_key(t) for t in _TAJIK_PROMPT.split()}
    mine = [_key(t) for t in _text_tokens(text)]
    if mine and sum(1 for t in mine if t in hint) >= _HINT_ECHO * len(mine):
        return "", set()
    return text, heard


def fill_unheard(result: ASRResult, wav: Path) -> int:
    """Дать слова речи, которую основной проход не понял. Отдаёт, сколько слов.

    Любой сбой — ноль: речь остаётся в монтаже без субтитров, как до этого.
    Звук уходит модели один раз на запись (`fill_tried`): кусок, на который она
    не ответила, второй запрос не разговорит, а стоит он тех же денег.
    """
    if result.meta.get("fill_tried") or fill_mode() == "off" or not (
        settings.openai_asr_text_model and (settings.openai_asr_api_key or settings.openai_api_key)
    ):
        return 0
    unheard = find_unheard_speech(result.words, wav, FILL_MIN)
    if not unheard:
        return 0
    added: list[tuple[str, float, float, float]] = []
    seconds, chunks = 0.0, []
    # Ответы по кускам: [отрезки речи, файл куска, текст]. Письмо записи видно
    # только по всем кускам сразу, поэтому слова из них собираются после.
    answers: list[list] = []
    languages: set[str] = set()
    workdir: Path | None = None

    def sent(pieces: Sequence[tuple[float, float]]) -> float:
        return pieces[-1][1] - pieces[0][0] + 2 * _FILL_EDGE

    try:
        workdir = Path(tempfile.mkdtemp(prefix="reelbot-asr-fill-"))
        chunks = fill_chunks(unheard, _speech_spans(wav, _FILL_PIECE_MS))
        with _openai_client() as client:
            for n, pieces in enumerate(chunks):
                start = max(0.0, pieces[0][0] - _FILL_EDGE)
                clip = _slice_wav(wav, start, pieces[-1][1] + _FILL_EDGE, workdir / f"{n}.wav")
                result.meta["fill_tried"] = True
                text, heard = _fill_text(clip, client)
                seconds += sent(pieces)
                languages |= heard
                answers.append([pieces, clip, text])
            # Кусок таджикской записи, вышедший латиницей, спрашивается ещё раз
            # с подсказкой письма (раздел «одно письмо на запись»).
            if is_tajik(
                [text for *_, text in answers] + [w.text for w in result.words],
                result.language, [*languages, str(result.meta.get("heard_language") or "")],
            ):
                for answer in answers:
                    latin, cyrillic = _scripts(answer[2])
                    if latin <= cyrillic:
                        continue
                    try:
                        again, heard = _ask_in_cyrillic(answer[1], client)
                        seconds += sent(answer[0])
                        languages |= heard
                    except Exception as e:  # noqa: BLE001 — первый ответ уже есть
                        log.warning("кусок с подсказкой письма не распознан (%s: %s) — "
                                    "латиница переписывается по буквам", type(e).__name__, e)
                        break
                    if again:
                        answer[2] = again
    except Exception as e:  # noqa: BLE001 — без этих слов ролик всё равно соберётся
        log.warning("речь без слов распознана не вся (%s: %s) — остальное без субтитров",
                    type(e).__name__, e)
    finally:
        if workdir is not None:
            shutil.rmtree(workdir, ignore_errors=True)
    for pieces, _clip, text in answers:
        raw = lay_on_speech(_text_tokens(text), pieces)
        tokens = [t for t, *_ in raw]
        if _believable(tokens, sum(b - a for a, b in pieces)) and not _already_heard(
            tokens, result.words, pieces[0][0], pieces[-1][1]
        ):
            added += raw
    if languages:
        result.meta["fill_languages"] = sorted(
            languages | set(result.meta.get("fill_languages") or []))
    if seconds:
        price = OPENAI_TEXT_PRICE_PER_MIN.get(settings.openai_asr_text_model, 0.006)
        result.meta["cost_usd"] = round(
            float(result.meta.get("cost_usd", 0.0)) + seconds / 60.0 * price, 5)
    if not added:
        return 0
    merged = sorted([(w.text, w.start, w.end, w.prob) for w in result.words] + added,
                    key=lambda item: item[1])
    result.words = _finalize(merged, duration=result.duration)
    result.meta["filled_words"] = int(result.meta.get("filled_words", 0)) + len(added)
    log.info("речь без слов распознана моделью текста: %d слов в %d кусках (%.0f с)",
             len(added), len(chunks), seconds)
    return len(added)


# ------------------------------------------------------------------ язык и галлюцинации

# Whisper учили на видео с субтитрами, и на музыке, шуме и ЧУЖОМ языке он
# дописывает то, чем такие субтитры кончаются, — подпись их автора. На проде
# 01-02.12.2026 два ролика на китайском при языке, зашитом как русский, вышли с
# единственной «репликой» «Субтитры создавал DimaTorzok». Уверенность слов у
# такой подписи высокая (0.8+), порог `whisper_min_confidence` её не ловит.
_CREDITS = re.compile(
    r"субтитр\w*\s+(?:создавал\w*|сделал\w*|делал\w*|подогнал\w*|подготовил\w*|предоставил\w*)"
    r"|dimatorzok|редактор\s+субтитров|корректор\s+[а-яё]\."
    r"|amara\.org|subtitles\s+by\b|субтитры\s+от\s+сообщества",
    re.IGNORECASE,
)


def is_credits(text: str) -> bool:
    """Подпись автора субтитров, которую Whisper выдумывает вместо речи."""
    return bool(_CREDITS.search(text or ""))


# Когда верить определённому языку больше, чем настроенному. Настроенный язык
# (`WHISPER_LANGUAGE=ru`) — это «наши пользователи говорят по-русски», и короткую
# русскую реплику Whisper изредка принимает за украинский или болгарский.
# Поэтому чужой язык берётся, только когда модель в нём уверена, а настроенному
# не оставила почти ничего.
LANGUAGE_SWITCH_PROB = 0.8
LANGUAGE_KEEP_PROB = 0.1


# Таджикский и персидский — одна речь в двух письмах, и Whisper таджикскую запись
# часто называет персидской. Персидский он пишет вязью, которой в шрифтах
# субтитров нет (`unreadable_share` — ролик уходил в отказ), а таджикский —
# кириллицей. Поэтому услышанный персидский распознаётся как таджикский
# (просьба владельца 06.12.2026): читаемые субтитры вместо отказа.
CYRILLIC_TWIN: dict[str, str] = {"fa": "tg"}


def choose_language(
    configured: str | None,
    detected: str | None,
    probability: float,
    all_probs: dict[str, float] | None = None,
) -> str | None:
    """На каком языке распознавать: настроенном или услышанном в записи.

    Без настроенного языка — услышанный (прежнее «автоопределение»). С
    настроенным он остаётся, пока запись не говорит уверенно обратное.
    """
    twin = CYRILLIC_TWIN.get(detected or "", detected)
    if not configured:
        return twin or None
    if not detected or detected == configured:
        return configured
    kept = float((all_probs or {}).get(configured, 0.0))
    if probability >= LANGUAGE_SWITCH_PROB and kept < LANGUAGE_KEEP_PROB:
        return twin
    return configured


def unreadable_share(words: list[Word]) -> float:
    """Доля букв, которые субтитры нарисовать не могут: не кириллица и не латиница.

    Шрифты тем несут эти два письма. Иероглифы, вязь и слоговые письма в них
    отсутствуют: субтитр вышел бы рядом пустых прямоугольников.
    """
    letters = [ch for w in words for ch in w.text if ch.isalpha()]
    if not letters:
        return 0.0
    foreign = sum(
        1 for ch in letters
        if not unicodedata.name(ch, "").startswith(("LATIN", "CYRILLIC"))
    )
    return foreign / len(letters)


# ------------------------------------------------------------------ одно письмо на запись
#
# Ролик владельца 09.12.2026: таджикская речь, а в субтитрах «Assalomu alaykum»,
# «Tojikiston so'mdan», «Rost» латиницей, рядом «Салом хоҳар» кириллицей и слово
# «panҷоҳ» двумя письмами сразу. Причина — куски речи модель текста слушает по
# одному и без подсказки языка (`fill_unheard`): короткая реплика на слух
# подходит и таджикскому, и узбекскому, и кусок выходит узбекской латиницей.
# Свести куски к одному письму было некому.
#
# Таджикский пишется кириллицей, латиница в нём — ошибка письма, а не выбор.
# Поэтому в таджикской записи:
# - кусок, вышедший латиницей, спрашивается у модели текста ещё раз с подсказкой
#   (`prompt`; по документации OpenAI, сверено 09.12.2026, он в том числе
#   «выбирает письмо языка») — тогда слова расслышаны заново, таджикскими;
# - что осталось латиницей — переписывается кириллицей по буквам
#   (`unify_script`): узбекская латиница передаёт таджикскую речь звук в звук
#   («panjoh» → «панҷоҳ», «mayda» → «майда»), так что слово остаётся верным.
#
# ⚠ Живым запросом подсказка не проверена: ключа OpenAI на машине разработки
# нет. Поэтому её отказ ничего не ломает: первый ответ уже на руках, и письмо
# выправляет буквенная замена. Локальный Whisper здесь не помощник — проба на
# этом ролике: small на `tg` пишет бессмыслицу, large-v3-turbo переводит речь
# на английский («You don't need $5.5»).
#
# Узбекская запись остаётся латиницей: это её письмо. Таджикскую речь выдают
# язык записи, язык, названный моделью текста в ответе (`languages`), и буквы
# ҷ ӣ ӯ — их нет ни в русском, ни в узбекском, ни в казахском письме.
_TAJIK_CODES = frozenset({"tg", "tgk", "fa", "fas", "per", "pes", "prs"})
_TAJIK_LETTERS = frozenset("ҷӣӯҶӢӮ")
# Контекст записи на её языке и её письмом — так подсказку велит писать
# документация («о записи, а не о задаче», «на языке звука»).
_TAJIK_PROMPT = "Гуфтугӯ ба забони тоҷикӣ, бо хатти кириллӣ. Баъзан ба русӣ ҳам гап мезананд."
_HINT_ECHO = 0.6  # такая доля слов ответа из самой подсказки — модель её вернула
_QUOTES = "'ʻʼ‘’`"
_LATIN_RUN = re.compile(
    r"[A-Za-zÀ-ÖØ-öø-ɏ](?:[A-Za-zÀ-ÖØ-öø-ɏ]|(?<=[oOgG])[" + _QUOTES + r"]"
    r"|[" + _QUOTES + r"](?=[A-Za-zÀ-ÖØ-öø-ɏ]))*"
)
_TG_PAIRS = {"sh": "ш", "ch": "ч", "zh": "ж", "kh": "х", "gh": "ғ", "o'": "ӯ", "g'": "ғ",
             "yo": "ё", "yu": "ю", "ya": "я", "ye": "е"}
_TG_LETTERS = {
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "ҳ", "i": "и",
    "j": "ҷ", "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п", "q": "қ", "r": "р",
    "s": "с", "t": "т", "u": "у", "v": "в", "w": "в", "x": "х", "y": "й", "z": "з",
    "ū": "ӯ", "ī": "ӣ", "ş": "ш", "ç": "ч", "ğ": "ғ",
}


def _scripts(text: str) -> tuple[int, int]:
    """Сколько в тексте букв латиницы и сколько кириллицы."""
    latin = cyrillic = 0
    for ch in text:
        if ch.isalpha():
            name = unicodedata.name(ch, "")
            latin += name.startswith("LATIN")
            cyrillic += name.startswith("CYRILLIC")
    return latin, cyrillic


def is_tajik(texts: Sequence[str], language: str = "", heard: Sequence[str] = ()) -> bool:
    """В записи таджикская речь: так назван язык или так написаны слова."""
    if language in _TAJIK_CODES or _TAJIK_CODES.intersection(heard):
        return True
    return any(ch in _TAJIK_LETTERS for text in texts for ch in text)


def heard_languages(result: ASRResult) -> list[str]:
    """Языки, названные моделями по ходу распознавания, кроме итогового."""
    meta = result.meta
    return [str(meta.get("heard_language") or ""), *(meta.get("fill_languages") or [])]


def _tajik_letters(run: str, *, opens_word: bool) -> str:
    """Отрезок латиницы → таджикская кириллица, регистр сохраняется."""
    low = run.lower()
    for quote in _QUOTES[1:]:
        low = low.replace(quote, "'")
    out: list[str] = []
    i = 0
    while i < len(low):
        pair, size = low[i:i + 2], 1
        if pair == "iy" and i and i + 2 == len(low):
            to, size = "ӣ", 2  # «tojikiy» → «тоҷикӣ»
        elif pair in _TG_PAIRS:
            to, size = _TG_PAIRS[pair], 2
        elif low[i] == "e" and i == 0 and opens_word:
            to = "э"
        elif low[i] == "'":
            to = "ъ"  # «ma'no» → «маъно»
        else:
            bare = unicodedata.normalize("NFD", low[i])[0]
            to = _TG_LETTERS.get(low[i]) or _TG_LETTERS.get(bare) or run[i]
        out.append(to.upper() if run[i].isupper() else to)
        i += size
    return "".join(out)


def to_tajik_cyrillic(token: str) -> str:
    """Латиница слова — кириллицей; знаки и уже кириллические буквы на местах."""
    def swap(m: re.Match) -> str:
        before = token[:m.start()]
        return _tajik_letters(m.group(), opens_word=not any(ch.isalpha() for ch in before))

    return _LATIN_RUN.sub(swap, token)


def _is_name(token: str) -> bool:
    """«iPhone», «BMW», «4K»: цифра или заглавная буква не в начале слова."""
    letters = [ch for ch in token if ch.isalpha()]
    return any(ch.isdigit() for ch in token) or any(ch.isupper() for ch in letters[1:])


def unify_script(words: list[Word], language: str = "", heard: Sequence[str] = ()) -> int:
    """Таджикская запись — кириллицей. Правит текст слов на месте, отдаёт число.

    Времени слов не трогает. Латиницей остаются названия: слово из
    `ASR_KEYTERMS`, слово с цифрой или заглавной внутри и слово с заглавной
    посреди кириллической фразы («ман Instagram дорам»). Фраза, записанная
    латиницей целиком, переписывается вся: заглавная там — обычное имя.
    """
    if not words or not is_tajik([w.text for w in words], language, heard):
        return 0
    keep = {_key(part) for term in _keywords() for part in term.split()}
    changed = 0
    phrase: list[Word] = []
    for n, word in enumerate(words):
        phrase.append(word)
        if n < len(words) - 1 and not word.text.rstrip("\"'»”)").endswith((".", "!", "?", "…")):
            continue
        counts = [_scripts(w.text) for w in phrase]
        latin_words = sum(1 for latin, cyrillic in counts if latin and not cyrillic)
        whole = 2 * latin_words > sum(1 for latin, cyrillic in counts if latin or cyrillic)
        for at, (w, (latin, cyrillic)) in enumerate(zip(phrase, counts)):
            if not latin:
                continue
            if not cyrillic:  # слово из двух писем названием не бывает
                if _key(w.text) in keep or _is_name(w.text):
                    continue
                first = next(ch for ch in w.text if ch.isalpha())
                if not whole and at and first.isupper():
                    continue
            text = to_tajik_cyrillic(w.text)
            if text != w.text:
                w.text = text
                changed += 1
        phrase = []
    return changed


# ------------------------------------------------------------------ бэкенды


def _local_model(model_name: str) -> Any:
    """Локальная модель faster-whisper; грузится один раз на процесс."""
    from faster_whisper import WhisperModel

    device, compute = _device_and_compute()
    key = ("fw", model_name, device, compute, settings.whisper_cpu_threads)
    model = _MODEL_CACHE.get(key)
    if model is None:
        log.info("загружаю faster-whisper %s (%s/%s)", model_name, device, compute)
        model = WhisperModel(
            model_name,
            device=device,
            compute_type=compute,
            cpu_threads=settings.whisper_cpu_threads,
        )
        _MODEL_CACHE[key] = model
    return model


@_one_at_a_time
def _transcribe_faster_whisper(wav: Path, *, language: str | None, model_name: str) -> ASRResult:
    model = _local_model(model_name)
    device, compute = _device_and_compute()

    def run(lang: str | None):
        return model.transcribe(
            str(wav),
            language=lang or None,
            word_timestamps=True,
            beam_size=settings.whisper_beam_size,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
            # Whisper без этого зацикливается и дописывает несказанное.
            condition_on_previous_text=False,
        )

    # Сначала слушаем, на каком языке запись, и только потом решаем, верить ли
    # настроенному: язык, зашитый поверх чужой речи, даёт не плохой транскрипт,
    # а выдуманный (см. `_CREDITS`). Определение языка — один проход кодировщика
    # по первым 30 с, и оно делается ДО выдачи сегментов (они ленивые): если
    # язык совпал с настроенным, второй вызов не нужен и цена прежняя.
    segments, info = run(None)
    heard = getattr(info, "language", None)
    chosen = choose_language(
        language, heard, float(getattr(info, "language_probability", 0.0) or 0.0),
        dict(getattr(info, "all_language_probs", None) or []),
    )
    if chosen != heard:
        segments, info = run(chosen)
    elif language and chosen != language:
        log.info(
            "язык записи — %s (уверенность %.2f), а не настроенный %s: распознаю на нём",
            heard, info.language_probability, language,
        )

    raw: list[tuple[str, float, float, float]] = []
    texts: list[str] = []
    dropped = 0
    for seg in segments:
        seg_words = list(getattr(seg, "words", None) or [])
        if not seg_words:
            continue
        if is_credits(seg.text):
            dropped += 1
            log.info("отброшена выдуманная подпись субтитров: %r", seg.text)
            continue
        probs = [float(getattr(w, "probability", 1.0) or 0.0) for w in seg_words]
        avg = sum(probs) / len(probs)
        # Галлюцинации на музыке/шуме: низкая средняя уверенность слов.
        if avg < settings.whisper_min_confidence:
            dropped += 1
            log.debug("отброшен сегмент (conf=%.2f): %r", avg, seg.text)
            continue
        texts.append(seg.text)
        for w in seg_words:
            raw.append(
                (w.word, w.start, w.end, float(getattr(w, "probability", 1.0) or 1.0))
            )

    duration = float(getattr(info, "duration", 0.0) or 0.0)
    return ASRResult(
        words=_finalize(raw, duration=duration),
        language=getattr(info, "language", language or "") or "",
        backend="faster_whisper",
        model=model_name,
        duration=duration,
        dropped_segments=dropped,
        raw_text=" ".join(t.strip() for t in texts).strip(),
        meta={"device": device, "compute_type": compute},
    )


def _limit_torch_threads() -> None:
    """Ограничить потоки torch тем же числом, что и ctranslate2.

    `whisperx.load_model(threads=...)` держит только распознавание; выравнивание
    считает torch, а он по умолчанию берёт все ядра — тот самый пик тока, из-за
    которого гаснет ноутбук (см. _ffmpeg_cmd в core/proc.py). Замерено: на 20 с
    ролике 4 потока против «всех» дают 22.2 с против 21.3 с (разница в пределах
    разброса), зато средняя загрузка падает с 345% до 256%.
    """
    try:
        import torch

        torch.set_num_threads(max(1, settings.whisper_cpu_threads))
    except Exception as e:  # noqa: BLE001 — ограничение потоков не условие работы
        log.debug("не удалось ограничить потоки torch: %s", e)


def _whisperx_model(model_name: str, language: str | None):
    """Модель whisperx из кеша. Ключ включает язык: он влияет на загрузку."""
    import whisperx  # type: ignore[import-not-found]

    device, compute = _device_and_compute()
    key = ("wx", model_name, device, compute, language or "")
    model = _MODEL_CACHE.get(key)
    if model is None:
        log.info("загружаю whisperx %s (%s/%s)", model_name, device, compute)
        # threads обязателен: без него whisperx берёт все ядра, а это тот самый
        # пик тока, из-за которого ноутбук гаснет (см. _ffmpeg_cmd в core/proc.py).
        model = whisperx.load_model(
            model_name,
            device,
            compute_type=compute,
            language=language or None,
            threads=settings.whisper_cpu_threads,
        )
        _MODEL_CACHE[key] = model
    return model


@_one_at_a_time
def _transcribe_whisperx(wav: Path, *, language: str | None, model_name: str) -> ASRResult:
    """whisperx с откатом на faster_whisper на ЛЮБОМ его отказе.

    Раньше откат стоял только вокруг модели выравнивания, а рядом лежат ещё три
    места, где whisperx падает штатно: загрузка весов (сеть, HF_HUB_DOWNLOAD_TIMEOUT),
    нехватка памяти на torch (2.7 ГБ против 1.0 ГБ у faster_whisper) и битый кеш.
    Пайплайн вызывает transcribe() без обработчика — любой из них ронял задачу,
    хотя рабочий бэкенд лежит рядом и даёт хоть и более грубые, но границы.
    """
    try:
        return _whisperx_impl(wav, language=language, model_name=model_name)
    except Exception as e:  # noqa: BLE001 — падение бэкенда не должно ронять задачу
        log.warning(
            "whisperx не справился (%s: %s) — считаю на faster-whisper, "
            "границы слов будут грубее",
            type(e).__name__, e,
        )
        return _transcribe_faster_whisper(wav, language=language, model_name=model_name)


def _whisperx_impl(wav: Path, *, language: str | None, model_name: str) -> ASRResult:
    import whisperx  # type: ignore[import-not-found]

    device, compute = _device_and_compute()
    _limit_torch_threads()
    model = _whisperx_model(model_name, language)

    audio = whisperx.load_audio(str(wav))
    result = model.transcribe(audio, batch_size=8, language=language or None)
    lang = result.get("language", language or "")

    align_key = ("wx-align", lang, device)
    aligned_model = _MODEL_CACHE.get(align_key)
    if aligned_model is None:
        try:
            aligned_model = whisperx.load_align_model(language_code=lang, device=device)
        except Exception as e:  # noqa: BLE001 — сеть, отсутствие модели, что угодно
            # Выравнивание — улучшение точности, а не условие работы. Ролик
            # важнее лишних 200 мс на границах слов.
            log.warning(
                "модель выравнивания для языка %r недоступна (%s) — "
                "считаю на faster-whisper, границы слов будут грубее",
                lang, e,
            )
            return _transcribe_faster_whisper(wav, language=lang, model_name=model_name)
        _MODEL_CACHE[align_key] = aligned_model
    align_model, metadata = aligned_model

    aligned = whisperx.align(
        result["segments"], align_model, metadata, audio, device, return_char_alignments=False
    )

    raw: list[tuple[str, float, float, float]] = []
    dropped = 0
    unaligned = 0
    for seg in aligned.get("segments", []):
        seg_words = seg.get("words") or []
        usable = [w for w in seg_words if w.get("start") is not None and w.get("end") is not None]
        # Слово без границ выравнивание оставляет, когда в нём нет ни одного
        # символа из словаря wav2vec2 (цифры, латиница в русском тексте): в
        # alignment.py оно так и уходит с start=end=None, а интерполяция чинит
        # только предложения, где уцелело хоть одно слово. Такое слово ПРОПАДАЕТ
        # из субтитров — зритель это видит, поэтому оно должно быть в логе.
        for w in seg_words:
            if w.get("start") is None or w.get("end") is None:
                unaligned += 1
                log.warning("слово без границ после выравнивания, выброшено: %r", w.get("word"))
        if not usable:
            continue
        if is_credits(str(seg.get("text") or "")):
            dropped += 1
            log.info("отброшена выдуманная подпись субтитров: %r", seg.get("text"))
            continue
        probs = [float(w.get("score", 1.0) or 0.0) for w in usable]
        if sum(probs) / len(probs) < settings.whisper_min_confidence:
            dropped += 1
            continue
        for w in usable:
            raw.append((w["word"], w["start"], w["end"], float(w.get("score", 1.0) or 1.0)))

    return ASRResult(
        words=_finalize(raw, duration=len(audio) / ASR_SAMPLE_RATE),
        language=lang,
        backend="whisperx",
        model=model_name,
        duration=len(audio) / ASR_SAMPLE_RATE,
        dropped_segments=dropped,
        raw_text=" ".join(s.get("text", "").strip() for s in aligned.get("segments", [])).strip(),
        meta={"device": device, "compute_type": compute, "unaligned_words": unaligned},
    )


# ------------------------------------------------------------------ Whisper API (OpenAI)
#
# Диалект сверен с документацией OpenAI 02.12.2026 (developers.openai.com,
# справочник audio/transcriptions и руководство speech-to-text):
#
# - `POST {base}/audio/transcriptions`, multipart: `file`, `model`,
#   `response_format=verbose_json`, `timestamp_granularities[]` (word, segment);
#   пословные тайминги умеет ТОЛЬКО `whisper-1`;
# - `language` на входе — ISO-639-1, а в ответе — английское имя («russian»);
# - `words[]` — только `word`/`start`/`end`: ни вероятности, ни пунктуации;
# - `segments[]` — `text` с пунктуацией, `avg_logprob` (ниже −1 — «декодирование
#   не удалось»), `no_speech_prob`, `compression_ratio`;
# - файл до 25 МБ; цена $0.006 за минуту.
#
# ⚠ `whisper-1` объявлен устаревшим, отключение — 26.02.2027. Замены с
# пословными таймингами у OpenAI на 02.12.2026 нет (`gpt-transcribe` их не
# отдаёт). После отключения API начнёт отвечать ошибкой, и ролики молча уедут
# на локальный faster_whisper — работать будет, но медленнее и на памяти сервера.

OPENAI_ASR_PRICE_PER_MIN = 0.006
# Предел API — 25 МБ на файл; запас — на заголовки multipart.
OPENAI_ASR_MAX_BYTES = 24 * 1024 * 1024

# Коды и имена языков Whisper (ответ API называет язык именем, остальной код
# живёт на кодах: модель выравнивания, корректор, подписи).
_WHISPER_LANGUAGES = (
    "en=english,zh=chinese,de=german,es=spanish,ru=russian,ko=korean,fr=french,"
    "ja=japanese,pt=portuguese,tr=turkish,pl=polish,ca=catalan,nl=dutch,ar=arabic,"
    "sv=swedish,it=italian,id=indonesian,hi=hindi,fi=finnish,vi=vietnamese,"
    "he=hebrew,uk=ukrainian,el=greek,ms=malay,cs=czech,ro=romanian,da=danish,"
    "hu=hungarian,ta=tamil,no=norwegian,th=thai,ur=urdu,hr=croatian,bg=bulgarian,"
    "lt=lithuanian,la=latin,mi=maori,ml=malayalam,cy=welsh,sk=slovak,te=telugu,"
    "fa=persian,lv=latvian,bn=bengali,sr=serbian,az=azerbaijani,sl=slovenian,"
    "kn=kannada,et=estonian,mk=macedonian,br=breton,eu=basque,is=icelandic,"
    "hy=armenian,ne=nepali,mn=mongolian,bs=bosnian,kk=kazakh,sq=albanian,"
    "sw=swahili,gl=galician,mr=marathi,pa=punjabi,si=sinhala,km=khmer,sn=shona,"
    "yo=yoruba,so=somali,af=afrikaans,oc=occitan,ka=georgian,be=belarusian,"
    "tg=tajik,sd=sindhi,gu=gujarati,am=amharic,yi=yiddish,lo=lao,uz=uzbek,"
    "fo=faroese,ht=haitian creole,ps=pashto,tk=turkmen,nn=nynorsk,mt=maltese,"
    "sa=sanskrit,lb=luxembourgish,my=myanmar,bo=tibetan,tl=tagalog,mg=malagasy,"
    "as=assamese,tt=tatar,haw=hawaiian,ln=lingala,ha=hausa,ba=bashkir,jw=javanese,"
    "su=sundanese,yue=cantonese"
)
_LANGUAGE_CODES: dict[str, str] = {
    name: code for code, name in (pair.split("=") for pair in _WHISPER_LANGUAGES.split(","))
}
_KNOWN_CODES = frozenset(_LANGUAGE_CODES.values())

# Языки, за которые Whisper принимает короткую реплику на настроенном. Тот же
# случай, что `choose_language` решает по вероятностям, — но API вероятностей
# языка не отдаёт. Поэтому сосед настроенного языка распознаётся заново на
# настроенном (второй платный проход, только на таких роликах), а язык другого
# письма или семьи — как услышан: это и есть авария с китайским роликом.
_CONFUSABLE: dict[str, frozenset[str]] = {
    "ru": frozenset({"uk", "be", "bg", "mk", "sr"}),
    "uk": frozenset({"ru", "be"}),
    "be": frozenset({"ru", "uk"}),
}

# Пороги самого Whisper: ниже −1 средний логарифм вероятности токенов значит
# «декодирование не удалось», сжатие выше 2.4 — зацикленный повтор.
_API_LOGPROB_FAIL = -1.0
_API_NO_SPEECH = 0.6
_API_COMPRESSION_MAX = 2.4
# ⚠ `compression_ratio` — число не сегмента, а всего 30-секундного окна, в
# котором он распознан: у всех сегментов окна оно одно. Живая болтовня («да,
# да», «без ягеров, без сорока градусов») сжимается не хуже зацикленной фразы,
# и порог по одному этому числу выбрасывал окно ЦЕЛИКОМ: 03.12.2026 у ролика
# 19 с пропали первые восемь фраз, и режиссёр вырезал половину ролика как
# тишину. Поэтому число окна — только повод присмотреться, а повтор должен
# быть виден в самом сегменте: одно и то же в нём крутится по кругу
# (`_LOOP_UNIQUE`) или он слово в слово повторяет соседей (`_LOOP_RUN`).
_LOOP_MIN_TOKENS = 4
_LOOP_UNIQUE = 0.34
_LOOP_RUN = 3


def _language_code(name: str | None) -> str:
    v = (name or "").strip().lower()
    if not v or v in _KNOWN_CODES:
        return v
    return _LANGUAGE_CODES.get(v, v)


def _api_retry_language(configured: str | None, heard: str) -> str | None:
    """Язык, на котором надо переспросить API, или None — ответ годится как есть."""
    if heard in CYRILLIC_TWIN:
        # Услышан персидский: вязь субтитры не нарисуют — переспрашиваем
        # кириллицей (второй платный проход, только на таких роликах).
        return CYRILLIC_TWIN[heard]
    if not configured or not heard or heard == configured:
        return None
    return configured if heard in _CONFUSABLE.get(configured, ()) else None


def _norm_token(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalnum())


def _loops_inside(text: str) -> bool:
    """В сегменте крутится одно и то же: «ля ля ля ля», фраза три раза подряд."""
    tokens = [t for t in (_norm_token(w) for w in text.split()) if t]
    return len(tokens) >= _LOOP_MIN_TOKENS and len(set(tokens)) / len(tokens) <= _LOOP_UNIQUE


def _repeat_runs(texts: list[str]) -> list[int]:
    """Для каждого сегмента — сколько подряд идущих сегментов с тем же текстом."""
    keys = [" ".join(t for t in (_norm_token(w) for w in text.split()) if t) for text in texts]
    runs = [1] * len(keys)
    start = 0
    for i in range(1, len(keys) + 1):
        if i == len(keys) or keys[i] != keys[start] or not keys[start]:
            for j in range(start, i):
                runs[j] = i - start
            start = i
    return runs


def _punctuate(words: list[str], text: str) -> list[str]:
    """Вернуть словам API пунктуацию из текста сегмента.

    `words[]` приходят голыми («Привет», а не «Привет,»), а режиссёр режет по
    концам предложений (`director.SENTENCE_END`) и без точек нарезал бы ролик
    на куски без начала и конца. Текст сегмента — тот же самый транскрипт с
    пунктуацией, поэтому слова сопоставляются с его токенами по порядку. Не
    нашлось пары (число «100%» против слова «100», дефисы) — слово остаётся как
    пришло: потерянная запятая лучше съехавшего слова.
    """
    tokens = [t for t in text.split() if _norm_token(t)]
    out: list[str] = []
    cursor = 0
    for w in words:
        key = _norm_token(w)
        found = None
        for j in range(cursor, min(cursor + 3, len(tokens))):
            if _norm_token(tokens[j]) == key:
                found = j
                break
        if found is None or not key:
            out.append(w)
            continue
        out.append(tokens[found])
        cursor = found + 1
    return out


def _openai_client() -> Any:
    import httpx

    # Ответ приходит целиком после распознавания: на трёхминутном ролике это
    # десятки секунд. Соединение — отдельно и коротко: недоступный API должен
    # быстро отдать ролик локальному бэкенду, а не держать задачу.
    return httpx.Client(timeout=httpx.Timeout(180.0, connect=15.0))


def _api_audio(wav: Path) -> tuple[Path, str, Path | None]:
    """Файл для загрузки: wav как есть или mp3, если wav не влезает в предел API."""
    if wav.stat().st_size <= OPENAI_ASR_MAX_BYTES:
        return wav, "audio/wav", None
    from src.core.proc import ffmpeg

    tmp = Path(tempfile.mkdtemp(prefix="reelbot-asr-api-")) / "audio.mp3"
    # 64 кбит/с моно — 25 МБ хватает на 50 минут; речь на таком битрейте
    # распознаётся без потерь.
    ffmpeg(["-i", str(wav), "-vn", "-ac", "1", "-c:a", "libmp3lame", "-b:a", "64k", str(tmp)],
           timeout=600)
    return tmp, "audio/mpeg", tmp


# Паузы перед повторами запроса к API. Откат на локальную модель стоит минут
# (517 с на минутном ролике, 02.12.2026 — из-за одного «Connection reset by
# peer»), а сетевой сбой обычно проходит за секунды. Повторяются только
# сбои сети и ответы 429/5xx; ключ, деньги и неверный запрос (4xx) не лечатся
# повтором, а таймаут чтения (180 с) повтором только удвоился бы.
API_RETRY_DELAYS = (2.0, 5.0)
_API_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


def _post_audio(
    client: Any, url: str, *, headers: dict, data: dict, audio: Path, mime: str, what: str
) -> dict:
    """POST файла с повторами на сетевых сбоях и 429/5xx (`API_RETRY_DELAYS`)."""
    import httpx

    transient = (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError,
                 httpx.ReadError, httpx.WriteError)
    for delay in (*API_RETRY_DELAYS, None):
        try:
            with audio.open("rb") as f:
                r = client.post(url, headers=headers, data=data,
                                files={"file": (audio.name, f, mime)})
        except transient as e:
            if delay is None:
                raise
            why = f"{type(e).__name__}: {e}"
        else:
            if r.status_code == 200:
                return r.json()
            error = RuntimeError(f"{what} {r.status_code}: {r.text[:300]}")
            if delay is None or r.status_code not in _API_RETRY_STATUS:
                raise error
            why = str(error)
        log.warning("%s: %s — повтор через %.0f с", what, why, delay)
        time.sleep(delay)
    raise AssertionError("недостижимо: последняя попытка либо вернула ответ, либо бросила")


def _openai_request(audio: Path, mime: str, *, language: str | None, client: Any) -> dict:
    key = settings.openai_asr_api_key or settings.openai_api_key
    data: dict[str, Any] = {
        "model": settings.openai_asr_model,
        "response_format": "verbose_json",
        "timestamp_granularities[]": ["word", "segment"],
        "temperature": "0",
    }
    if language:
        data["language"] = language
    return _post_audio(
        client, f"{settings.openai_base_url.rstrip('/')}/audio/transcriptions",
        headers={"Authorization": f"Bearer {key}"}, data=data, audio=audio, mime=mime,
        what="Whisper API",
    )


def _parse_openai(payload: dict, *, model_name: str) -> ASRResult:
    """Ответ verbose_json → ASRResult: фильтр сегментов, пунктуация, уверенность."""
    segments = sorted(payload.get("segments") or [], key=lambda s: float(s.get("start", 0.0)))
    api_words = [w for w in payload.get("words") or [] if str(w.get("word") or "").strip()]
    duration = float(payload.get("duration") or 0.0)

    keep: list[bool] = []
    dropped = 0
    runs = _repeat_runs([str(seg.get("text") or "") for seg in segments])
    for seg, run in zip(segments, runs):
        text = str(seg.get("text") or "")
        logprob = float(seg.get("avg_logprob", 0.0) or 0.0)
        reason = None
        if is_credits(text):
            reason = "выдуманная подпись субтитров"
        elif logprob < _API_LOGPROB_FAIL and float(seg.get("no_speech_prob", 0.0) or 0.0) > _API_NO_SPEECH:
            reason = "тишина"
        elif logprob < _API_LOGPROB_FAIL:
            reason = f"неуверенное распознавание ({logprob:.2f})"
        elif float(seg.get("compression_ratio", 0.0) or 0.0) > _API_COMPRESSION_MAX and (
            _loops_inside(text) or run >= _LOOP_RUN
        ):
            reason = "зацикленный повтор"
        keep.append(reason is None)
        if reason is not None:
            dropped += 1
            log.info("отброшен сегмент API (%s): %r", reason, text)

    # Слова к сегментам — по середине слова: оба списка идут по времени, поэтому
    # хватает одного указателя. Слово относится к первому сегменту, который
    # кончается не раньше его середины (или к последнему).
    groups: list[list[dict]] = [[] for _ in segments]
    orphans: list[dict] = []
    i = 0
    for w in api_words:
        if not segments:
            orphans.append(w)
            continue
        mid = (float(w["start"]) + float(w["end"])) / 2
        while i < len(segments) - 1 and mid > float(segments[i].get("end", 0.0)):
            i += 1
        groups[i].append(w)

    raw: list[tuple[str, float, float, float]] = []
    texts: list[str] = []
    for seg, ok, group in zip(segments, keep, groups):
        if not ok or not group:
            continue
        prob = min(1.0, math.exp(float(seg.get("avg_logprob", 0.0) or 0.0)))
        texts.append(str(seg.get("text") or "").strip())
        punct = _punctuate([str(w["word"]).strip() for w in group], str(seg.get("text") or ""))
        raw.extend((t, float(w["start"]), float(w["end"]), prob) for t, w in zip(punct, group))
    if orphans:
        # Сегментов нет (ответ без них) — фильтровать нечем, кроме подписи.
        if not is_credits(str(payload.get("text") or "")):
            raw.extend((str(w["word"]), float(w["start"]), float(w["end"]), 1.0) for w in orphans)
            texts.append(str(payload.get("text") or "").strip())
        else:
            dropped += 1

    return ASRResult(
        words=_finalize(raw, duration=duration),
        language=_language_code(payload.get("language")),
        backend="openai",
        model=model_name,
        duration=duration,
        dropped_segments=dropped,
        raw_text=" ".join(t for t in texts if t).strip(),
        meta={"cost_usd": round(duration / 60.0 * OPENAI_ASR_PRICE_PER_MIN, 5)},
    )


# Языки, которые API не принимает параметром `language`: прод 06.12.2026 —
# «Language 'tg' is not supported» (400) на переспросе таджикским. Такой ролик
# сразу уходит локальной модели, она таджикский знает: без заведомо
# проваленного запроса и без проходов модели текста, которая без подсказки
# языка написала бы ту же вязь.
_API_UNSUPPORTED_LANGUAGES = frozenset({"tg"})

# Языки, которые у наших авторов звучат вперемешку с русским (владелец
# 09.12.2026: «когда говорят на одном языке и на русском, то русский не
# показывает субтитры»). Услышав такой язык в записи, где ждали русский,
# whisper-1 пишет всю запись на нём: русские реплики выходят переводом,
# транслитом или пропадают. Такая запись читается моделью текста по кускам —
# каждый кусок на своём языке, как уже было с таджикским. Ничего не дала —
# остаётся ответ whisper-1.
_MIXED_WITH_RU = frozenset({"uz", "tg", "fa", "ky", "kk", "tk", "az"})


def _mixed_with_configured(configured: str | None, heard: str) -> bool:
    return configured == "ru" and heard in _MIXED_WITH_RU


def _transcribe_openai_impl(
    wav: Path, *, language: str | None, local_model: str = ""
) -> ASRResult:
    model_name = settings.openai_asr_model
    audio, mime, tmp = _api_audio(wav)
    try:
        with _openai_client() as client:
            # Язык не навязывается: настроенный язык поверх чужой речи даёт не
            # плохой транскрипт, а выдуманный (`_CREDITS`). API слушает сам, а
            # переспрашивается только сосед настроенного языка.
            result = _parse_openai(
                _openai_request(audio, mime, language=None, client=client), model_name=model_name
            )
            retry = _api_retry_language(language, result.language)
            if retry not in _API_UNSUPPORTED_LANGUAGES and _mixed_with_configured(
                language, result.language
            ):
                heard = result.language
                by_text = ASRResult(
                    words=[], language=heard, backend="openai",
                    model=settings.openai_asr_text_model, duration=result.duration,
                    meta={"cost_usd": result.meta["cost_usd"], "heard_language": heard},
                )
                if fill_unheard(by_text, wav):
                    log.info("API услышал %s, а ждали %s — запись распознана моделью текста "
                             "по кускам (речь смешанная)", heard, language)
                    return by_text
                result.meta["cost_usd"] = by_text.meta["cost_usd"]
                result.meta["fill_tried"] = bool(by_text.meta.get("fill_tried"))
            if retry in _API_UNSUPPORTED_LANGUAGES:
                cost = result.meta["cost_usd"]
                # Сначала — модель текста по кускам: она слышит язык каждого
                # куска, а такие записи обычно смешанные (таджикский с русским).
                # Локальная модель на ролике владельца 07.12.2026 дала бессмыслицу.
                heard = result.language
                by_text = ASRResult(
                    words=[], language=retry, backend="openai",
                    model=settings.openai_asr_text_model, duration=result.duration,
                    meta={"cost_usd": cost, "heard_language": heard},
                )
                if fill_unheard(by_text, wav):
                    log.info("API услышал %s — запись распознана моделью текста по кускам", heard)
                    return by_text
                cost = by_text.meta["cost_usd"]
                log.info("API услышал %s, а %s он не распознаёт — распознаю локально",
                         result.language, retry)
                result = _transcribe_faster_whisper(
                    wav, language=retry, model_name=local_model or settings.whisper_model
                )
                result.language = retry
                result.meta["cost_usd"] = cost
                result.meta["fill_tried"] = True  # модель текста эту запись уже слушала
                return result
            if retry:
                log.info("API услышал %s вместо %s — распознаю на %s", result.language, retry, retry)
                cost = result.meta["cost_usd"]
                result = _parse_openai(
                    _openai_request(audio, mime, language=retry, client=client),
                    model_name=model_name,
                )
                result.language = result.language or retry
                result.meta["cost_usd"] = round(result.meta["cost_usd"] + cost, 5)
            elif language and result.language != language:
                log.info("язык записи — %s, а не настроенный %s: распознаю на нём",
                         result.language, language)
            if retry:
                # API мог назвать язык по-своему и на втором проходе — дальше
                # (корректор, режиссёр) идёт тот, на котором спросили.
                result.language = retry
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
            tmp.parent.rmdir()
    return result


def _transcribe_openai(wav: Path, *, language: str | None, model_name: str) -> ASRResult:
    """Whisper API с откатом на локальный faster_whisper на ЛЮБОМ отказе.

    Сеть, ключ, лимиты, деньги на счёте, отключение модели — ролик важнее, и
    локальный бэкенд лежит рядом. Откат на faster_whisper, а не на whisperx:
    он втрое легче по памяти, а сервер рассчитан на то, что модели в памяти нет.
    `model_name` — модель для отката (`WHISPER_MODEL`); модель API — своя.
    """
    if not (settings.openai_asr_api_key or settings.openai_api_key):
        log.warning("ASR_BACKEND=openai, но ключа OpenAI нет — распознаю локально")
        return _transcribe_faster_whisper(wav, language=language, model_name=model_name)
    try:
        result = _transcribe_openai_impl(wav, language=language, local_model=model_name)
    except Exception as e:  # noqa: BLE001 — отказ API не должен ронять задачу
        log.warning(
            "Whisper API не справился (%s: %s) — распознаю локально на faster-whisper",
            type(e).__name__, e,
        )
        result = _transcribe_faster_whisper(wav, language=language, model_name=model_name)
    # Текст — от модели текста, и поверх ЛЮБЫХ таймингов: после отключения
    # whisper-1 (26.02.2027) границы слов даёт локальная модель, а текст
    # по-прежнему расслышивает gpt-transcribe.
    return _refine_text(result, wav)


# ------------------------------------------------------------------ текст поверх таймингов
#
# Сверено с документацией OpenAI 07.12.2026: пословные тайминги отдаёт только
# whisper-1, а текст лучше у gpt-transcribe — он рекомендован для файлов,
# принимает `keywords[]` (названия, имена, латиница) и `languages[]`, отвечает
# `{"text": ...}` без таймингов. gpt-4o-(mini-)transcribe — то же без
# `keywords`/`languages`: язык там — `language`, термины — в `prompt`.
#
# Поэтому распознавание в два прохода: whisper-1 даёт слова с границами, модель
# текста — сам текст, и её слова раскладываются по границам первого прохода
# выравниванием двух списков (difflib). Совпавшее слово берёт границы своей
# пары, заменённые — делят время заменённого куска пропорционально длине.
#
# Две асимметрии намеренные:
# - слов таймингов без пары в тексте подряд `_SKIP_KEEP` и больше — модель
#   текста пропустила кусок речи (за gpt-4o-transcribe такое водится), и он
#   остаётся словами whisper: пропавшая фраза хуже неточной. Короче — это
#   оговорка или выдумка whisper, и верим тексту;
# - слова текста без пары ложатся в паузу между соседями, если она есть:
#   whisper-1 там ничего не услышал или выбросил сегмент фильтром, а речь была.
#   Нет паузы — делят время с предыдущим словом.

OPENAI_TEXT_PRICE_PER_MIN = {
    "gpt-transcribe": 0.0045,
    "gpt-4o-transcribe": 0.006,
    "gpt-4o-mini-transcribe": 0.003,
}
_SKIP_KEEP = 4
# Меньше места на слово в паузе — это не пауза, а стык между словами: самое
# короткое слово («в», «и») звучит около 0.15 с.
_GAP_PER_WORD = 0.15
# Меньшая доля совпавших слов — тексты о разном: модель текста ослышалась
# целиком или услышала не ту дорожку. Тогда остаётся текст whisper.
_TEXT_MIN_MATCH = 0.5
_KEYWORD_LEN = 50
_KEYWORDS_MAX = 100


def _keywords() -> list[str]:
    """`ASR_KEYTERMS` → список: без запрещённых знаков, без повторов."""
    out: list[str] = []
    for raw in (settings.asr_keyterms or "").split(","):
        term = re.sub(r"[<>\r\n]", "", raw).strip()[:_KEYWORD_LEN].strip()
        if term and term not in out:
            out.append(term)
    return out[:_KEYWORDS_MAX]


def _text_request(
    audio: Path, mime: str, *, language: str | None, client: Any, prompt: str | None = None
) -> dict:
    """`prompt` — контекст записи на её языке; им же выбирается письмо языка."""
    model = settings.openai_asr_text_model
    key = settings.openai_asr_api_key or settings.openai_api_key
    data: dict[str, Any] = {"model": model, "temperature": "0"}
    terms = _keywords()
    if model.startswith("gpt-transcribe"):
        if language:
            data["languages[]"] = [language]
        if terms:
            data["keywords[]"] = terms
    else:
        if language:
            data["language"] = language
        if terms:
            prompt = " ".join(filter(None, [prompt, "Термины: " + ", ".join(terms)]))
    if prompt:
        data["prompt"] = prompt
    return _post_audio(
        client, f"{settings.openai_base_url.rstrip('/')}/audio/transcriptions",
        headers={"Authorization": f"Bearer {key}"}, data=data, audio=audio, mime=mime,
        what=f"OpenAI {model}",
    )


def _key(token: str) -> str:
    return _norm_token(token).replace("ё", "е")


def _text_tokens(text: str) -> list[str]:
    """Текст модели → слова с пунктуацией; подпись субтитров выброшена.

    Отдельный знак липнет к предыдущему слову, тире пропадает: слово субтитра
    не должно содержать пробела, а «Привет —» ничего не добавляет.
    """
    out: list[str] = []
    for sentence in re.split(r"(?<=[.!?…])\s+", text.strip()):
        if is_credits(sentence):
            log.info("отброшена выдуманная подпись субтитров: %r", sentence)
            continue
        for t in sentence.split():
            if _key(t):
                out.append(t)
            elif out and t not in ("-", "–", "—"):
                out[-1] += t
    return out


def _spread(tokens: list[str], start: float, end: float, prob: float) -> list[list]:
    """Слова поровну по буквам на отрезок [start, end]."""
    weights = [max(1, len(_key(t))) for t in tokens]
    total = float(sum(weights))
    out, at, acc = [], start, 0
    for t, w in zip(tokens, weights):
        acc += w
        # Конец — от начала отрезка, а не суммой шагов: иначе последнее слово
        # вылезает за `end` на ошибку округления.
        stop = end if acc == total else start + (end - start) * acc / total
        out.append([t, at, stop, prob])
        at = stop
    return out


def lay_text(
    words: list[Word], text: str, *, duration: float = 0.0,
    skip: Sequence[tuple[float, float]] = (),
) -> tuple[list, dict] | None:
    """Разложить слова `text` по границам `words`. None — тексты о разном.

    Возвращает сырые (text, start, end, prob) для `_finalize` и счётчики.
    `skip` — отрезки речи без слов, которые распознаются отдельно: слова текста,
    пришедшиеся на такой отрезок, сюда не кладутся.
    """
    tokens = _text_tokens(text)
    if not tokens or not words:
        return None
    from difflib import SequenceMatcher

    a, b = [_key(w.text) for w in words], [_key(t) for t in tokens]
    sm = SequenceMatcher(None, a, b, autojunk=False)
    matched = sum(block.size for block in sm.get_matching_blocks())
    if matched < _TEXT_MIN_MATCH * min(len(a), len(b)):
        return None

    stats = {"matched": matched, "replaced": 0, "inserted": 0, "dropped": 0, "kept": 0}
    out: list[list] = []
    carry: list[str] = []

    def held(a: float, b: float) -> list[tuple[float, float]]:
        """Части промежутка, занятые речью без слов (`skip`)."""
        return [(max(x, a), min(y, b)) for x, y in skip if min(y, b) - max(x, a) >= 1.0]

    def spread_with_room(gs: list[str], start: float, end: float, prob: float) -> None:
        """Слова `gs` на [start, end]; тесно — к ним отходят предыдущие слова.

        Предыдущих берётся столько, чтобы на слово пришлось не меньше
        `_GAP_PER_WORD`: песня 15.12.2026 — 14 слов вставки делили 0.06 с
        одного соседа и мелькали одним кадром. Свои границы отошедшие слова
        теряют, но неточное слово лучше невидимой строки.
        """
        taken: list[str] = []
        while out and end - start < _GAP_PER_WORD * (len(taken) + len(gs)):
            prev = out.pop()
            taken.insert(0, prev[0])
            start = prev[1]
        out.extend(_spread(taken + gs, start, end, prob))

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        ws, gs = words[i1:i2], carry + tokens[j1:j2]
        carry = []
        if ws and len(ws) == len(gs):
            # Совпало или заменено слово в слово: границы — пары.
            out.extend([g, w.start, w.end, w.prob] for g, w in zip(gs, ws))
            if tag != "equal":
                stats["replaced"] += len(gs)
        elif ws and gs:
            before = held(out[-1][2] if out else 0.0, ws[0].start)
            after = held(ws[-1].end, words[i2].start if i2 < len(words) else max(duration, ws[-1].end))
            if len(gs) > len(ws) and (before or after):
                # Лишние слова текста — речь без слов по соседству. Втиснутые в
                # слово таймингов, они встали бы вспышкой, а куски поставят
                # их ещё раз: слова таймингов остаются как расслышаны.
                out.extend([w.text, w.start, w.end, w.prob] for w in ws)
                stats["kept"] += len(ws)
                stats["left"] = stats.get("left", 0) + len(gs)
                continue
            prob = sum(w.prob for w in ws) / len(ws)
            spread_with_room(gs, ws[0].start, ws[-1].end, prob)
            stats["replaced"] += len(gs)
        elif ws:
            if len(ws) >= _SKIP_KEEP:
                out.extend([w.text, w.start, w.end, w.prob] for w in ws)
                stats["kept"] += len(ws)
            else:
                stats["dropped"] += len(ws)
        else:
            gap_start = out[-1][2] if out else 0.0
            gap_end = words[i1].start if i1 < len(words) else max(duration, words[-1].end)
            if held(gap_start, gap_end):
                # Вся вставка остаётся кускам. Отсюда не видно, какие из этих
                # слов — сама речь без слов, а какие — короткая реплика рядом с
                # ней; гадание ставило чужие слова в тишину и дублировало крайние.
                # Цена: реплика короче `UNHEARD_MIN`, которую первый проход
                # пропустил в ТОЙ ЖЕ паузе, останется без субтитра.
                stats["left"] = stats.get("left", 0) + len(gs)
                continue
            stats["inserted"] += len(gs)
            if gap_end - gap_start >= _GAP_PER_WORD * len(gs):
                out.extend(_spread(gs, gap_start, gap_end, 0.5))
            elif out:
                last = out.pop()
                spread_with_room([last[0], *gs], last[1], max(last[2], gap_end), last[3])
            else:
                carry = gs  # пауза в начале мала — слова уйдут к следующему куску
    if carry:
        out.extend(_spread(carry, 0.0, max(duration, words[-1].end), 0.5))
    return [tuple(x) for x in out], stats


def _refine_text(result: ASRResult, wav: Path) -> ASRResult:
    """Текст модели текста поверх слов `result`. Любой сбой — `result` как есть."""
    model = settings.openai_asr_text_model
    if not model or not result.words or result.language in _API_UNSUPPORTED_LANGUAGES:
        return result
    if result.meta.get("filled_words"):
        return result  # текст уже от модели текста, кусками (`fill_unheard`)
    # Речь без слов распознаётся отдельно и кусками: там слова встают у своего
    # звука, а не размазываются по всей паузе между словами первого прохода.
    later = find_unheard_speech(result.words, wav, FILL_MIN) if fill_mode() != "off" else []
    try:
        audio, mime, tmp = _api_audio(wav)
        try:
            with _openai_client() as client:
                payload = _text_request(audio, mime, language=result.language or None,
                                        client=client)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
                tmp.parent.rmdir()
        text = str(payload.get("text") or "")
        # Текст целиком — для запасного пути, если слова со звуком не сойдутся
        # (`align_text_first`).
        result.meta["text_model_text"] = text
        # Что слышал сам распознаватель: с этим запасной путь сверяет фразы текста.
        result.meta["heard_words"] = [(w.text, w.start, w.end) for w in result.words]
        laid = lay_text(result.words, text, duration=result.duration, skip=later)
    except Exception as e:  # noqa: BLE001 — без модели текста ролик всё равно соберётся
        log.warning("модель текста %s не справилась (%s: %s) — текст остаётся от %s",
                    model, type(e).__name__, e, result.backend)
        return result
    cost = result.duration / 60.0 * OPENAI_TEXT_PRICE_PER_MIN.get(model, 0.006)
    result.meta["cost_usd"] = round(float(result.meta.get("cost_usd", 0.0)) + cost, 5)
    if laid is None:
        log.warning("текст %s не совпал со словами %s — оставляю текст %s: %r",
                    model, result.backend, result.backend, text[:200])
        return result
    raw, stats = laid
    result.words = _finalize(raw, duration=result.duration)
    result.raw_text = text.strip()
    result.meta["text_model"] = model
    result.meta["text_merge"] = stats
    log.info("текст от %s поверх таймингов %s: %s", model, result.backend, stats)
    return result


# ------------------------------------------------------------------ текст прямо по звуку
#
# Запасной путь, когда слова распознавания со звуком не сошлись (выравнивание
# отклонено). Песня 15.12.2026 (84 с, голос и гитара): whisper-1 пропустил
# первый куплет, лишний раз повторил строки припева и растянул «подари» на
# 7 с проигрыша. Текст gpt-transcribe, разложенный по этим таймингам, дал
# строку, которой в песне нет, и ком из 14 слов в 0.06 с, а выравнивание
# отклонило всю смесь. Сам же текст gpt-transcribe был верен, и его
# выравнивание прямо по звуку — точным (замер — у `align.ALIGN_TEXT_MIN_SURE`).
# Поэтому текст модели текста выравнивается по звуку сам, без таймингов
# whisper, и берётся, если сошёлся со звуком не хуже слов распознавания.
#
# Фраза, под которой голоса почти нет, выбрасывается: на проигрыше той же
# песни модель текста дописала «Йо-е-е, сауди, сауди, сауди» (тот же кусок
# отдельно она слышала как «zombie, zombie, zombie», а whisper-1 — как
# «Субтитры добавил…»), и детектор голоса нашёл под этими словами 0.8 с звука
# на 6 с.
TEXT_FIRST_MIN_VOICED = 0.3

# Фраза, в которой нет ни одного слова из того, что whisper-1 слышал на её
# месте, подменена. Та же песня в другой раз: gpt-transcribe схлопнул второй
# проход припева и написал там «Йо-е-е, сауди, сауди, сауди» — по пению, голос
# под фразой есть, и выравнивание нашло буквы уверенно (0.75). whisper-1 на том
# же месте слышал припев, 18 слов; у остальных фраз совпадение с ним 0.6–1.0.
# Такая же фраза в тексте есть — подменённая заменяется ею, нет — выбрасывается.
TEXT_FIRST_HEARD_MIN = 4  # меньше слов whisper-1 на месте фразы — сравнивать не с чем
TEXT_FIRST_DISAGREE = 0.2
TEXT_FIRST_REPEAT = 0.6
# Замена выравнивается по куску подменённой фразы. Уверенность выравнивания
# на пении в коротком куске скачет (0.33–0.53 на том же припеве при сдвиге
# краёв на полсекунды), а слова встают на те же места, что у whisper-1:
# медиана расхождения начал — 0.1–0.3 с. Поэтому замена берётся, когда её
# слова согласны по времени со словами whisper-1 на том же месте.
TEXT_FIRST_SWAP_DRIFT = 1.0


def _sentence_runs(tokens: Sequence[str]) -> list[range]:
    """Номера слов по фразам: фраза кончается словом со знаком конца предложения."""
    runs, start = [], 0
    for i, t in enumerate(tokens):
        if re.search(r"[.!?…]$", t) or i == len(tokens) - 1:
            runs.append(range(start, i + 1))
            start = i + 1
    return runs


def _voiced(start: float, end: float, spans: Sequence[tuple[float, float]]) -> float:
    return sum(max(0.0, min(end, b) - max(start, a)) for a, b in spans)


def _unvoiced(part: Sequence[Word], spans: Sequence[tuple[float, float]] | None) -> bool:
    """Под словами фразы голоса почти нет (`TEXT_FIRST_MIN_VOICED`)."""
    length = sum(w.end - w.start for w in part)
    heard = sum(_voiced(w.start, w.end, spans) for w in part) if spans is not None else length
    return length > 0 and heard < TEXT_FIRST_MIN_VOICED * length


def _similar(a: Sequence[str], b: Sequence[str]) -> float:
    from difflib import SequenceMatcher

    return SequenceMatcher(a=[_key(t) for t in a], b=[_key(t) for t in b], autojunk=False).ratio()


def _swapped_sentences(
    words: Sequence[Word],
    heard: Sequence[Sequence[Any]],
    spans: Sequence[tuple[float, float]] | None,
) -> dict[int, tuple[list[str] | None, list[tuple[str, float, float]]]]:
    """Подменённые фразы: номер фразы → (такая же фраза текста, совпавшая с тем,
    что слышал whisper-1, или None — выбросить; слова whisper-1 на её месте)."""
    texts = [w.text for w in words]
    runs = _sentence_runs(texts)
    out: dict[int, tuple[list[str] | None, list[tuple[str, float, float]]]] = {}
    for n, run in enumerate(runs):
        part = [words[i] for i in run]
        if _unvoiced(part, spans):
            continue  # без голоса — фразу выбросит проверка голоса
        start, end = part[0].start, part[-1].end
        there = [(str(t), float(a), float(b)) for t, a, b in heard if start <= (a + b) / 2 <= end]
        said = [t for t, _, _ in there]
        if len(there) < TEXT_FIRST_HEARD_MIN or _similar(texts[run.start:run.stop], said) >= TEXT_FIRST_DISAGREE:
            continue
        score, best = max(((_similar(texts[r.start:r.stop], said), m)
                           for m, r in enumerate(runs) if m != n), default=(0.0, -1))
        out[n] = (texts[runs[best].start:runs[best].stop] if score >= TEXT_FIRST_REPEAT else None, there)
    return out


def _agrees_in_time(words: Sequence[Word], heard: Sequence[tuple[str, float, float]]) -> bool:
    """Слова стоят там же, где их слышал whisper-1: совпала хотя бы половина,
    и медиана расхождения начал — не больше `TEXT_FIRST_SWAP_DRIFT`."""
    from difflib import SequenceMatcher

    sm = SequenceMatcher(a=[_key(w.text) for w in words], b=[_key(t) for t, _, _ in heard], autojunk=False)
    drift = sorted(abs(words[m.a + k].start - heard[m.b + k][1])
                   for m in sm.get_matching_blocks() for k in range(m.size))
    if len(drift) < max(TEXT_FIRST_HEARD_MIN, len(words) / 2):
        return False
    return drift[len(drift) // 2] <= TEXT_FIRST_SWAP_DRIFT


def align_text_first(result: ASRResult, wav: Path, *, beat: float | None = None) -> bool:
    """Слова — текст модели текста, выровненный по звуку напрямую. False — не вышло.

    `beat` — доля уверенных слов у выравнивания слов распознавания: текст
    модели текста берётся, только если сошёлся со звуком не хуже.
    """
    from src.pipeline import align

    text = str(result.meta.get("text_model_text") or "")
    tokens = _text_tokens(text)
    if len(tokens) < align.ALIGN_MIN_WORDS:
        return False
    aligned = align.run_alignment(tokens, wav, result.language, duration=result.duration)
    if aligned is None:
        return False
    share = align.sure_share(aligned)
    if not align.accepted(aligned, align.ALIGN_TEXT_MIN_SURE) or (beat is not None and share < beat):
        log.info("текст %s прямо по звуку тоже не сошёлся (уверенных %.2f, у распознавания %s)",
                 result.meta.get("text_model") or settings.openai_asr_text_model, share,
                 "—" if beat is None else f"{beat:.2f}")
        return False
    # Уверенности у модели текста нет; режиссёру («невнятно») — средняя по записи.
    prob = sum(w.prob for w in result.words) / len(result.words) if result.words else 0.8

    def laid(texts: list[str], found: list, duration: float,
             min_sure: float = align.ALIGN_TEXT_MIN_SURE) -> list[Word] | None:
        out = [Word(idx=i, text=t, start=0.0, end=0.0, prob=round(prob, 3)) for i, t in enumerate(texts)]
        return out if align.apply_alignment(out, found, duration=duration, min_sure=min_sure) else None

    def laid_in(texts: list[str], start: float, end: float) -> list[Word] | None:
        """Слова, выровненные только по куску звука [start, end]; уверенность
        не проверяется — замену проверяет согласие со словами whisper-1."""
        with tempfile.TemporaryDirectory(prefix="reelbot-swap-") as tmp:
            clip = _slice_wav(wav, start, end, Path(tmp) / "clip.wav")
            found = align.run_alignment(texts, clip, result.language, duration=end - start)
        out = laid(texts, found, end - start, min_sure=0.0) if found is not None else None
        for w in out or ():
            w.start, w.end = round(w.start + start, 3), round(w.end + start, 3)
        return out

    words = laid(tokens, aligned, result.duration)
    if words is None:
        return False
    try:
        spans = _speech_spans(wav)
    except Exception as e:  # noqa: BLE001 — без детектора фразы остаются все
        log.warning("детектор голоса не справился (%s: %s) — фразы не проверяются", type(e).__name__, e)
        spans = None
    dropped: list[str] = []
    replaced: list[str] = []
    swaps = _swapped_sentences(words, result.meta.get("heard_words") or (), spans)
    if swaps:
        runs = _sentence_runs(tokens)
        fixed: list[Word] = []
        for n, run in enumerate(runs):
            part = words[run.start:run.stop]
            if n not in swaps:
                fixed.extend(part)
                continue
            # Замена выравнивается по куску самой подменённой фразы: его края
            # выравнивание ставит верно, соседи остаются на месте. По всей
            # записи копия цеплялась за слово, которое модель текста пропустила
            # перед ней, а до следующей фразы — уезжала в проигрыш за ней.
            # Заменить нечем или замена разошлась с whisper-1 — фраза выбрасывается.
            repeat, there = swaps[n]
            copy = laid_in(repeat, part[0].start, part[-1].end) if repeat else None
            if copy and not _agrees_in_time(copy, there):
                copy = None
            (replaced if copy else dropped).append(" ".join(w.text for w in part))
            fixed.extend(copy or ())
        words = fixed
    keep: list[Word] = []
    for run in _sentence_runs([w.text for w in words]):
        part = [words[i] for i in run]
        if _unvoiced(part, spans):
            dropped.append(" ".join(w.text for w in part))
            continue
        keep.extend(part)
    if not keep:
        return False
    result.words = _finalize([(w.text, w.start, w.end, w.prob) for w in keep], duration=result.duration)
    result.raw_text = text.strip()
    result.meta["text_first"] = {"sure": round(share, 3), "dropped": dropped, "replaced": replaced}
    log.info("слова — текст %s прямо по звуку: %d слов, уверенных %.2f (у распознавания %s)%s%s",
             result.meta.get("text_model") or settings.openai_asr_text_model, len(result.words), share,
             "—" if beat is None else f"{beat:.2f}",
             f"; заменено повтором: {replaced}" if replaced else "",
             f"; выброшено: {dropped}" if dropped else "")
    return True


# ------------------------------------------------------------------ публичный вход


def transcribe(
    src: str | Path,
    *,
    language: str | None = None,
    model: str | None = None,
    backend: str | None = None,
) -> ASRResult:
    """Видео или wav → пословный транскрипт.

    Не-wav вход сначала прогоняется через ffmpeg (моно 16 кГц).
    """
    src = Path(src)
    if not src.exists():
        raise FileNotFoundError(src)

    lang = settings.whisper_language if language is None else language
    model_name = model or settings.whisper_model
    chosen = pick_backend(backend or settings.asr_backend)

    tmp: Path | None = None
    wav = src
    if src.suffix.lower() != ".wav":
        tmp = Path(tempfile.mkdtemp(prefix="reelbot-asr-")) / "audio.wav"
        wav = extract_wav(src, tmp)
    try:
        fn = {
            "whisperx": _transcribe_whisperx,
            "openai": _transcribe_openai,
        }.get(chosen, _transcribe_faster_whisper)
        result = fn(wav, language=lang or None, model_name=model_name)
        # Границы слов — по звуку, если есть чем выравнивать (`align.py`). Тогда
        # эвристики ниже не нужны: они чинят тайминги Whisper, а эти уже точные.
        from src.pipeline.align import align_words

        # WhisperX выравнивает сам, своей моделью.
        can_align = chosen != "whisperx"
        fit: dict = {}
        aligned = (
            align_words(result.words, wav, result.language, duration=result.duration, stats=fit)
            if can_align else 0
        )
        # Слова со звуком не сошлись — текст модели текста по звуку напрямую
        # (песня: тайминги whisper-1 на пении врут, а текст верен).
        if not aligned and can_align and align_text_first(result, wav, beat=fit.get("sure")):
            aligned = len(result.words)
        result.meta["aligned_words"] = aligned
        if aligned:
            log.info("слова выровнены по звуку: сдвинуто %d из %d", aligned, len(result.words))
        if settings.asr_trim_word_silence and not aligned:
            trimmed = trim_word_silence(result.words, wav)
            result.meta["trimmed_words"] = trimmed
            if trimmed:
                log.info("обрезано тишины на краях слов: %d слов из %d", trimmed, len(result.words))
        squeezed = 0 if aligned else repair_squeezed_words(result.words)
        result.meta["squeezed_words"] = squeezed
        if squeezed:
            log.info("сжатым словам возвращено время: %d границ из %d слов", squeezed, len(result.words))
        if settings.asr_snap_word_onsets and not aligned:
            snapped = snap_word_onsets(result.words, wav)
            result.meta["snapped_words"] = snapped
            if snapped:
                log.info("начало слова поставлено на начало звука: %d слов из %d",
                         snapped, len(result.words))
        # Платная модель текста — только когда распознавание и так идёт через API:
        # общий ключ OpenAI есть и у локального распознавания (он нужен режиссёру).
        if chosen == "openai" and fill_unheard(result, wav):
            # Новые слова стоят по долям куска — уточняем по звуку вместе со всеми.
            # И когда в первый раз выравнивать было нечего: слов было два-три.
            again = align_words(result.words, wav, result.language, duration=result.duration)
            if again:
                result.meta["aligned_words"] = again
        fixed = unify_script(result.words, result.language, heard_languages(result))
        result.meta["script_fixed"] = fixed
        if fixed:
            log.info("таджикская речь латиницей переписана кириллицей: %d слов из %d",
                     fixed, len(result.words))
        unheard = find_unheard_speech(result.words, wav)
        result.meta["unheard_speech"] = [list(span) for span in unheard]
        if unheard:
            log.info("речь без слов (другой язык или неразборчиво): %d кусков, %.1f с — монтаж их не режет",
                     len(unheard), sum(b - a for a, b in unheard))
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
            tmp.parent.rmdir()

    log.info(
        "ASR: %d слов, язык=%s, бэкенд=%s/%s, отброшено сегментов=%d",
        len(result.words),
        result.language,
        result.backend,
        result.model,
        result.dropped_segments,
    )
    return result


def prewarm(language: str | None = None, model: str | None = None) -> None:
    """Скачать и загрузить модели заранее — на старте воркера, а не в задаче.

    Модель выравнивания зависит от ЯЗЫКА и качается при первом ролике на этом
    языке: для русского это ~1.2 ГБ. Если делать это внутри задачи, пользователь
    смотрит на замерший прогресс-бар, а зависшая закачка (такое бывает) вешает
    задачу целиком. То же правило, что и для Chromium в рендере.
    """
    lang = (settings.whisper_language if language is None else language) or ""
    model_name = model or settings.whisper_model
    chosen = pick_backend(settings.asr_backend)
    log.info("прогрев ASR: бэкенд=%s модель=%s язык=%s", chosen, model_name, lang or "auto")

    if chosen == "openai":
        # Ради этого API и включают: модели в памяти воркера нет. Локальная
        # модель отката грузится только при отказе API, в самой задаче.
        log.info("прогрев ASR не нужен: распознаёт Whisper API")
        return

    if chosen == "faster_whisper":
        _transcribe_faster_whisper  # noqa: B018 — модель грузится при первом вызове
        from faster_whisper import WhisperModel

        device, compute = _device_and_compute()
        key = ("fw", model_name, device, compute, settings.whisper_cpu_threads)
        if key not in _MODEL_CACHE:
            _MODEL_CACHE[key] = WhisperModel(
                model_name, device=device, compute_type=compute,
                cpu_threads=settings.whisper_cpu_threads,
            )
        return

    import whisperx  # type: ignore[import-not-found]

    device, _compute = _device_and_compute()
    _limit_torch_threads()
    _whisperx_model(model_name, lang or None)

    if not lang:
        # Язык определяется по звуку — модель выравнивания заранее не выбрать.
        log.info("прогрев: язык не задан, модель выравнивания подтянется на первом ролике")
        return
    align_key = ("wx-align", lang, device)
    if align_key not in _MODEL_CACHE:
        _MODEL_CACHE[align_key] = whisperx.load_align_model(language_code=lang, device=device)
    log.info("прогрев ASR завершён")


def words_from_json(payload: dict | list) -> list[Word]:
    """Обратная загрузка words.json (для перерендера из сохранённого EDL, §0.4)."""
    items = payload["words"] if isinstance(payload, dict) else payload
    return [Word(**w) for w in items]


if __name__ == "__main__":  # python -m src.pipeline.asr file.mp4 > words.json
    import sys

    from src.core.logging import setup_logging

    setup_logging(settings.log_level)
    if len(sys.argv) < 2:
        raise SystemExit("usage: python -m src.pipeline.asr <file> > words.json")
    res = transcribe(sys.argv[1])
    print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
