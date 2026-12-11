"""M6: автокроп в 9:16 с трекингом центра внимания и лёгким цветокором.

Схема: детекция по кадрам → заполнение пропусков → прямоугольник кропа по
правилам пресета → сглаживание прямоугольника → положение окна на КАЖДЫЙ кадр
(`frame_path`) → динамический `crop` через `sendcmd` → `scale` → `grade`.

Про шаг окна. Трекер смотрит шесть кадров в секунду, а окно обязано двигаться
на каждом: `sendcmd` между командами не интерполирует, и пока команда шла одна
на пробу, окно стояло пять кадров и на шестом прыгало. На ролике с двумя
людьми, где окно переезжает с одного на другого, замер дал скачки по 40-55 px
за один кадр шесть раз в секунду — на глаз это «видео лагает».

Про крупность (Ф6). Масштаб окна выводится ИЗ ДОЛИ ЛИЦА по высоте кадра
(`preset.crop.face_height_ratio`), а не из вписывания bbox. Зритель видит именно
долю, а абсолютный размер бокса детектора сам по себе не значит ничего: одно и
то же лицо на 720p и на 4K даёт разное число пикселей и одну и ту же долю.

Про движение. Крупность меняется ТОЛЬКО на резах — по полю `Cut.framing`,
которое расставляет Python в `director.assign_framing`. Зум внутри куска спорит
с субтитрами, требует физики по номеру кадра и на коротких окнах вырождается в
ступеньку (AUDIT §8.2); смена на резе не требует ничего, потому что в этот
момент картинка и так меняется целиком.

Про кламп. `max_scale` запрещает добирать крупность апскейлом: окно кропа
никогда не ниже `out_h / max_scale`. На вертикальном селфи, снятом в упор, это
значит, что кроп не делает ничего — и это честный ответ, а не отказ. Кроп умеет
только сужать кадр, то есть делать лицо ЕЩЁ крупнее; уменьшить долю лица можно
лишь полями или апскейлом того, чего не снято. Такой случай пишется в лог, чтобы
«доля 47 %» не выглядела ошибкой кадрирования.

Про детектор. В §1 указан mediapipe, но здесь стоит YuNet из OpenCV, который
уже есть в зависимостях:

- opencv-python-headless уже нужен пайплайну, mediapipe тянет отдельное дерево
  зависимостей и жёстко пинит protobuf<5, ломая torch/whisperx в этом окружении;
- YuNet (232 КБ) на дальних и повёрнутых лицах точнее короткофокусного
  BlazeFace, который mediapipe использует по умолчанию.

Интерфейс детектора абстрактный: добавить mediapipe = добавить класс, не трогая
остальную логику.

Про растр анализа. Доля лица — свойство пары «кадр + растр, на котором работал
детектор»: бокс YuNet зависит от пиксельного размера лица, и на одном и том же
кадре число гуляет вдвое (см. samples/README.md). Значит цель `face_height_ratio`
и замер `tests/face_share.py` обязаны говорить об одном растре, иначе кроп целится
не туда, куда меряет DoD. Канон замера — фиксированная ВЫСОТА 1138; здесь она же,
но с потолком по числу пикселей, потому что детекция линейна по площади и на
16:9-входе канон стоил бы 280 мс на кадр вместо 80 (замер на этой машине).

С каноном растр совпадает ТОЛЬКО на 9:16 (и на любом входе не шире 640x1138 по
площади). На всех остальных пропорциях выигрывает потолок площади, и высота
растра уходит от 1138: 16:9 → 640, 1:1 → 853, 4:5 → 954. Насколько при этом
расходится само число, зависит от того, насколько крупно снято лицо. Замер по
samples/phase-0-source.mp4, добитому полями до нужной пропорции (растр crop против
канона h=1138, тест `test_analyze_raster_divergence_from_canon`):

    доля лица ≈ 0.29 (рабочая точка DoD)   16:9  0.281 / 0.294  (−4 %)
                                           1:1   0.295 / 0.298  (−1 %)
    лицо во весь кадр                      16:9  0.627 / 0.472  (+33 %)
                                           1:1   0.613 / 0.459  (+34 %)
                                           4:5   0.554 / 0.489  (+13 %)

То есть в коридоре DoD (0.20-0.30) числа сходятся в пределах нескольких
процентов, а на крупном плане расходятся в разы больше — и там «доля лица» в
логе уже нельзя сравнивать с выводом tests/face_share.py напрямую. Само по себе
расхождение безопасно: растр переоценивает долю, а значит кроп берёт окно шире
заказанного, то есть ошибается в сторону несрезанного лица.
"""

from __future__ import annotations

import logging
import math
import subprocess
from bisect import bisect_right
from dataclasses import dataclass, field, replace
from pathlib import Path
from statistics import median
from typing import Protocol, Sequence

import cv2
import numpy as np

from src.core.config import Settings, settings as default_settings
from src.core.edl import EDL  # noqa: F401 — имя осталось в подписи старых вызовов
from src.core.framing import (  # noqa: F401 — крупность считается в core, здесь прежние имена
    SPAN_DRIFT_TOLERANCE,
    Span,
    _fit_spans,
    _merge_spans,
    framing_spans,
    no_punch,
    normalize_spans,
)
from src.core.preset import Crop, Grade, Preset, load_preset
from src.core.proc import INTERMEDIATE_PRESET, STAGED_GOP, deadline, ffmpeg
from src.pipeline.cut import DeferredCut, load_deferred
from src.pipeline.fps import target_fps
from src.pipeline.lazy import LazyVideo, lazy_enabled, lazy_path, write_lazy
from src.core.track import (
    MISSING_CONF,
    REF_HEIGHT,
    REF_WIDTH,
    CropWindow,
    FaceTrack,
    PersonBox,
    TrackPoint,
    fill_gaps as fill_track_gaps,
    resample,
    smooth,
)
from src.pipeline.probe import MediaInfo, probe

log = logging.getLogger(__name__)

MODELS_DIR = Path(__file__).resolve().parents[2] / "assets" / "models"
YUNET_MODEL = MODELS_DIR / "face_detection_yunet_2023mar.onnx"

TARGET_AR = 9 / 16

# Растр анализа: нормировка по высоте, как в tests/face_share.py, но не дороже
# вертикального канона 640x1138 по площади. На 9:16-входе оба правила совпадают до
# пикселя; на остальных пропорциях побеждает потолок площади, и высота уходит ниже
# 1138 (16:9 → 640, 1:1 → 853). Что это стоит по числу — в докстринге модуля:
# в коридоре DoD расхождение с каноном единицы процентов, на крупном плане — до
# 34 %. Прежняя нормировка по ширине 640 давала на 16:9 растр 640x360, то есть
# высоту лица вдвое меньше канона.
ANALYZE_HEIGHT = 1138
ANALYZE_PIXELS = 640 * ANALYZE_HEIGHT
# Пол по высоте растра: на сверхшироком входе (21:9 и шире) потолок площади увёл бы
# анализ на 554 px, то есть лицо пришло бы к детектору вдвое мельче канона и бокс
# уехал бы вместе с ним. Такие пропорции редки, поэтому здесь площадь уступает —
# перерасход по цене доходит до полутора раз, но число остаётся сравнимым.
ANALYZE_MIN_HEIGHT = ANALYZE_HEIGHT // 2

# Где макушка относительно того, что видит детектор. Правило существует ровно
# затем, чтобы не срезать лоб, поэтому обязано ошибаться в сторону запаса.
#
# Замер по samples/phase-0-source.mp4 на растре 640x1138, макушка снята по
# пиксельной линейке на пяти кадрах (1, 5, 10, 15, 19 с). Требуемый множитель:
#
#   (верх бокса − макушка) / высота бокса   0.478 0.199 0.403 0.566 0.157  → 3.6×
#   (глаза − макушка) / (рот − глаза)       1.190 1.016 1.063 1.569 1.118  → 1.5×
#
# Отсюда правило по ландмаркам, а не по боксу. Бокс YuNet на одном и том же лице
# гуляет по высоте на ±15 % от кадра к кадру, и его верх ходит от линии бровей до
# середины лба; пара «глаза-рот» — плоскостной размер лица, он стабильнее вдвое.
# Прежняя константа HEAD_ABOVE_BOX = 0.4 ссылалась на множитель 1.4 из
# tests/face_share.py, который там сам помечен как некалиброванный: на этих кадрах
# она то завышает запас на 12 % высоты кадра, то срезает макушку.
# Граница по выборке, а не калибровка правила: пять кадров ОДНОГО лица с одной
# причёской, макушка снята рукой с округлением до 5 px на растре высотой 1138.
# 1.6 — это «максимум по выборке (1.569) плюс чуть-чуть»: на худшем кадре (t=15)
# запас оценки над снятой макушкой 6.7 px, то есть в пределах точности самого
# замера. На длинных волосах, шапке или высокой причёске правило поедет, и это
# видно будет только глазами. Расширять — вторым и третьим человеком в HEAD_SAMPLES,
# а не подкруткой константы.
HEAD_ABOVE_EYES = 1.6
# Запасные оценки для детектора без ландмарок (Haar). Проверить их на том же
# клипе нечем: Haar нашёл лицо на 1 кадре из 5, — поэтому они калиброваны по
# геометрии YuNet и взяты по верхней границе разброса, то есть заведомо свободнее.
HEAD_ABOVE_BOX = 0.6
EYES_BELOW_BOX_TOP = 0.2  # медиана замеренного (глаза − верх бокса)/h = 0.178

# Насколько крупнее должно быть чужое лицо, чтобы отобрать окно у того, за которым
# трек уже идёт. Без гистерезиса на кадре с двумя людьми окно скачет между ними,
# потому что «самое крупное» меняется от пробы к пробе.
FACE_SWITCH_RATIO = 1.5

# --- Кадр на двоих. Два человека в кадре снимаются «как снято»: без укрупнений,
# и окно обязано вмещать обоих (просьба владельца 08.12.2026, образец — ролики,
# где вертикальный кадр с двумя людьми показан целиком).
#
# Второе лицо считается человеком, а не прохожим на фоне, когда оно не мельче
# 40 % самого крупного по высоте и детектор в нём уверен. Порог уверенности выше
# рабочего порога YuNet (0.6): на 0.6–0.7 он находит «лица» в плакатах и складках
# одежды. Haar уверенности не даёт вовсе (ставится 0.5), поэтому на запасном
# детекторе кадр на двоих не объявляется — его ложные срабатывания слишком часты.
GROUP_FACE_RATIO = 0.4
GROUP_MIN_SCORE = 0.7
# Доля проб с двумя такими лицами (среди проб, где лицо вообще нашлось), начиная
# с которой весь ролик — кадр на двоих. Решение одно на ролик: пробы решают
# голосованием, а не каждая за себя, иначе кадр дёргался бы между режимами.
# Порог ниже половины нарочно: второй человек то отворачивается, то наклоняется,
# и детектор теряет его на части проб. Ошибка в сторону «двое» стоит дёшево
# (ролик выйдет как снят), ошибка в сторону «один» отрезает человека.
GROUP_MIN_SHARE = 0.3
GROUP_MIN_PROBES = 3
# Поля вокруг лиц в окне на двоих, в долях ширины лица: с каждой стороны
# человеку оставляем волосы, ухо и начало плеча, а не режем по боксу детектора.
GROUP_SIDE_MARGIN = 0.6
# Лица не поместились в 9:16-окно: кадр вписывается по ширине, сверху и снизу —
# размытая копия. Фон мылится на растре в FIT_BLUR_SHRINK раз меньше выхода
# (размытие полного кадра 1080×1920 стоило бы дороже самого кропа).
FIT_BLUR_SHRINK = 4
FIT_BLUR_SIGMA = 10
FIT_BLUR_DIM = -0.08
# Окно шире этой доли кадра — берём кадр целиком: ради пары процентов ширины
# не стоит отрезать край картинки.
FIT_WHOLE_FRAME = 0.92
# То же с другой стороны: полоса с людьми шире 9:16-окна меньше чем на эту долю
# — окно остаётся 9:16, поля у лиц чуть уже (`GROUP_SIDE_MARGIN` это терпит).
# Иначе картинка вписывалась бы по ширине с полосками размытия в несколько
# пикселей сверху и снизу, а это читается как брак кодирования.
GROUP_FIT_SLACK = 0.08

# Склейка в самом исходнике (ролик пришёл уже смонтированным из нескольких
# планов). На ней окно обязано встать на новое место сразу: сглаживание,
# идущее сквозь склейку, везёт окно от прежнего лица к новому ещё секунду, и
# кадр после каждого реза «доезжает». Склейка — одиночный всплеск разницы
# соседних кадров на миниатюре; быстрое движение даёт разницу того же порядка,
# но держит её несколько кадров подряд. Замер на ролике с одиннадцатью
# склейками: на них разница 28-61 при соседях 1-4, на самом быстром проезде
# камеры — 14-22 двенадцать кадров подряд.
CUT_THUMB_WIDTH = 32
CUT_MIN_DIFF = 12.0
CUT_SPIKE = 4.0
CUT_SCAN_TIMEOUT = 1800

# Сколько проб подряд смотрит медиана перед сглаживанием. Чужое лицо, на пару
# проб перехватившее трек (прошёл человек, детектор на миг потерял своего),
# утаскивало окно в сторону и обратно — на глаз это «кадр поплыл». Медиана по
# пяти пробам такой выброс до двух проб выкидывает, а ход и остановку не трогает.
BLIP_SAMPLES = 5

# Потолок частоты смен крупности: чаще одной на столько секунд — это уже не
# монтаж, а мельтешение, и такой EDL сводится к одному окну на весь ролик.
#
# Раньше здесь стоял АБСОЛЮТНЫЙ потолок в 12 кусков, и он тихо выключал всю Ф6 на
# длинных роликах: при выдержке режиссёра 2.2 с смоделированная нарезка даёт 14
# кусков на минуте и 42 на трёх, то есть любой ролик длиннее полуминуты терял
# крупность целиком — и без единой строчки в логе на уровне WARNING.
#
# Пересчёт кусков в секунды. n кусков занимают не n интервалов, а n−1: между
# первой и последней сменой их ровно n−1. `director.FRAMING_MIN_HOLD` = 4.5 с
# гарантирует именно ИНТЕРВАЛ, поэтому честный потолок — `covered / 4.0 + 1`.
# Без «+1» согласование было мнимым: на 10-20-секундных роликах (то есть на
# основном формате) собственный план режиссёра пробивал потолок и Ф6 схлопывалась
# в одно окно. Свип 20 000 случайных нарезок с длинами от cut_min_segment: 20
# нарушений старой формулой (все на 10-20 с), 0 — новой. Пример: куски
# [4.8, 4.77, 2.11] дают три крупности на 11.68 с, где старый потолок разрешал две.
MIN_SECONDS_PER_FRAMING = 4.0
# Меньше двух кусков смысла не имеет: это и есть «одно окно».
MIN_FRAMING_SEGMENTS = 2

# Насколько окна соседних кусков должны различаться, чтобы держать ради этого
# отдельную ветку графа. На 4K-входе кламп `max_scale` сводит wide и tight почти
# в одно окно (замер: 1214x2158 против 1204x2140 — 0.8 % по масштабу и 0.002 по
# доле лица), и ради невидимой разницы граф уходил в split/trim/concat — лишний
# стык и лишний риск. Порог 4 % — примерно там, где смена крупности вообще
# начинает читаться на глаз.
FRAMING_MERGE_TOLERANCE = 0.04

# Порог насыщенности, выше которого кожа уходит в красноту (QUALITY_PLAN, Ф3).
SATURATION_RED_SKIN = 1.2

# Порог виньетки, выше которого рамка перестаёт быть «лёгким цветокором».
# Замер по плоской серой карте 1080x1920 (ffmpeg -f lavfi color=gray, тот же
# фильтр, что собирает grade_filter), яркость относительно центра:
#
#   angle   верх-центр   угол
#   0.15       0.96      0.95
#   0.20       0.92      0.91
#   0.25       0.89      0.86
#   0.40       0.74      0.66
#   0.63       0.45      0.33   ← дефолт ffmpeg PI/5 и значение пресета glass
#
# 0.63 гасит углы до трети центра, а верх и низ 9:16-кадра — до 45 %, то есть
# затемняет и макушку, и полосу субтитров. Это уже не «настолько, чтобы не было
# видно», а художественное решение, и принимать его должен владелец пресета, а не
# код. Порог 0.25 — верх диапазона, на котором падение к краю ещё в пределах
# ~10 % и на глаз не читается.
VIGNETTE_VISIBLE = 0.25


@dataclass(slots=True)
class Detection:
    x: float  # центр по горизонтали, пиксели исходника
    y: float
    score: float
    area: float
    # Размеры бокса нужны отдельно от площади: доля лица меряется по ВЫСОТЕ кадра,
    # а из area её не вытащить. Обязательные, без значений по умолчанию: детектор,
    # который их не заполнит, обязан упасть на конструкторе, а не молча выдать
    # «лиц не найдено» в замере доли лица.
    w: float
    h: float
    # Ландмарки детектора: линия глаз и линия рта. None — считаем оценкой по боксу.
    eye_y: float | None = None
    mouth_y: float | None = None

    @property
    def top(self) -> float:
        """Верхняя граница бокса детектора (от бровей до середины лба, см. замер)."""
        return self.y - self.h / 2

    @property
    def head_top(self) -> float:
        """Оценка макушки — волосы и лоб выше бокса.

        По ландмаркам, когда они есть: «глаза-рот» устойчив к дрожи бокса, а на
        нём и стоит правило «макушка не обрезана». По высоте бокса — только для
        детектора без ландмарок.
        """
        if self.eye_y is not None and self.mouth_y is not None and self.mouth_y > self.eye_y:
            return self.eye_y - HEAD_ABOVE_EYES * (self.mouth_y - self.eye_y)
        return self.top - HEAD_ABOVE_BOX * self.h

    @property
    def eyes(self) -> float:
        """Линия глаз: из ландмарок, иначе оценка по высоте бокса."""
        if self.eye_y is not None:
            return self.eye_y
        return self.top + EYES_BELOW_BOX_TOP * self.h

    def rescaled(self, k: float, ky: float | None = None) -> "Detection":
        """Тот же бокс в другом масштабе кадра: детекция идёт на ужатой копии.

        `ky` — свой множитель по вертикали: копия отложенной нарезки округлена до
        чётных пикселей, и её пропорция на долю процента не та, что у кадра.
        """
        ky = k if ky is None else ky
        return Detection(
            x=self.x * k,
            y=self.y * ky,
            score=self.score,
            area=self.area * k * ky,
            w=self.w * k,
            h=self.h * ky,
            eye_y=None if self.eye_y is None else self.eye_y * ky,
            mouth_y=None if self.mouth_y is None else self.mouth_y * ky,
        )


class Detector(Protocol):
    name: str

    def detect(self, frame: np.ndarray) -> list[Detection]: ...


class YuNetDetector:
    """DNN-детектор лиц из OpenCV Zoo. Основной путь."""

    name = "yunet"

    def __init__(self, model_path: Path = YUNET_MODEL, score: float = 0.6) -> None:
        if not model_path.exists():
            raise FileNotFoundError(f"нет модели детектора: {model_path}")
        self._net = cv2.FaceDetectorYN.create(str(model_path), "", (320, 320), score, 0.3, 5000)
        self._size: tuple[int, int] | None = None

    def detect(self, frame: np.ndarray) -> list[Detection]:
        h, w = frame.shape[:2]
        if self._size != (w, h):
            self._net.setInputSize((w, h))
            self._size = (w, h)
        _, faces = self._net.detect(frame)
        if faces is None:
            return []
        out: list[Detection] = []
        for f in faces:
            fx, fy, fw, fh, *_rest = f
            # f[4:6] и f[6:8] — правый и левый глаз, f[10:12] и f[12:14] — углы рта.
            # Линии глаз и рта из ландмарок честнее любой доли от высоты бокса: на
            # наклоне головы бокс едет, ландмарки нет.
            has_marks = len(f) >= 15
            eye_y = (float(f[5]) + float(f[7])) / 2 if has_marks else None
            mouth_y = (float(f[11]) + float(f[13])) / 2 if has_marks else None
            out.append(
                Detection(
                    x=float(fx) + float(fw) / 2,
                    y=float(fy) + float(fh) / 2,
                    score=float(f[-1]),
                    area=float(fw) * float(fh),
                    w=float(fw),
                    h=float(fh),
                    eye_y=eye_y,
                    mouth_y=mouth_y,
                )
            )
        return out


class HaarDetector:
    """Фолбэк без внешних файлов: каскад идёт в комплекте с OpenCV."""

    name = "haar"

    def __init__(self) -> None:
        path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        self._cascade = cv2.CascadeClassifier(path)
        if self._cascade.empty():
            raise RuntimeError(f"не загрузился каскад {path}")

    def detect(self, frame: np.ndarray) -> list[Detection]:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        faces = self._cascade.detectMultiScale(
            gray, scaleFactor=1.15, minNeighbors=5, minSize=(48, 48)
        )
        return [
            Detection(
                x=float(x) + w / 2,
                y=float(y) + h / 2,
                score=0.5,
                area=float(w * h),
                w=float(w),
                h=float(h),
            )
            for (x, y, w, h) in faces
        ]


def make_detector() -> Detector:
    try:
        return YuNetDetector()
    except Exception as e:  # noqa: BLE001 — детектор не должен ронять пайплайн
        log.warning("YuNet недоступен (%s), беру Haar", e)
        return HaarDetector()


# --------------------------------------------------------------------------- трек


@dataclass(slots=True)
class Track:
    """Проход по кадрам: в каждой пробе либо лицо, либо запасной центр внимания."""

    times: list[float] = field(default_factory=list)
    faces: list[Detection | None] = field(default_factory=list)
    # Центр масс движения — только по горизонтали: для кадрирования головы у
    # вертикали центра масс нет никакого смысла.
    motion_x: list[float | None] = field(default_factory=list)
    detector: str = "—"
    # Растр, на котором работал детектор. Не деталь реализации, а часть числа:
    # доля лица без него несравнима между прогонами (samples/README.md).
    analyzed: tuple[int, int] = (0, 0)
    # Склейки в самом файле: время первого кадра каждого нового плана, секунды.
    cuts: list[float] = field(default_factory=list)
    # Все «полноправные» лица пробы (`people_in`), когда их два и больше; иначе
    # пустой кортеж. Параллелен `times`; у трека, собранного руками без этого
    # поля, он пуст — значит, второго человека никто не видел.
    people: list[tuple[Detection, ...]] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.times)

    def group_share(self) -> float:
        """Доля проб с двумя и более людьми — среди проб, где лицо нашлось."""
        seen = sum(1 for f in self.faces if f is not None)
        if not seen:
            return 0.0
        return sum(1 for p in self.people if len(p) >= 2) / seen

    def is_group(self) -> bool:
        """Кадр на двоих: решение одно на весь ролик (см. GROUP_MIN_SHARE)."""
        together = sum(1 for p in self.people if len(p) >= 2)
        return together >= GROUP_MIN_PROBES and self.group_share() >= GROUP_MIN_SHARE

    def face_height(self, lo: int = 0, hi: int | None = None) -> float:
        """Медианная высота лица на срезе проб. 0.0 — лиц не было.

        Медиана, а не среднее: один сорвавшийся бокс на пол-кадра иначе утащит
        крупность всего куска.
        """
        hs = [f.h for f in self.faces[lo:hi] if f is not None and f.h > 0]
        return float(median(hs)) if hs else 0.0

    def eye_to_head(self, lo: int = 0, hi: int | None = None) -> float:
        """Медианное расстояние от макушки до линии глаз. 0.0 — лиц не было."""
        ds = [f.eyes - f.head_top for f in self.faces[lo:hi] if f is not None and f.h > 0]
        return float(median(ds)) if ds else 0.0


def _motion_center(prev: np.ndarray, cur: np.ndarray) -> float | None:
    """Центр масс движения — запасной «центр внимания», когда лиц нет."""
    diff = cv2.absdiff(prev, cur)
    diff = cv2.GaussianBlur(diff, (21, 21), 0)
    _, mask = cv2.threshold(diff, 18, 255, cv2.THRESH_BINARY)
    column = mask.sum(axis=0).astype(np.float64)
    total = column.sum()
    if total < 255 * 40:  # почти статичный кадр
        return None
    xs = np.arange(column.size, dtype=np.float64)
    return float((column * xs).sum() / total)


def analyze_scale(width: int, height: int) -> float:
    """Во сколько раз ужать (или растянуть) кадр перед детекцией.

    Правило: нормировка по ВЫСОТЕ до `ANALYZE_HEIGHT`, пока хватает бюджета
    площади; не хватило — растр фиксированной площади с той же пропорцией кадра;
    и пол по высоте на сверхшироком входе.

    Нормировка по высоте нужна затем, что доля лица меряется по высоте: при
    фиксированной высоте растра лицо одной и той же доли всегда приходит к
    детектору одного пиксельного размера. Нормировка по ширине (как было) этого не
    даёт вовсе: 16:9-вход уезжал на 640x360.

    Но бюджет площади выигрывает у высоты на ВСЁМ, кроме 9:16 (16:9 → 1138x640,
    1:1 → 853x853, 4:5 → 763x954), поэтому «растр совпадает с tests/face_share.py»
    верно только для вертикального входа. Насколько расходится само число — в
    докстринге модуля: в коридоре DoD единицы процентов, на крупном плане до 34 %.
    Цена канона — 281 мс на пробу против 80 мс на 16:9 (замер YuNet на этой
    машине), поэтому потолок оставлен, а расхождение задокументировано и
    закреплено тестом, а не выдано за отсутствующее.
    """
    if width <= 0 or height <= 0:
        return 1.0
    scale = ANALYZE_HEIGHT / height
    if scale * scale * width * height > ANALYZE_PIXELS:
        scale = (ANALYZE_PIXELS / (width * height)) ** 0.5
    return max(scale, ANALYZE_MIN_HEIGHT / height)


def _resize(frame: np.ndarray, scale: float) -> np.ndarray:
    """Кадр в растр анализа. Интерполяция та же, что в tests/face_share.py."""
    if abs(scale - 1.0) < 1e-9:
        return frame
    interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
    return cv2.resize(frame, None, fx=scale, fy=scale, interpolation=interp)


def pick_face(dets: Sequence[Detection], prev: Detection | None) -> Detection | None:
    """Из всех лиц кадра — то, за которым идёт трек.

    Без памяти о предыдущей пробе выбор «самое крупное» на кадре с двумя людьми
    переключается туда-сюда от пробы к пробе, и окно кропа скачет между лицами
    (сглаживание такой скачок не лечит: он больше мёртвой зоны). Поэтому лицо,
    перекрывающееся с прошлым, уступает соседу только когда тот крупнее в
    FACE_SWITCH_RATIO раз — то есть когда в кадр реально вошёл другой человек.
    """
    if not dets:
        return None
    best = max(dets, key=lambda d: d.area * (0.5 + d.score))
    if prev is None or prev.w <= 0 or prev.h <= 0:
        return best
    near = [
        d
        for d in dets
        if abs(d.x - prev.x) < 0.6 * prev.w and abs(d.y - prev.y) < 0.6 * prev.h
    ]
    if not near:
        return best
    keep = max(near, key=lambda d: d.area * (0.5 + d.score))
    return keep if keep.area * FACE_SWITCH_RATIO >= best.area else best


def people_in(dets: Sequence[Detection]) -> tuple[Detection, ...]:
    """Лица пробы, которые считаются людьми в кадре, а не фоном.

    Уверенные (`GROUP_MIN_SCORE`) и сравнимые по размеру: не мельче
    `GROUP_FACE_RATIO` от самого высокого из уверенных. Прохожий на заднем плане
    и лицо на плакате под правило не попадают. Меньше двух — пустой кортеж:
    одному человеку список «всех» не нужен, его ведёт `pick_face`.
    """
    sure = [d for d in dets if d.score >= GROUP_MIN_SCORE and d.h > 0]
    if len(sure) < 2:
        return ()
    tallest = max(d.h for d in sure)
    peers = tuple(d for d in sure if d.h >= GROUP_FACE_RATIO * tallest)
    return peers if len(peers) >= 2 else ()


def find_cuts(diffs: Sequence[float]) -> list[int]:
    """Номера кадров, с которых начинается новый план.

    `diffs[i]` — разница кадра `i` с предыдущим (`diffs[0]` = 0). Склейка —
    всплеск выше порога, который в `CUT_SPIKE` раз выше обоих соседей: движение
    и вспышка дают высокую разницу на соседних кадрах тоже и сюда не попадают.
    Пропущенная склейка стоит прежнего поведения (окно доезжает), ложная —
    скачка окна посреди плана, поэтому правило ошибается в сторону пропуска.
    """
    out: list[int] = []
    n = len(diffs)
    for i in range(1, n):
        d = diffs[i]
        if d <= CUT_MIN_DIFF:
            continue
        around = max(diffs[i - 1], diffs[i + 1] if i + 1 < n else 0.0)
        if d > CUT_SPIKE * around:
            out.append(i)
    return out


def scene_cuts(path: Path, info: MediaInfo, cfg: Settings | None = None) -> list[int]:
    """Склейки в файле: номера первых кадров новых планов. Не вышло — пусто.

    Отдельный проход ffmpeg, а не кадры из цикла трекера: тот достаёт из
    декодера одну пробу из пяти, а склейку надо знать с точностью до кадра.
    Достать все кадры через OpenCV втрое дороже (перевод 4K-кадра в BGR): замер
    на 52 с 4K — 42 с против 10 с здесь.
    """
    cfg = cfg or default_settings
    if info.width <= 0 or info.height <= 0:
        return []
    w = CUT_THUMB_WIDTH
    h = _even(w * info.height / info.width)
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error"]
    if cfg.ffmpeg_threads > 0:
        cmd += ["-threads", str(cfg.ffmpeg_threads)]
    cmd += [
        "-i", str(path), "-an",
        "-vf", f"scale={w}:{h}:flags=area,format=gray",
        # Кадр в кадр, как их отдаёт декодер: номера обязаны совпасть с теми,
        # что считает цикл трекера.
        "-fps_mode", "passthrough",
        "-f", "rawvideo", "-",
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as e:
        log.warning("склейки не искали: ffmpeg не запустился (%s)", e)
        return []
    try:
        with deadline(proc, CUT_SCAN_TIMEOUT):
            assert proc.stdout is not None
            raw = proc.stdout.read()
    finally:
        if proc.poll() is None:
            proc.kill()
        if proc.stdout is not None:
            proc.stdout.close()
        proc.wait()
    frames = len(raw) // (w * h)
    if proc.returncode != 0 or frames < 3:
        log.warning("склейки не искали: ffmpeg отдал %d кадров, код %s", frames, proc.returncode)
        return []
    return _cuts_in_thumbs(raw, w, h)


def _cuts_in_thumbs(raw: bytes, w: int, h: int) -> list[int]:
    """Склейки по уменьшенным серым кадрам, лежащим подряд."""
    frames = len(raw) // (w * h)
    if frames < 3:
        return []
    thumbs = np.frombuffer(raw[: frames * w * h], dtype=np.uint8).reshape(frames, h * w)
    diffs = np.abs(np.diff(thumbs.astype(np.int16), axis=0)).mean(axis=1)
    return find_cuts([0.0, *diffs.tolist()])


def track_attention(
    path: str | Path,
    *,
    info: MediaInfo | None = None,
    sample_fps: float = 6.0,
    detector: Detector | None = None,
    find_scene_cuts: bool = True,
    deferred: DeferredCut | None = None,
    region: tuple[int, int, int, int] | None = None,
) -> Track:
    """Кадры → трек лица в пикселях ИСХОДНИКА.

    `deferred` — нарезка отложена (`pipeline/cut.py`): `path` тогда — её
    `cut.mp4`, где уже лежит каждый `deferred.step`-й кадр в растре детектора, а
    уменьшенные кадры для склеек сняты тем же проходом. Декодировать и ужимать
    здесь нечего, остаётся сам детектор. `info` — кадр и частота НАРЕЗКИ.

    Детекция идёт на кадре, приведённом к растру анализа (`analyze_scale`): у
    YuNet ограниченный диапазон размеров лиц, и на крупном селфи в нативном
    разрешении он цепляется за часть лица вместо целого.

    На склейке внутри файла (`scene_cuts`) память о прошлой пробе сбрасывается:
    в новом плане прежнего лица нет, и «держаться за ближайшее к нему» значило
    бы выбрать случайное.
    """
    path = Path(path)
    info = info or probe(path)
    detector = detector or make_detector()
    if deferred is None:
        cut_frames = scene_cuts(path, info) if find_scene_cuts else []
    elif find_scene_cuts:
        cut_frames = _cuts_in_thumbs(
            Path(deferred.thumbs).read_bytes(), deferred.thumb_w, deferred.thumb_h
        )
    else:
        cut_frames = []

    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError(f"OpenCV не открыл файл: {path}")

    if deferred is None:
        src_fps = cap.get(cv2.CAP_PROP_FPS) or info.fps or 30.0
        step = max(1, int(round(src_fps / max(0.5, sample_fps))))
        scale = analyze_scale(info.width, info.height)
        # Кадр файла → кадр ролика и обратный масштаб бокса по осям.
        stride, back_x, back_y = 1, 1.0 / scale, 1.0 / scale
    else:
        # В файле уже пробы: k-й кадр файла — кадр нарезки номер k·stride, размер
        # готовый. Реже, чем сняты (застывшее окно смотрит раз в секунду), пробы
        # берутся через одну-несколько.
        src_fps = float(deferred.fps)
        stride = deferred.step
        step = max(1, int(round(src_fps / max(0.5, sample_fps) / stride)))
        scale = 1.0
        back_x = deferred.width / deferred.proxy_w
        back_y = deferred.height / deferred.proxy_h

    track = Track(detector=detector.name, cuts=[f / src_fps for f in cut_frames])
    prev_gray: np.ndarray | None = None
    prev_face: Detection | None = None
    idx = 0
    faces_found = 0
    seen_cuts = 0

    while True:
        ok = cap.grab()
        if not ok:
            break
        if idx % step:
            idx += 1
            continue
        ok, frame = cap.retrieve()
        idx += 1
        if not ok or frame is None:
            continue
        if region is not None:
            # Кадр без чёрных полос (`find_bars`): трек — в координатах картинки.
            rx, ry, rw, rh = region
            frame = frame[ry:ry + rh, rx:rx + rw]

        frame_no = (idx - 1) * stride
        passed = bisect_right(cut_frames, frame_no)
        if passed != seen_cuts:
            seen_cuts = passed
            prev_face = None
            prev_gray = None

        small = _resize(frame, scale)
        track.analyzed = (small.shape[1], small.shape[0])
        t = frame_no / src_fps
        dets = detector.detect(small)
        best = pick_face(dets, prev_face)
        # Все люди пробы — из той же детекции, второго прохода по видео нет.
        track.people.append(tuple(d.rescaled(back_x, back_y) for d in people_in(dets)))
        if best is not None:
            track.faces.append(best.rescaled(back_x, back_y))
            track.motion_x.append(None)
            faces_found += 1
            prev_face = best
            prev_gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        else:
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            mx = _motion_center(prev_gray, gray) if prev_gray is not None else None
            track.faces.append(None)
            track.motion_x.append(mx * back_x if mx is not None else None)
            prev_gray = gray
        track.times.append(t)

    cap.release()
    log.info(
        "трекинг: %d проб, лицо найдено в %d (%.0f%%), детектор=%s на %dx%d, склеек в файле %d",
        len(track), faces_found, 100 * faces_found / max(1, len(track)), detector.name,
        track.analyzed[0], track.analyzed[1], len(track.cuts),
    )
    together = sum(1 for p in track.people if len(p) >= 2)
    log.info(
        "люди в кадре: двое и больше в %d пробах из %d с лицом (%.0f%%, порог %.0f%%) — %s",
        together, faces_found, 100 * track.group_share(), 100 * GROUP_MIN_SHARE,
        "кадр на двоих, без укрупнений" if track.is_group() else "один человек",
    )
    return track


def fill_gaps(values: Sequence[float | None], default: float) -> list[float]:
    """Пропуски — линейной интерполяцией между известными, края — удержанием."""
    n = len(values)
    out: list[float] = [default] * n
    if not any(v is not None for v in values):
        return out

    # Два линейных прохода вместо поиска соседей на каждом шаге: трёхминутный
    # ролик даёт больше тысячи проб, а рядов три — квадрат тут не нужен.
    prev_known: list[int | None] = [None] * n
    next_known: list[int | None] = [None] * n
    last: int | None = None
    for i in range(n):
        if values[i] is not None:
            last = i
        prev_known[i] = last
    nxt: int | None = None
    for i in range(n - 1, -1, -1):
        if values[i] is not None:
            nxt = i
        next_known[i] = nxt

    for i in range(n):
        v = values[i]
        if v is not None:
            out[i] = float(v)
            continue
        a, b = prev_known[i], next_known[i]
        if a is not None and b is not None:
            va, vb = float(values[a]), float(values[b])  # type: ignore[arg-type]
            out[i] = va + (vb - va) * (i - a) / (b - a)
        elif a is not None:
            out[i] = float(values[a])  # type: ignore[arg-type]
        else:
            out[i] = float(values[b])  # type: ignore[arg-type]
    return out


def moving_average(values: Sequence[float], window: int) -> list[float]:
    """Скользящее среднее с симметричным окном и удержанием краёв."""
    if window <= 1 or not values:
        return list(values)
    half = window // 2
    n = len(values)
    out: list[float] = []
    for i in range(n):
        lo, hi = max(0, i - half), min(n, i + half + 1)
        out.append(sum(values[lo:hi]) / (hi - lo))
    return out


def median_filter(values: Sequence[float], window: int) -> list[float]:
    """Скользящая медиана с симметричным окном; у краёв окно короче."""
    if window <= 1 or len(values) < 3:
        return list(values)
    half = window // 2
    n = len(values)
    return [float(median(values[max(0, i - half): min(n, i + half + 1)])) for i in range(n)]


def apply_deadzone(values: Sequence[float], threshold: float) -> list[float]:
    """Камера стоит, пока объект не ушёл дальше порога, дальше идёт за ним с лагом.

    Без мёртвой зоны центр дрожит на пиксель-другой каждый кадр и картинка
    «плывёт». Но гасить дрожь скачком нельзя: прежняя версия при срабатывании
    переставляла окно сразу на полную новую позицию, то есть ровно на порог
    (1.2 % ширины окна — 14 px на окне 1214), и `sendcmd` делал это мгновенно,
    без интерполяции. Получался тот же артефакт, что «ступенька масштаба» из
    AUDIT §8.2, только по горизонтали: из реального прогона
    `1.500-1.667 crop@c0 x 1307` после `x 1321` — 14 px за один кадр.

    Поэтому здесь люфт, а не защёлка: выход отстаёт от цели ровно на порог и
    дальше движется с её собственным шагом. Дрожь внутри порога по-прежнему не
    проходит, а начавшееся движение не даёт скачка больше шага самой цели.
    """
    if not values:
        return []
    out = [values[0]]
    for v in values[1:]:
        last = out[-1]
        if v - last > threshold:
            out.append(v - threshold)
        elif last - v > threshold:
            out.append(v + threshold)
        else:
            out.append(last)
    return out


def frame_times(start: float, end: float, fps: float) -> list[float]:
    """Времена кадров куска `[start, end)` на сетке `fps`. Хотя бы один кадр."""
    first = math.ceil(start * fps - 1e-6)
    stop = math.ceil(end * fps - 1e-6)
    return [f / fps for f in range(first, max(stop, first + 1))]


def frame_path(
    times: Sequence[float], values: Sequence[float], at: Sequence[float], *, blend: int = 1
) -> list[float]:
    """Положение окна по пробам трекера → положение на каждом кадре.

    Между пробами — линейно, до первой и после последней — удержание. Поверх
    идёт короткое среднее шириной в шаг проб (`blend` кадров): ломаная из
    отрезков меняет скорость рывком на каждой пробе, а после среднего скорость
    непрерывна. Стоящее окно остаётся стоять — среднее от постоянного ряда.
    """
    if not times or not at:
        return []
    path = [float(v) for v in np.interp(at, times, values)]
    return moving_average(path, blend)


# --------------------------------------------------------------------------- геометрия


def _clamp(v: float, lo: float, hi: float) -> float:
    return min(max(v, lo), hi)


def _even(value: float, *, minimum: int = 2) -> int:
    """Чётное число пикселей: yuv420p не умеет нечётные размеры."""
    n = int(round(value))
    return max(minimum, n - n % 2)


def crop_size(width: int, height: int, target_ar: float = TARGET_AR) -> tuple[int, int]:
    """Наибольшее окно с нужным соотношением, влезающее в кадр. Чётные размеры."""
    src_ar = width / height
    if src_ar > target_ar:
        w = int(height * target_ar)
        h = height
    else:
        w = width
        h = int(width / target_ar)
    return (w - w % 2, h - h % 2)


def window_bounds(
    frame_w: int, frame_h: int, out_w: int, out_h: int, max_scale: float
) -> tuple[float, float]:
    """Допустимая высота окна кропа: (минимум, максимум) в пикселях исходника.

    Максимум — наибольшее окно нужного соотношения, влезающее в кадр: шире не
    бывает, кроп не добавляет того, чего не снято. Минимум — кламп апскейла: окно
    ниже `out_h / max_scale` пришлось бы растягивать сильнее, чем разрешено, и
    крупность добиралась бы мылом. Если кламп строже кадра (исходник мельче
    выхода, как любое 720p селфи), минимум опускается до максимума: выбора всё
    равно нет, а падать здесь не за что.
    """
    _, base_h = crop_size(frame_w, frame_h, out_w / out_h)
    hi = float(base_h)
    lo = min(hi, out_h / max(0.01, max_scale))
    return lo, hi


def window_height(
    face_h: float, eye_to_head: float, *, ratio: float, crop: Crop, lo: float, hi: float
) -> float:
    """Высота окна кропа из доли лица, с поправкой на макушку.

    `face_h / ratio` даёт ровно заказанную долю лица. Второе слагаемое — чистая
    геометрия: линия глаз стоит на `eye_line_ratio` высоты кадра, макушка обязана
    оказаться выше неё ещё на `headroom_ratio`, а значит окно не может быть ниже
    `(глаза − макушка) / (eye_line_ratio − headroom_ratio)`. Не влезает —
    уменьшаем крупность, то есть увеличиваем окно.
    """
    if face_h <= 0:
        return hi
    want = face_h / max(0.01, ratio)
    room = crop.eye_line_ratio - crop.headroom_ratio
    if room > 0.01 and eye_to_head > 0:
        want = max(want, eye_to_head / room)
    return _clamp(want, lo, hi)


def place_window(
    center_x: float,
    eyes: float,
    head_top: float,
    *,
    win_w: float,
    win_h: float,
    frame_w: int,
    frame_h: int,
    crop: Crop,
) -> tuple[float, float]:
    """Левый верхний угол окна кропа для одной пробы.

    По горизонтали — центр внимания. По вертикали — линия глаз на
    `eye_line_ratio` высоты кадра, а не центр: голова по центру читается как
    кадр из видеозвонка. Если окно оказалось слишком тесным (кламп по апскейлу не
    дал его увеличить), макушка важнее линии глаз — срезанный лоб не лечится
    ничем, а съехавшая на пару процентов линия глаз незаметна.
    """
    x = center_x - win_w / 2
    y = eyes - crop.eye_line_ratio * win_h
    y = min(y, head_top - crop.headroom_ratio * win_h)
    return _clamp(x, 0, frame_w - win_w), _clamp(y, 0, frame_h - win_h)


def clamp_window(edges: Sequence[float], window: int, frame: int) -> list[int]:
    """Левая (верхняя) граница окна, прижатая внутрь кадра."""
    limit = max(0, frame - window)
    return [int(round(_clamp(e, 0, limit))) for e in edges]


def clamp_track(centers: Sequence[float], window: int, frame: int) -> list[int]:
    """Центр → левая граница окна, прижатая внутрь кадра."""
    return clamp_window([c - window / 2 for c in centers], window, frame)


# --------------------------------------------------------------------------- крупность


@dataclass(slots=True)
class Segment:
    """Кусок выходного таймлайна с постоянным размером окна кропа."""

    start: float
    end: float
    framing: str
    win_w: int
    win_h: int
    times: list[float] = field(default_factory=list)
    xs: list[int] = field(default_factory=list)
    ys: list[int] = field(default_factory=list)
    # Медианная высота лица НА ЭТОМ куске, пиксели исходника. Ради неё и выбран
    # размер окна, поэтому доля лица в логе обязана считаться от неё, а не от
    # медианы по всему ролику: куски и различаются тем, как далеко сидит человек.
    face_h: float = 0.0
    # Какую долю ВЫСОТЫ выходного кадра занимает картинка окна. 1.0 — окно 9:16
    # и заполняет кадр. Меньше — окно шире 9:16 (люди не поместились, см.
    # `plan_group`): оно вписано по ширине, сверху и снизу размытая копия.
    inset: float = 1.0

    @property
    def static_x(self) -> bool:
        return len(set(self.xs)) <= 1

    @property
    def static_y(self) -> bool:
        return len(set(self.ys)) <= 1

    def face_share(self, face_h: float) -> float:
        """Доля лица по высоте кадра при этом окне — то самое число из DoD."""
        return face_h / self.win_h if self.win_h else 0.0


def _close_windows(a: Segment, b: Segment, tolerance: float) -> bool:
    """Различима ли смена окна на глаз. Сравнение относительное, а не побитовое."""
    dh = abs(a.win_h - b.win_h) / max(1, a.win_h, b.win_h)
    dw = abs(a.win_w - b.win_w) / max(1, a.win_w, b.win_w)
    return max(dh, dw) <= tolerance


def _merge_segments(
    segments: Sequence[Segment], tolerance: float = FRAMING_MERGE_TOLERANCE
) -> list[Segment]:
    """Соседние куски с практически одинаковым окном — один кусок.

    Побитового равенства мало: на 4K-входе кламп `max_scale` сводит wide и tight
    почти в одно окно (1214x2158 против 1204x2140), и граф ради 0.8 % разницы
    уходил в split/trim/concat — тот самый путь, который до правки падал на SAR.
    Из двух окон оставляем БОЛЬШЕЕ: ошибиться в сторону более широкого кадра
    безопаснее, срезанное лицо не лечится ничем.
    """
    out: list[Segment] = []
    for seg in segments:
        if out and _close_windows(out[-1], seg, tolerance):
            out[-1].end = seg.end
            if seg.win_h > out[-1].win_h:
                out[-1].win_w, out[-1].win_h = seg.win_w, seg.win_h
            # Из двух лиц берём крупное: доля лица в логе должна показывать худший
            # случай на куске, а не тот, что оказался первым.
            out[-1].face_h = max(out[-1].face_h, seg.face_h)
        else:
            out.append(seg)
    return out


def plan_segments(
    track: Track,
    spans: Sequence[Span],
    *,
    info: MediaInfo,
    out_w: int,
    out_h: int,
    preset: Preset,
    smooth_seconds: float = 1.2,
    sample_fps: float = 6.0,
    deadzone_ratio: float = 0.012,
    follow: bool = True,
    widest: bool = False,
) -> list[Segment]:
    """Трек + крупность по кускам → готовые прямоугольники кропа.

    `widest=True` — укрупнения выключены (`framing.no_punch`): окно всегда
    наибольшее, какое влезает в кадр, доля лица на его размер не влияет.

    Сглаживается ПРЯМОУГОЛЬНИК, а не позиция лица, и сглаживается внутри куска:
    на резе крупность обязана меняться мгновенно, размазанная по секунде смена
    читается как самопроизвольный зум, то есть ровно как дефект из AUDIT §8.2.

    `seg.times`, `seg.xs`, `seg.ys` — по одному значению на КАДР куска, а не на
    пробу трекера: см. «Про шаг окна» в шапке модуля.

    `follow=False` — слежение за головой выключено: окно на каждом плане стоит
    там, где голова была чаще всего (медиана проб плана), и не едет за ней.
    Размер окна и смена крупности на резах остаются: выключается только ход.
    """
    crop = preset.crop
    lo, hi = window_bounds(info.width, info.height, out_w, out_h, crop.max_scale)
    if widest:
        lo = hi
    ratios = {"wide": crop.face_height_ratio, "tight": crop.tight_face_height_ratio}

    # По горизонтали запасной ряд осмысленный — центр масс движения, а при полной
    # статике центр кадра. По вертикали запасного ряда нет: у движения нет линии
    # глаз, поэтому при полном отсутствии лиц окно центрируется явно (`place_at`),
    # а дефолты `eyes`/`heads` в геометрии не участвуют вовсе.
    no_faces = not any(f is not None for f in track.faces)
    cx = fill_gaps(
        [f.x if f is not None else m for f, m in zip(track.faces, track.motion_x)],
        info.width / 2,
    )
    eyes = fill_gaps([f.eyes if f is not None else None for f in track.faces], 0.0)
    heads = fill_gaps([f.head_top if f is not None else None for f in track.faces], 0.0)

    all_face_h = track.face_height()
    all_eye_to_head = track.eye_to_head()
    window = max(3, int(round(smooth_seconds * sample_fps)) | 1)
    # Сетка кадров — частота самого файла, дробная как есть (29.97): команды
    # привязаны ко времени, и округлённая частота через полминуты разошлась бы
    # с кадрами на целый кадр.
    fps = info.fps if info.fps and info.fps > 0 else 30.0
    blend = max(1, int(round(fps / max(0.5, sample_fps)))) | 1

    def place_at(i: int, seg: Segment) -> tuple[float, float]:
        """Окно для одной пробы: по лицу, а когда лиц нет — по центру кадра.

        Раньше «нет лиц» выражалось запасными рядами eyes=0.36·H и head_top=0.05·H,
        то есть лицом во весь кадр. Правило макушки в `place_window` на таком ряде
        выигрывало и тащило окно ВВЕРХ: на 1080x2340 оно вставало на y=21 при
        центре 210, и низ кадра просто терялся — при том, что и комментарий, и
        строка лога обещали центр.
        """
        if no_faces:
            x = cx[i] - seg.win_w / 2
            return (
                _clamp(x, 0, info.width - seg.win_w),
                max(0.0, (info.height - seg.win_h) / 2),
            )
        return place_window(
            cx[i], eyes[i], heads[i],
            win_w=seg.win_w, win_h=seg.win_h,
            frame_w=info.width, frame_h=info.height, crop=crop,
        )

    def samples_in(start: float, end: float) -> list[int]:
        idx = [i for i, t in enumerate(track.times) if start - 1e-6 <= t < end - 1e-6]
        if not idx and track.times:
            # Кусок короче шага семплирования — берём ближайшую пробу.
            idx = [min(range(len(track.times)), key=lambda i: abs(track.times[i] - start))]
        return idx

    segments: list[Segment] = []
    for start, end, framing in spans:
        idx = samples_in(start, end)
        face_h = track.face_height(idx[0], idx[-1] + 1) if idx else 0.0
        eye_to_head = track.eye_to_head(idx[0], idx[-1] + 1) if idx else 0.0
        win_h = window_height(
            face_h or all_face_h,
            eye_to_head or all_eye_to_head,
            ratio=ratios.get(framing, crop.face_height_ratio),
            crop=crop,
            lo=lo,
            hi=hi,
        )
        win_h_px = min(_even(win_h), _even(info.height))
        win_w_px = min(_even(win_h_px * out_w / out_h), _even(info.width))
        # Ширина упёрлась в кадр — соотношение держим высотой: выход всё равно
        # масштабируется в 9:16, и растянутое лицо заметнее срезанного низа.
        win_h_px = min(win_h_px, _even(win_w_px * out_h / out_w))
        segments.append(
            Segment(
                start=start, end=end, framing=framing,
                win_w=win_w_px, win_h=win_h_px, face_h=face_h or all_face_h,
            )
        )

    segments = _merge_segments(segments)
    covered = segments[-1].end - segments[0].start if segments else 0.0
    # n кусков занимают n−1 интервалов между сменами — отсюда «+1», см. комментарий
    # к MIN_SECONDS_PER_FRAMING. Без него потолок бил по плану самого режиссёра на
    # роликах 10-20 с.
    allowed = max(MIN_FRAMING_SEGMENTS, int(covered / MIN_SECONDS_PER_FRAMING) + 1)
    if len(segments) > allowed:
        log.warning(
            "крупность меняется %d раз на %.0f с (потолок %d) — свожу к одному окну",
            len(segments), covered, allowed,
        )
        widest = max(segments, key=lambda s: s.win_h)
        segments = [
            Segment(
                0.0, segments[-1].end, widest.framing, widest.win_w, widest.win_h,
                face_h=all_face_h,
            )
        ]

    for seg in segments:
        idx = samples_in(seg.start, seg.end)
        if not idx:
            # Проб нет вообще (пустой трек): ни лица, ни движения. Ставим окно по
            # центру кадра. Прежде здесь стояли числа 0.4 и 0.15 вместо геометрии
            # пресета — но брать её тут не из чего, лица нет.
            x, y = (info.width - seg.win_w) / 2, (info.height - seg.win_h) / 2
            seg.times = [seg.start]
            seg.xs = clamp_window([x], seg.win_w, info.width)
            seg.ys = clamp_window([y], seg.win_h, info.height)
            continue

        # Кусок делится на планы по склейкам самого файла, и каждый план
        # сглаживается сам по себе: на склейке окно встаёт на новое место с
        # первого же кадра, а не едет к нему секунду (см. CUT_MIN_DIFF).
        at = frame_times(seg.start, seg.end, fps)
        half = 0.5 / fps
        inner = [c for c in track.cuts if seg.start + half < c < seg.end - half]
        # Края куска открыты: каждый его кадр обязан попасть ровно в один план.
        bounds = [-math.inf, *inner, math.inf]
        path_x: list[float] = []
        path_y: list[float] = []
        for lo_t, hi_t in zip(bounds, bounds[1:]):
            shot_at = [t for t in at if lo_t - half <= t < hi_t - half]
            if not shot_at:
                continue
            shot = [i for i in idx if lo_t - half <= track.times[i] < hi_t - half]
            if not shot:
                # План короче шага проб: ближайшая проба, пусть и соседнего плана.
                mid = (shot_at[0] + shot_at[-1]) / 2
                shot = [min(idx, key=lambda i: abs(track.times[i] - mid))]
            raw = [place_at(i, seg) for i in shot]
            sampled = [track.times[i] for i in shot]
            for axis, size, path in ((0, seg.win_w, path_x), (1, seg.win_h, path_y)):
                if not follow:
                    # Медиана, а не среднее: человек, на секунду наклонившийся
                    # за чашкой, не должен сдвинуть кадр на весь план.
                    still = median(p[axis] for p in raw)
                    path += [still] * len(shot_at)
                    continue
                steady = apply_deadzone(
                    moving_average(median_filter([p[axis] for p in raw], BLIP_SAMPLES), window),
                    size * deadzone_ratio,
                )
                path += frame_path(sampled, steady, shot_at, blend=blend)
        seg.xs = clamp_window(path_x, seg.win_w, info.width)
        seg.ys = clamp_window(path_y, seg.win_h, info.height)
        seg.times = at
        seg.times[0] = seg.start  # первая команда — ровно на резе, не позже него
    return segments


def _trimmed(values: Sequence[float], q: float) -> float:
    """Квантиль ряда без интерполяции: край без единичных выбросов детектора."""
    ordered = sorted(values)
    return ordered[int(_clamp(round(q * (len(ordered) - 1)), 0, len(ordered) - 1))]


def plan_group(
    track: Track, *, info: MediaInfo, out_w: int, out_h: int, preset: Preset
) -> Segment:
    """Кадр на двоих → одно НЕПОДВИЖНОЕ окно на весь ролик, в котором все люди.

    Окно наибольшее из возможных: укрупнений в таком кадре нет вовсе, ни по
    доле лица, ни по крупности из листа. Вертикальный исходник поэтому выходит
    целиком, «как снято».

    Горизонтальный: берётся полоса, в которой лежат все найденные лица с полями
    (`GROUP_SIDE_MARGIN`). Уложилась в 9:16-окно — окно ставится по её центру.
    Не уложилась — человека не режем: окно берётся шириной в эту полосу (шире
    9:16) и вписывается в выходной кадр по ширине, а сверху и снизу ложится
    размытая копия (`Segment.inset`, ветка `build_crop_filter`).

    Края полосы — 2-й и 98-й процентили по пробам: одиночный ложный бокс у края
    кадра не должен растянуть окно на весь ролик.
    """
    crop = preset.crop
    base_w, base_h = crop_size(info.width, info.height, out_w / out_h)
    faces = [d for group in track.people for d in group]
    faces += [f for f in track.faces if f is not None]
    seg = Segment(
        0.0, info.duration, "wide", base_w, base_h, [0.0], [0], [0],
        face_h=track.face_height(),
    )
    if not faces:
        seg.xs = clamp_window([(info.width - base_w) / 2], base_w, info.width)
        seg.ys = clamp_window([(info.height - base_h) / 2], base_h, info.height)
        return seg

    side = 0.5 + GROUP_SIDE_MARGIN
    left = max(0.0, _trimmed([d.x - side * d.w for d in faces], 0.02))
    right = min(float(info.width), _trimmed([d.x + side * d.w for d in faces], 0.98))
    need = max(0.0, right - left)
    if base_w < info.width and need > base_w * (1.0 + GROUP_FIT_SLACK):
        win_w = _even(min(info.width, need))
        if win_w >= FIT_WHOLE_FRAME * info.width:
            win_w = _even(info.width)
        seg.win_w = win_w
        seg.inset = min(1.0, _even(out_w * seg.win_h / win_w) / out_h)
    seg.xs = clamp_window([(left + right) / 2 - seg.win_w / 2], seg.win_w, info.width)

    # По вертикали выбор есть только у кадра уже 9:16: головы — в окно, макушка
    # с запасом пресета важнее середины.
    top = _trimmed([d.head_top for d in faces], 0.02)
    bottom = _trimmed([d.y + d.h / 2 for d in faces], 0.98)
    y = min((top + bottom) / 2 - seg.win_h / 2, top - crop.headroom_ratio * seg.win_h)
    seg.ys = clamp_window([y], seg.win_h, info.height)
    return seg


# --------------------------------------------------------------------------- трек как данные


def window_at(seg: Segment, t: float, *, frame_w: int, frame_h: int) -> tuple[int, int, int, int]:
    """Окно кропа на момент `t` внутри куска: (x, y, w, h) в пикселях исходника.

    Повторяет то, что реально сделает ffmpeg, а не то, что задумано. Отсюда две
    неочевидности:

    1. Окно во весь кадр — это ОТСУТСТВИЕ фильтра `crop` (`build_crop_filter`
       возвращает пустую строку), то есть окно (0, 0, кадр). Взять `seg.xs[0]`
       было бы неверно: там лежит зажатая клампом позиция, которой в графе нет.
    2. `sendcmd` — ступенька, а не интерполяция: значение держится от своей
       команды до следующей. Поэтому здесь поиск последней команды до `t`, а не
       линейное смешивание соседних. Команды стоят на каждом кадре
       (`plan_segments`), так что ступенька длиной в кадр — это и есть движение.
    """
    if seg.win_w >= frame_w and seg.win_h >= frame_h:
        return 0, 0, frame_w, frame_h
    if not seg.times:
        return seg.xs[0], seg.ys[0], seg.win_w, seg.win_h
    i = max(0, bisect_right(seg.times, t + 1e-9) - 1)
    return seg.xs[i], seg.ys[i], seg.win_w, seg.win_h


def project_people(track: Track, seg: Segment, *, info: MediaInfo) -> list[PersonBox]:
    """Лица всех людей кадра на двоих → доли выходного кадра, по пробам.

    Тот же пересчёт, что у точки трека (`project_track`), но без заполнения
    пропусков и сглаживания: это не путь, а места, занятые лицами. Окно у кадра
    на двоих одно на весь ролик (`plan_group`), поэтому сегмент один.
    """
    out: list[PersonBox] = []
    for t, people in zip(track.times, track.people):
        if len(people) < 2:
            continue
        wx, wy, ww, wh = window_at(seg, t, frame_w=info.width, frame_h=info.height)
        for face in people:
            out.append(
                PersonBox(
                    t=round(t, 3),
                    cx=round(_clamp((face.x - wx) / ww, -1.0, 2.0), 4),
                    cy=round(_clamp(0.5 + ((face.y - wy) / wh - 0.5) * seg.inset, -1.0, 2.0), 4),
                    h=round(_clamp(face.h / wh * seg.inset, 0.0, 4.0), 4),
                )
            )
    return out


def project_track(
    track: Track,
    segments: Sequence[Segment],
    *,
    info: MediaInfo,
    fps: int,
    duration: float | None = None,
    min_cutoff: float = 1.0,
    beta: float = 0.007,
) -> FaceTrack:
    """Трек в пикселях исходника → нормализованный трек выходного кадра (М1).

    Порядок обязателен и он ровно такой, как в MOTION_PLAN: сначала заполняются
    пропуски детекции, потом ряд пересчитывается на кадровую сетку, и только
    после этого сглаживается. Сглаживать до пересчёта нельзя — one euro ведёт
    срез от частоты, а у проб она в пять раз ниже кадровой.

    Про резы отдельно: их здесь нет и быть не должно. `autocrop` читает уже
    нарезанное видео, поэтому `track.times` с самого начала лежат в выходном
    времени — та самая ловушка «применить трек до резов» закрыта не кодом, а
    местом вызова.

    Пустой результат (лиц не нашли вовсе) — законный: возвращается трек без
    точек, а не выдуманный центр кадра.
    """
    if not track.times or not segments:
        return FaceTrack(fps=fps, detector=track.detector, analyzed=track.analyzed)
    if not any(f is not None for f in track.faces):
        log.info("трек не сохранён: лиц не найдено ни в одной пробе")
        return FaceTrack(fps=fps, detector=track.detector, analyzed=track.analyzed)

    def segment_at(t: float) -> Segment:
        for seg in segments:
            if seg.start - 1e-6 <= t < seg.end - 1e-6:
                return seg
        return segments[-1] if t >= segments[-1].start else segments[0]

    # --- 1. пробы в нормализованные координаты выходного кадра
    cx: list[float | None] = []
    cy: list[float | None] = []
    fh: list[float | None] = []
    conf: list[float] = []
    for t, face in zip(track.times, track.faces):
        if face is None:
            cx.append(None)
            cy.append(None)
            fh.append(None)
            conf.append(MISSING_CONF)
            continue
        seg = segment_at(t)
        wx, wy, ww, wh = window_at(seg, t, frame_w=info.width, frame_h=info.height)
        cx.append((face.x - wx) / ww)
        # Окно, вписанное по ширине (`Segment.inset`), занимает только среднюю
        # полосу выходного кадра: лицо в нём стоит ближе к середине и мельче.
        cy.append(0.5 + ((face.y - wy) / wh - 0.5) * seg.inset)
        fh.append(face.h / wh * seg.inset)
        conf.append(_clamp(face.score, 0.0, 1.0))

    # --- 2. пропуски: внутри разрыва линейно, по краям удержанием
    cx_f, cy_f, fh_f = fill_track_gaps(cx), fill_track_gaps(cy), fill_track_gaps(fh)

    # --- 3. на кадровую сетку выходного ролика
    total = duration if duration is not None else info.duration
    frames = max(1, int(round(total * fps)))
    at = [i / fps for i in range(frames)]
    cx_r = resample(track.times, cx_f, at)
    cy_r = resample(track.times, cy_f, at)
    fh_r = resample(track.times, fh_f, at)
    conf_r = resample(track.times, conf, at)

    # --- 4. сглаживание. Только геометрия: уверенность не сигнал положения, и
    # размазывать провал в дырке значит прятать его от предохранителей М2.
    # `scale` обязателен: `beta` умножается на скорость, поэтому в долях кадра
    # стартовое 0.007 не работает вовсе — см. REF_WIDTH в src/core/track.py.
    euro = {"fps": fps, "min_cutoff": min_cutoff, "beta": beta}
    cx_s = smooth(cx_r, scale=REF_WIDTH, **euro)
    cy_s = smooth(cy_r, scale=REF_HEIGHT, **euro)
    fh_s = smooth(fh_r, scale=REF_HEIGHT, **euro)

    points = [
        TrackPoint(
            f=i,
            cx=_clamp(cx_s[i], -1.0, 2.0),
            cy=_clamp(cy_s[i], -1.0, 2.0),
            h=_clamp(fh_s[i], 0.0, 4.0),
            conf=_clamp(conf_r[i], 0.0, 1.0),
        )
        for i in range(frames)
    ]
    weak = sum(1 for p in points if p.conf < 0.5)
    log.info(
        "трек лица: %d точек при %d fps, слабых (conf<0.5) %d (%.0f %%), детектор=%s на %dx%d",
        len(points), fps, weak, 100 * weak / max(1, len(points)),
        track.detector, track.analyzed[0], track.analyzed[1],
    )
    return FaceTrack(
        fps=fps, points=points, detector=track.detector, analyzed=track.analyzed
    )


# --------------------------------------------------------------------------- ffmpeg


# Хвост последней команды: дальше конца любого ролика.
SENDCMD_TAIL = 86400.0


def build_sendcmd(
    times: Sequence[float],
    xs: Sequence[int],
    ys: Sequence[int],
    *,
    target: str = "crop",
    static_x: bool = False,
    static_y: bool = False,
) -> str:
    """Скрипт для sendcmd: перестановка окна кропа по времени.

    Адрес команды — имя экземпляра фильтра (`crop@c0`), потому что кусков разной
    крупности несколько и каждый живёт в своей ветке графа.

    Время команды округляется ВНИЗ до миллисекунды. Команда срабатывает на
    первом кадре, чьё время не раньше её начала, а команды теперь покадровые:
    округление к ближайшему ставило бы каждую третью позже её кадра (2/30 с →
    «0.067»), и окно на этих кадрах отставало бы на шаг.

    Интервал команды тянется до начала СЛЕДУЮЩЕЙ команды (у последней — до
    конца ролика), а не на один кадр: `sendcmd` шлёт команду на первом кадре
    ВНУТРИ интервала. Кадры для масок и замеров отбираются `select` до кропа
    (`lazy.LazyVideo.inputs`), и команда в один кадр, чей кадр в отбор не
    попал, не срабатывала вовсе: маска сцены считалась по прежнему окну, на
    74×71 px в стороне от видео, — белый силуэт рядом с человеком и дыры в нём
    на смене фона (ролик Кирилла 11.12.2026). При проходе подряд разницы нет.
    """

    def stamp(t: float) -> str:
        return f"{math.floor(max(0.0, t) * 1000 + 1e-6) / 1000:.3f}"

    starts: list[int] = []
    prev: tuple[int, int] | None = None
    for i in range(len(times)):
        pair = (xs[i], ys[i])
        if pair != prev:
            starts.append(i)
        prev = pair
    lines: list[str] = []
    for k, i in enumerate(starts):
        t = times[i]
        end = times[starts[k + 1]] if k + 1 < len(starts) else max(t, times[-1]) + SENDCMD_TAIL
        cmds = []
        if not static_x:
            cmds.append(f"{target} x {xs[i]}")
        if not static_y:
            cmds.append(f"{target} y {ys[i]}")
        if cmds:
            lines.append(f"{stamp(t)}-{stamp(end)} " + ", ".join(cmds) + ";")
        prev = pair
    return "\n".join(lines) + ("\n" if lines else "")


def grade_filter(grade: Grade) -> str:
    """`preset.grade` → кусок цепочки ffmpeg. Пустая строка — цветокор выключен.

    Телефонное видео приходит тёмным и плоским; `eq` вытягивает его ровно
    настолько, чтобы этого не было видно. Насыщенность выше 1.2 на лицах уходит в
    красноту — потолок держит пресет, а не код, но молчать про его нарушение
    нельзя: краснота на коже с одного кадра не читается, а на ролике целиком уже
    поздно.

    Виньетка — тот же случай, и она НЕ входит в «этого не видно»: замеренный по
    серой карте профиль (см. VIGNETTE_VISIBLE) показывает, что на значении из
    пресета glass верх и низ 9:16-кадра гаснут до 45 % от центра. Решение
    художественное, поэтому код его не меняет, но и молчать про него не должен.
    """
    if not grade.enabled:
        return ""
    if grade.saturation > SATURATION_RED_SKIN:
        log.warning(
            "цветокор: saturation=%.2f выше %.2f — на лицах это уходит в красноту",
            grade.saturation, SATURATION_RED_SKIN,
        )
    if grade.vignette > VIGNETTE_VISIBLE:
        log.warning(
            "цветокор: vignette=%.2f выше %.2f — это уже видимая рамка, а не «лёгкий "
            "цветокор»: на 9:16 верх и низ кадра гаснут примерно до половины яркости "
            "центра, вместе с макушкой и полосой субтитров",
            grade.vignette, VIGNETTE_VISIBLE,
        )
    parts: list[str] = []
    if (grade.contrast, grade.saturation, grade.gamma) != (1.0, 1.0, 1.0):
        parts.append(
            f"eq=contrast={grade.contrast:.4g}"
            f":saturation={grade.saturation:.4g}"
            f":gamma={grade.gamma:.4g}"
        )
    if grade.vignette > 0:
        # angle у ffmpeg в радианах, дефолт PI/5 ≈ 0.628 — то же, что в пресете.
        parts.append(f"vignette=angle={grade.vignette:.4g}")
    return ",".join(parts)


def _escape_path(path: Path) -> str:
    return str(path).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")


def build_crop_filter(
    segments: Sequence[Segment],
    *,
    frame_w: int,
    frame_h: int,
    out_w: int,
    out_h: int,
    grade: str = "",
    cmd_file: Path | None = None,
    source: str = "[0:v]",
) -> str:
    """filter_complex: своя крупность на каждом куске, склейка, цветокор.

    `source` — откуда брать кадры: вход целиком или метка графа реза, когда
    нарезка отложена и режется здесь же (`DeferredCut.graph`).

    Размер окна `crop` менять на ходу нельзя: `sendcmd` с командами `w`/`h`
    подвешивает ffmpeg 6.1 намертво (проверено на 6.1.1). Поэтому каждый кусок —
    отдельная ветка графа с собственным фильтром постоянного размера, а `trim`
    режет их по выходному времени встык. Границы непрерывны, а `trim` не включает
    свой конец, значит каждый кадр попадает ровно в одну ветку: ни дублей, ни
    потерь, и звук не съезжает относительно картинки.

    Цветокор — на меньшем растре: окно меньше выхода красится в своей ветке до
    растяжки, иначе — один раз после склейки. Он одинаковый для всего ролика, а
    `eq` с виньеткой на каждом кадре 1080×1920 стоят денег.

    `setsar=1` стоит В КАЖДОЙ ветке, а не только в хвосте. Окна разной крупности
    округляются до чётных пикселей и потому не идеально 9:16; `scale` доводит
    пропорцию не размером, а SAR, и ветки приходят в `concat` с разным SAR
    (1:1 против 4384:4383). `concat` такое не склеивает, а падает: «Input link
    parameters do not match» — то есть ровно смена крупности, ради которой ветки
    и заведены, роняла весь этап.
    """
    parts: list[str] = []
    head = source
    if cmd_file is not None:
        head += f"sendcmd=f='{_escape_path(cmd_file)}',"

    def crop_of(i: int, seg: Segment) -> str:
        if seg.win_w >= frame_w and seg.win_h >= frame_h:
            return ""  # окно во весь кадр — резать нечего
        # `exact=1`: без него `crop` округляет x и y вниз до чётного (шаг цветности
        # yuv420p), и медленный проезд шёл бы по два пикселя через кадр.
        return (
            f"crop@c{i}=w={seg.win_w}:h={seg.win_h}:x={seg.xs[0]}:y={seg.ys[0]}:exact=1,"
        )

    scale = f"scale={out_w}:{out_h}:flags=lanczos,setsar=1"

    def fitted(i: int, seg: Segment, head: str, tail: str) -> list[str]:
        """Окно шире 9:16: вписать по ширине, сверху и снизу — размытая копия.

        Фон — та же картинка, растянутая на весь кадр и размытая на растре в
        `FIT_BLUR_SHRINK` раз меньше выхода: размытие полного 1080×1920 стоило
        бы дороже всего остального кропа, а разницы на мыле не видно.
        """
        fg_h = _even(out_h * seg.inset)
        bw, bh = _even(out_w / FIT_BLUR_SHRINK), _even(out_h / FIT_BLUR_SHRINK)
        return [
            f"{head}split=2[ff{i}][fb{i}]",
            f"[fb{i}]scale={bw}:{bh}:force_original_aspect_ratio=increase:flags=bilinear,"
            f"crop={bw}:{bh},gblur=sigma={FIT_BLUR_SIGMA},eq=brightness={FIT_BLUR_DIM},"
            f"scale={out_w}:{out_h}:flags=bilinear[fbg{i}]",
            f"[ff{i}]scale={out_w}:{fg_h}:flags=lanczos[ffg{i}]",
            f"[fbg{i}][ffg{i}]overlay=0:{(out_h - fg_h) // 2},setsar=1{tail}",
        ]

    # Цветокор — на меньшем из двух растров. Окно меньше выхода (720p-исходник,
    # крупный план) растягивается до 1080×1920, и `eq` с виньеткой на
    # растянутом кадре стоили больше половины прохода: замер 03.12.2026 на
    # сервере, окно 224×398 → 1080×1920, 58 с — 122 с против 52 с с цветокором
    # до растяжки. Тогда он стоит в каждой ветке до `scale` (каждый кадр всё
    # равно проходит ровно одну ветку); окна не меньше выхода — как раньше,
    # один раз после склейки.
    upscaled = bool(grade) and any(seg.win_w * seg.win_h < out_w * out_h for seg in segments)
    graded = f"{grade}," if upscaled else ""
    def branch(i: int, seg: Segment, head: str, tail: str) -> list[str]:
        if seg.inset < 1.0:
            return fitted(i, seg, f"{head}{crop_of(i, seg)}{graded}", tail)
        return [f"{head}{crop_of(i, seg)}{graded}{scale}{tail}"]

    if len(segments) == 1:
        parts += branch(0, segments[0], head, "[vcat]")
    else:
        n = len(segments)
        parts.append(head + f"split={n}" + "".join(f"[b{i}]" for i in range(n)))
        for i, seg in enumerate(segments):
            rng = f"trim=start={seg.start:.4f}"
            if i < n - 1:  # у последнего конец не ставим: хвост дороже точности
                rng += f":end={seg.end:.4f}"
            parts += branch(i, seg, f"[b{i}]{rng},setpts=PTS-STARTPTS,", f"[s{i}]")
        parts.append("".join(f"[s{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[vcat]")

    tail = f"{grade}," if grade and not upscaled else ""
    parts.append(f"[vcat]{tail}setsar=1[vout]")
    return ";".join(parts)


# --------------------------------------------------------------------------- вход


def warn_missing_inputs(
    preset: Preset | str | None, framing: Sequence[Span] | None, cfg: Settings
) -> None:
    """Молчаливая деградация Ф3 и Ф6 — в лог, а не в тишину.

    Оба входа необязательные, и обе подстановки по умолчанию тихо отменяют целую
    фазу: без `preset` цветокор берётся из `cfg.default_preset`, а не из пресета
    задачи (а пресеты различаются именно цветокором — glass даёт виньетку, bold
    нет), без `framing` весь ролик снимается одной крупностью. Все три вызова в
    пайплайне (`process_video`, `process_from_edl`, `rerender_job`) оба входа
    передают, поэтому сработать это предупреждение должно только на ручном прогоне
    (`python -m src.pipeline.crop`) или на новом вызове, который снова их потерял.
    """
    if preset is None:
        log.warning(
            "автокроп: пресет не передан — беру %s из конфига. Цветокор задачи (Ф3) "
            "при этом теряется: пресеты различаются именно им",
            cfg.default_preset,
        )
    if framing is None:
        log.warning(
            "автокроп: крупность не передана — весь ролик снимается одной, Ф6 "
            "выключена. Ожидается framing=framing_spans(edl, applied_cuts=...)"
        )


# Полосы по краям кадра — запись экрана, леттербокс, видео в рамке. Ряд или
# столбец считается полосой, если на всех пробах он почти чёрный: ярче
# BAR_LUMA не бывает ни одного пикселя. Настоящая полоса в пробе (серый, полный
# диапазон) — 0–1 (запись экрана 11.12.2026); ровный тёмно-серый фон — уже
# картинка: стена тёмной комнаты, фон фикстуры тестов 0x101418 (= 20), ночное
# небо (≈ 30). Обрезается только заметное: от BAR_MIN доли стороны.
BAR_LUMA = 10
BAR_MIN = 0.04
BAR_SAMPLES = 12


def bars_from_frames(frames: np.ndarray) -> tuple[int, int, int, int] | None:
    """Прямоугольник картинки без полос по пробам кадра (N, H, W, серые) или
    None — полос нет. Координаты — в растре проб."""
    if frames.ndim != 3 or frames.shape[0] == 0:
        return None
    peak = frames.max(axis=0)
    rows = np.where(peak.max(axis=1) > BAR_LUMA)[0]
    cols = np.where(peak.max(axis=0) > BAR_LUMA)[0]
    if rows.size == 0 or cols.size == 0:
        return None  # чёрный ролик целиком — резать нечего
    h, w = peak.shape
    y0, y1, x0, x1 = int(rows[0]), int(rows[-1]) + 1, int(cols[0]), int(cols[-1]) + 1
    if (h - (y1 - y0)) < h * BAR_MIN and (w - (x1 - x0)) < w * BAR_MIN:
        return None
    if (y1 - y0) < h * 0.3 or (x1 - x0) < w * 0.3:
        return None  # «картинка» с полоску — скорее тёмный ролик, чем рамка
    return x0, y0, x1 - x0, y1 - y0


def find_bars(path: str | Path, info: MediaInfo) -> tuple[int, int, int, int] | None:
    """Чёрные полосы исходника: `(x, y, w, h)` картинки в пикселях кадра или
    None. Пробы — BAR_SAMPLES кадров по всему ролику, вдвое уменьшенные."""
    if info.width <= 0 or info.height <= 0 or info.duration <= 0:
        return None
    sw, sh = max(2, info.width // 2), max(2, info.height // 2)
    rate = BAR_SAMPLES / max(0.5, info.duration)
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", str(path), "-an",
           "-vf", f"fps={rate:.6f},scale={sw}:{sh}:flags=area,format=gray",
           "-frames:v", str(BAR_SAMPLES), "-f", "rawvideo", "-"]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=600).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("полосы не искали: %s", e)
        return None
    n = len(raw) // (sw * sh)
    if n == 0:
        return None
    box = bars_from_frames(np.frombuffer(raw[: n * sw * sh], np.uint8).reshape(n, sh, sw))
    if box is None:
        return None
    # Растр проб → кадр, с запасом в пиксель внутрь (край пробы размыт
    # уменьшением) и чётными сторонами — у цветности половинное разрешение.
    # Край без полосы остаётся краем кадра.
    x, y, w, h = box
    kx, ky = info.width / sw, info.height / sh
    x0 = 0 if x == 0 else (min(info.width - 2, int(math.ceil(x * kx)) + 1) + 1) // 2 * 2
    y0 = 0 if y == 0 else (min(info.height - 2, int(math.ceil(y * ky)) + 1) + 1) // 2 * 2
    x1 = info.width if x + w >= sw else max(x0 + 2, int(math.floor((x + w) * kx)) - 1) // 2 * 2
    y1 = info.height if y + h >= sh else max(y0 + 2, int(math.floor((y + h) * ky)) - 1) // 2 * 2
    return x0, y0, (x1 - x0) // 2 * 2, (y1 - y0) // 2 * 2


def autocrop(
    src: str | Path,
    dst: str | Path,
    *,
    info: MediaInfo | None = None,
    out_width: int | None = None,
    out_height: int | None = None,
    preset: Preset | str | None = None,
    framing: Sequence[Span] | None = None,
    smooth_seconds: float = 1.2,
    sample_fps: float | None = None,
    deadzone_ratio: float = 0.012,
    crf: int = 18,
    cfg: Settings | None = None,
    work_dir: str | Path | None = None,
    track_out: str | Path | None = None,
    lazy: bool = False,
) -> Path:
    """Горизонтальное (или любое) видео → вертикальное 9:16 с лицом в кадре.

    `lazy` — вызывающий умеет читать видео без файла (`pipeline/lazy.py`): при
    отложенной нарезке и включённом режиме вместо `dst` пишется его описание,
    а кадры снимет рендер. Возвращается тот же путь `dst`.

    `framing` — интервалы крупности в выходном времени, см. `framing_spans`.
    Не передали — весь ролик снимается одной крупностью `wide`.

    `track_out` — куда положить трек лица (М1). Трек считается здесь не потому,
    что это удобно, а потому, что только здесь известны окна кропа: без них
    координаты выходного кадра не посчитать. Не передали — трек не сохраняется,
    поведение как до М1.

    Оба необязательных входа — `preset` и `framing` — умеют деградировать молча, и
    это уже стоило продукту всей Ф6: вызовы в пайплайне их не передавали, поэтому
    крупность до кадра не доезжала, а цветокор брался из `cfg.default_preset`
    вместо пресета задачи (ломая §0.4 «сохранённый EDL + другой пресет = новое
    видео»). Проводка починена: оба входа передают все три вызова —
    `process_video` и `process_from_edl` в `pipeline/job.py`, `rerender_job` в
    `worker/tasks.py`, — и каждый из них закрыт тестом
    `test_*_sends_job_preset_to_crop` (tests/test_crop.py), который падает, если
    вызов снова уронит пресет. Необязательными входы остались ради ручного
    прогона; деградация по-прежнему не видна в кадре, поэтому о ней кричит
    `warn_missing_inputs`.
    """
    cfg = cfg or default_settings
    sample_fps = sample_fps or cfg.crop_sample_fps
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    # Нарезка отложена (`pipeline/cut.py`): в `src` только звук и пробы для
    # детектора, а картинку режем и кадрируем здесь одним проходом по исходнику.
    # Кадр, частота и длина тогда — нарезки, а не файла с пробами.
    deferred = load_deferred(src)
    if deferred is not None:
        info = replace(
            probe(src), width=deferred.width, height=deferred.height,
            fps=float(deferred.fps), duration=round(deferred.duration, 3),
        )
    info = info or probe(src)
    # Чёрные полосы (запись экрана, леттербокс): кадрируется картинка без них —
    # иначе полосы уезжали в ролик, а окно считало их частью кадра. Отложенная
    # нарезка (`deferred`) кадры уже сняла в своём растре — там полосы не ищем.
    bars = find_bars(src, info) if deferred is None else None
    if bars is not None:
        bx, by, bw, bh = bars
        log.info("автокроп: чёрные полосы — картинка %dx%d из %dx%d (x=%d, y=%d)",
                 bw, bh, info.width, info.height, bx, by)
        info = replace(info, width=bw, height=bh)
    out_w = out_width or cfg.render_width
    out_h = out_height or cfg.render_height
    warn_missing_inputs(preset, framing, cfg)
    if preset is None or isinstance(preset, str):
        preset = load_preset(preset or cfg.default_preset)
    grade = grade_filter(preset.grade)

    spans = normalize_spans(framing, info.duration)
    lo, hi = window_bounds(info.width, info.height, out_w, out_h, preset.crop.max_scale)
    base_w, base_h = crop_size(info.width, info.height, out_w / out_h)
    # Выбора нет, когда окно зажато клампом апскейла и при этом равно кадру: ни
    # сузить (запрещено), ни подвинуть (некуда). Тогда трек нужен только чтобы
    # честно записать в лог, что получилось, — хватит одной пробы в секунду.
    # Выключатель «без укрупнений вообще» (`FRAMING_NO_PUNCH=1`): окно всегда
    # наибольшее, крупность из листа не читается. Кадру 9:16 тогда тоже нечего
    # выбирать, сколько бы пикселей в нём ни было.
    steady = no_punch()
    frozen = (steady or hi - lo < 1.0) and base_w >= info.width and base_h >= info.height
    # Склейки нужны только окну, которое умеет двигаться: застывшему проход по
    # всем кадрам файла ничего не даст.
    track = track_attention(
        src, info=info, sample_fps=1.0 if frozen else sample_fps, find_scene_cuts=not frozen,
        deferred=deferred, region=bars,
    )
    # Двое в кадре — одно решение на весь ролик: окно вмещает всех и не меняется
    # ни на резах, ни по доле лица (`plan_group`). Дальше флаг едет в трек, и
    # камера с переходами рендера тоже перестают наезжать (`framing.as_shot`).
    group = track.is_group()

    if group:
        segments = [plan_group(track, info=info, out_w=out_w, out_h=out_h, preset=preset)]
        seg = segments[0]
        log.info(
            "кадр на двоих: окно %dx%d в (%d, %d) из кадра %dx%d, без укрупнений%s",
            seg.win_w, seg.win_h, seg.xs[0], seg.ys[0], info.width, info.height,
            "" if seg.inset >= 1.0 else
            f"; люди не влезли в 9:16 — вписано по ширине, картинка {seg.inset:.0%} "
            "высоты, сверху и снизу размытый фон",
        )
    elif frozen:
        segments = [Segment(0.0, info.duration, "wide", base_w, base_h, [0.0], [0], [0])]
    else:
        segments = plan_segments(
            track, [(0.0, info.duration, "wide")] if steady else spans,
            info=info, out_w=out_w, out_h=out_h, preset=preset,
            smooth_seconds=smooth_seconds, sample_fps=sample_fps,
            deadzone_ratio=deadzone_ratio,
            # Галочка «Слежение за головой» приходит настройкой ролика
            # (`options.job_settings`), а не аргументом: кроп зовут из трёх
            # сборок и из «Двух видео», и аргумент пришлось бы тянуть через все.
            follow=cfg.crop_follow,
            widest=steady,
        )

    work = Path(work_dir) if work_dir else dst.parent
    work.mkdir(parents=True, exist_ok=True)
    script = "".join(
        build_sendcmd(
            seg.times, seg.xs, seg.ys, target=f"crop@c{i}",
            static_x=seg.static_x or seg.win_w >= info.width,
            static_y=seg.static_y or seg.win_h >= info.height,
        )
        for i, seg in enumerate(segments)
    )
    cmd_file: Path | None = None
    if script.strip():
        cmd_file = work / f"{dst.stem}.crop.sendcmd"
        cmd_file.write_text(script, encoding="utf-8")

    vf = build_crop_filter(
        segments, frame_w=info.width, frame_h=info.height,
        out_w=out_w, out_h=out_h, grade=grade, cmd_file=cmd_file,
        source=("[0:v]" if deferred is None else "[vcut]")
        + (f"crop={bars[2]}:{bars[3]}:{bars[0]}:{bars[1]}," if bars else ""),
    )
    if track_out is not None:
        # Сетка трека — частота ГОТОВОГО ролика, а не этого файла: после кропа
        # видео доводится до неё (`pipeline/fps.py`), и трек с другой частотой
        # камера оставила бы без наездов (`camera.shoot`).
        out_fps = target_fps(info.fps, cfg)
        face_track = project_track(
            track, segments, info=info, fps=out_fps,
            min_cutoff=preset.crop.track_min_cutoff, beta=preset.crop.track_beta,
        )
        # Что кроп реально дал по крупности — камере рендера (`core/camera.py`).
        widest = max(seg.win_h for seg in segments)
        face_track.windows = [
            CropWindow(start=seg.start, end=seg.end, zoom=max(1.0, widest / seg.win_h))
            for seg in segments
            if seg.end > seg.start
        ]
        face_track.group = group
        if group:
            face_track.people = project_people(track, segments[0], info=info)
        Path(track_out).parent.mkdir(parents=True, exist_ok=True)
        Path(track_out).write_text(
            face_track.model_dump_json(indent=1), encoding="utf-8"
        )

    _log_framing(track, segments, preset.crop, info=info)
    log.info(
        "автокроп: кусков %d [%s] → %dx%d, цветокор=%s, детектор=%s, проб=%d",
        len(segments),
        " ".join(f"{s.framing} {s.win_w}x{s.win_h}" for s in segments),
        out_w, out_h, grade or "выкл", track.detector, len(track),
    )

    if deferred is not None and lazy and lazy_enabled() and target_fps(info.fps, cfg) == deferred.fps:
        # Частота уже выходная (иначе её доводит `fps.to_output_fps` — файлу).
        write_lazy(dst, LazyVideo(
            src=deferred.src, cut=deferred.graph(video="[vcut]"), crop=vf,
            fps=deferred.fps, width=out_w, height=out_h, frames=deferred.frames,
            audio=str(src),
        ))
        log.info("автокроп: файл не пишется — кадры снимет рендер (%d кадров)", deferred.frames)
        return dst
    lazy_path(dst).unlink(missing_ok=True)  # описание от прошлого вызова в ту же папку
    if deferred is None:
        args = ["-i", str(src), "-filter_complex", vf, "-map", "[vout]"]
        if info.has_audio:
            # Только первая дорожка: iPhone кладёт рядом вторую (`apac`,
            # пространственный звук), mp4 её копией не принимает — кроп падал.
            args += ["-map", "0:a:0?", "-c:a", "copy"]
    else:
        # Картинка — с исходника через граф реза, звук — готовый из нарезки.
        args = [
            "-i", deferred.src, "-i", str(src),
            "-filter_complex", f"{deferred.graph(video='[vcut]')};{vf}",
            "-map", "[vout]", "-map", "1:a:0?", "-c:a", "copy", "-r", str(deferred.fps),
        ]
    args += ["-c:v", "libx264", "-preset", INTERMEDIATE_PRESET, "-crf", str(crf), *STAGED_GOP,
             "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dst)]
    ffmpeg(args, timeout=7200)
    return dst


def _log_framing(
    track: Track, segments: Sequence[Segment], crop: Crop, *, info: MediaInfo
) -> None:
    """Что получилось по крупности — числом, а не на глаз.

    Отдельно про «не сделали хуже»: если исходник снят крупнее цели, доля лица
    останется выше коридора, и это не дефект кадрирования, а его физический
    предел. Такое обязано быть видно в логе, иначе разбор упрётся в «почему 47 %».

    Число печатается вместе с растром анализа: доля лица — свойство пары «кадр +
    растр», и без него её не с чем сравнивать (samples/README.md).
    """
    overall = track.face_height()
    if overall <= 0:
        # Две разные ветки, и раньше обе описывались одной строкой про центр кадра.
        # По горизонтали окно ведёт центр масс движения и запросто проходит сотню
        # пикселей мимо центра (замер: 507 → 655 при центре 656), по вертикали —
        # действительно центр кадра. Врать про это нельзя: разбор «почему кадр
        # уехал» начинается ровно с этой строки.
        xs = [x for seg in segments for x in seg.xs]
        spread = (max(xs) - min(xs)) if xs else 0
        if any(m is not None for m in track.motion_x):
            log.info(
                "кадрирование: лиц не найдено, по горизонтали окно ведёт центр масс "
                "движения (ход %d px), по вертикали — центр кадра", spread,
            )
        else:
            log.info("кадрирование: лиц и движения не найдено, окно по центру кадра")
        return
    for seg in segments:
        target = crop.tight_face_height_ratio if seg.framing == "tight" else crop.face_height_ratio
        face_h = seg.face_h or overall
        log.info(
            "кадрирование %.1f-%.1f с (%s): доля лица %.2f при цели %.2f, окно %dx%d "
            "(детектор %s на %dx%d)",
            seg.start, seg.end, seg.framing, seg.face_share(face_h), target,
            seg.win_w, seg.win_h, track.detector, track.analyzed[0], track.analyzed[1],
        )
    widest = max(segments, key=lambda s: s.face_share(s.face_h or overall))
    share = widest.face_share(widest.face_h or overall)
    if share > crop.face_height_ratio * 1.15:
        log.warning(
            "исходник %dx%d снят крупнее цели: доля лица %.2f вместо %.2f. Кроп умеет "
            "только сужать кадр, а кламп max_scale=%.2f запрещает добирать разницу "
            "апскейлом — крупность оставлена как снято",
            info.width, info.height, share, crop.face_height_ratio, crop.max_scale,
        )


if __name__ == "__main__":  # python -m src.pipeline.crop in.mp4 out.mp4
    import sys

    from src.core.logging import setup_logging

    setup_logging(default_settings.log_level)
    print(autocrop(sys.argv[1], sys.argv[2]))
