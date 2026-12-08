"""Место блока субтитров у говорящего: у груди, а первый блок — у головы.

Образцы, под которые владелец попросил подогнать монтаж 08.12.2026 («движение
субтитров иногда за человеком… надо 1в1»): блок стоит не в общей полосе у низа
кадра, а возле того, кто говорит, — на уровне груди и со сдвигом к нему по
горизонтали; первый блок ролика стоит наверху, у головы.

Главное здесь — спокойствие. 03.12.2026 тот же владелец жаловался, что
«субтитры постоянно меняют положение», поэтому место считается ОДИН раз на блок
(медиана лица за время блока) и внутри блока не меняется, а следующий блок
переезжает, только если говорящий сместился заметно (`settle`). Переезд — это
другое место следующего блока, а не движение: анимации между местами нет.

Модуль ничего не знает про EDL и рендер: лицо, домашний прямоугольник блока и
границы кадра на входе, прямоугольник на выходе. Решения принимает
`render_plan.build_plan` — он же проверяет, что блок не лёг на лицо.

Чьё лицо. Сейчас трек один (`crop.project_track`), и «говорящий» — тот, кого он
ведёт. Когда трекер научится вести нескольких, сюда достаточно подать трек
того, кто говорит в это время: `median_face` берёт любой `FaceTrack`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from statistics import median
from typing import Any

from src.core.geometry import Rect

# Центр блока уходит от центра кадра к лицу не дальше этой доли ширины кадра.
SEAT_MAX_SHIFT = 0.18
# Центр блока ниже подбородка на столько высот лица (образцы: 1.2–1.6).
SEAT_CHEST = 1.4
# Верх блока не ближе к подбородку, чем на столько высот лица: высокий блок из
# трёх строк иначе упёрся бы в бороду.
SEAT_CHIN_GAP = 0.35
# Следующий блок остаётся на прежнем месте, пока место не сместилось больше чем
# на эти доли ширины и высоты кадра.
SEAT_HOLD_X = 0.08
SEAT_HOLD_Y = 0.06
# Лицо должно быть уверенно видно хотя бы на такой доле кадров блока.
SEAT_MIN_SHARE = 0.5
# Блок без лица (трек моргнул) держит прежнее место, если начался не позже чем
# через столько секунд после блока, где лицо было. Дольше — человека в кадре
# нет, и блок возвращается вниз.
SEAT_KEEP_S = 3.0

# Первый блок ролика: его верх стоит на этой доле высоты кадра…
HOOK_TOP = 0.13
# …низ — не ближе к макушке, чем на столько высот лица…
HOOK_HEAD_GAP = 0.3
# …и только если лицо не в верхней трети кадра: иначе над головой места нет.
HOOK_FACE_MIN_Y = 1 / 3
# Макушка выше центра рамки лица на столько её высот (рамка детектора — лицо
# без волос). То же число, что `matte.HEAD_TOP`.
HEAD_TOP = 0.8
# Подбородок ниже центра рамки на столько её высот (`render_plan.FACE_GUARD_DOWN`).
CHIN = 0.5


def enabled() -> bool:
    """Выключатель без выкладки: `CAPTION_SEAT=0` в окружении воркера возвращает
    все блоки вниз по центру. Тему включает её поле `caption.follow_speaker`."""
    return os.environ.get("CAPTION_SEAT", "1").strip() != "0"


@dataclass(frozen=True, slots=True)
class Face:
    """Лицо говорящего за время блока, в пикселях кадра (медиана по кадрам)."""

    cx: float
    cy: float
    h: float

    @property
    def chin(self) -> float:
        return self.cy + CHIN * self.h

    @property
    def head_top(self) -> float:
        return self.cy - HEAD_TOP * self.h


@dataclass(frozen=True, slots=True)
class Seat:
    """Место у груди: центр блока по горизонтали, линия его центра по вертикали
    и потолок — выше него верх блока не поднимается (подбородок с зазором)."""

    x: float
    y: float
    ceiling: float


def median_face(
    track: Any,
    start: float,
    end: float,
    frame_size: tuple[int, int],
    *,
    min_conf: float,
    min_share: float = SEAT_MIN_SHARE,
) -> Face | None:
    """Лицо за время блока или `None`, если трек его уверенно не видит.

    Медиана, а не среднее: блок переживает склейку и кивок, и одна выпавшая
    точка не должна сдвигать место.
    """
    if track is None or not getattr(track, "fps", 0):
        return None
    width, height = frame_size
    first, last = round(start * track.fps), round(end * track.fps)
    points = [track.at(f) for f in range(first, last + 1)]
    seen = [p for p in points if p is not None and p.conf >= min_conf and p.h > 0]
    if not seen or len(seen) < min_share * len(points):
        return None
    return Face(
        cx=median(p.cx for p in seen) * width,
        cy=median(p.cy for p in seen) * height,
        h=median(p.h for p in seen) * height,
    )


def chest_seat(face: Face, frame_size: tuple[int, int]) -> Seat:
    """Место у груди этого лица: по горизонтали — к лицу, но не дальше
    `SEAT_MAX_SHIFT` от центра кадра."""
    width, _ = frame_size
    reach = SEAT_MAX_SHIFT * width
    x = min(width / 2 + reach, max(width / 2 - reach, face.cx))
    return Seat(
        x=x,
        y=face.chin + SEAT_CHEST * face.h,
        ceiling=face.chin + SEAT_CHIN_GAP * face.h,
    )


def settle(prev: Seat | None, new: Seat, frame_size: tuple[int, int]) -> Seat:
    """Прежнее место, пока говорящий не сместился заметно; иначе новое."""
    if prev is None:
        return new
    width, height = frame_size
    if abs(new.x - prev.x) > SEAT_HOLD_X * width or abs(new.y - prev.y) > SEAT_HOLD_Y * height:
        return new
    return prev


def _shifted(home: Rect, x: float, y: float, frame_size: tuple[int, int], safe_x: float) -> Rect:
    """Домашний прямоугольник, перенесённый левым верхним углом в (x, y).

    По горизонтали блок целиком остаётся в безопасной зоне; блок шире зоны
    стоит по центру, как стоял. Сдвиг — целое число пикселей: дробная часть
    координат остаётся домашней, и буквы растрируются так же, как внизу.
    """
    width, _ = frame_size
    room = width - 2 * safe_x - home.width
    if room <= 0:
        x = home.x
    else:
        x = min(safe_x + room, max(safe_x, x))
    return Rect(
        round(home.x + round(x - home.x), 3),
        round(home.y + round(y - home.y), 3),
        home.width,
        home.height,
    )


def seat_rect(seat: Seat, home: Rect, frame_size: tuple[int, int], safe_x: float) -> Rect:
    """Прямоугольник блока на месте у груди.

    Центр блока — на линии места, верх — не выше потолка (подбородок с
    зазором), а весь блок — не ниже своего домашнего места внизу кадра: на
    крупном плане грудь уже под кадром, и блок остаётся там, где стоял.
    """
    y = max(seat.y - home.height / 2, seat.ceiling)
    y = min(y, home.y)
    return _shifted(home, seat.x - home.width / 2, y, frame_size, safe_x)


def centered_rect(home: Rect, y: float, frame_size: tuple[int, int], safe_x: float) -> Rect:
    """Блок по центру кадра, центром на высоте `y` — место под вырезкой-вставкой.

    Ниже своего домашнего места блок не опускается, по горизонтали остаётся
    там, где стоял внизу.
    """
    return _shifted(home, home.x, min(y - home.height / 2, home.y), frame_size, safe_x)


def hook_rect(
    face: Face,
    seat: Seat,
    home: Rect,
    frame_size: tuple[int, int],
    safe_x: float,
    top: float,
) -> Rect | None:
    """Место первого блока наверху, у головы, или `None`, если его там нет.

    `top` — верхняя граница безопасной зоны. Блок встаёт на `HOOK_TOP`; если
    при этом он подходит к макушке ближе зазора — поднимается, пока есть куда.
    Не поместился или лицо в верхней трети кадра — отказ, блок играет у груди.
    """
    _, height = frame_size
    if face.cy < HOOK_FACE_MIN_Y * height:
        return None
    limit = face.head_top - HOOK_HEAD_GAP * face.h
    y = max(top, HOOK_TOP * height)
    if y + home.height > limit:
        y = limit - home.height
    if y < top:
        return None
    return _shifted(home, seat.x - home.width / 2, y, frame_size, safe_x)
