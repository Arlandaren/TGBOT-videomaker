"""Быстрый рендер без браузера: камера, переходы, субтитры и полоса — в ffmpeg.

Зачем. Remotion снимает каждый кадр скриншотом Chromium. Замер 2026-11-28 на
старом сервере (план 30 с, 900 кадров, 3 ядра): полный рендер — 142 с; тот же
план БЕЗ видео, одни надписи и графика на прозрачном фоне — 125 с; одни кадры
браузера без кодирования — 106 с с видео и 69 с без него. То есть дорог сам
кадр браузера, а не видео в нём и не графика: ускорить рендер, оставив браузер,
нельзя. Субтитры через libass на том же плане — 46 с, и большую часть из них
занимал кодек на пресете medium.

Как устроено. Три процесса цепочкой:

    ffmpeg (декод, yuv420p) → Python (камера, переходы, вспышка, полоса)
                            → ffmpeg (субтитры libass, звук, x264)

Движение кадра считается теми же формулами, что в браузере: камера —
`camera.state_at` (зеркало `Camera.ts`), переходы — `cut_at` (зеркало `cutAt`
из `render/src/visuals/motion.mjs`, константы сверяет тест). Субтитры —
`subs_ass` с кеглем и местом блока из плана.

Что браузер всё же снимает — на своих кадрах (см. `browser_work`): графику,
вставки b-roll и сложные блоки субтитров — прозрачным слоем поверх кадра
ffmpeg; окно сцены и стекло с размытием — целым кадром, им нужны пиксели
видео. Размытую подложку карточки b-roll тоже рисует Python (`CardBackdrop`):
целый кадр браузера ради одного `backdrop-filter` стоил дороже всего.
Субтитры libass проще, чем в браузере: нет пружин и появления блока, «пшик»
слова — масштабом libass.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
import signal
import subprocess
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import numpy as np

from src.core.camera import state_at
from src.core.config import Settings, settings as default_settings
from src.core.proc import deadline
from src.core.render_plan import RenderPlan

log = logging.getLogger(__name__)

# Константы переходов — копия `motion.mjs` (тест `test_fastrender` читает их
# оттуда и сверяет: разойтись молча они не могут).
MIN_ANIM_FRAMES = 8
CUT_PUNCH = 0.12
CUT_SLIDE_RATIO = 0.07
CUT_SHAKE_RATIO = 0.012
CUT_SHAKE_TURNS = 3
CUT_FLASH = 0.75
CUT_COVER = 0.01
TAU = math.pi * 2


class FastRenderError(RuntimeError):
    pass


# Срок каждому процессу сборки — тот же, что обычному рендеру
# (`render.RENDER_TIMEOUT`): зависший ffmpeg или браузер иначе держал бы
# задачу вечно, `read` на нём не возвращается.
FAST_TIMEOUT = 2 * 3600


@dataclass(frozen=True, slots=True)
class Motion:
    """Кадр видео на кадре ролика: `x' = scale·x + tx`, плюс белая вспышка."""

    scale: float = 1.0
    tx: float = 0.0
    ty: float = 0.0
    flash: float = 0.0

    @property
    def still(self) -> bool:
        return self.scale == 1.0 and self.tx == 0.0 and self.ty == 0.0


# Запас кадров вокруг окна слоя: появление начинается на кадр раньше, а уход
# субтитра (`blockOutFrames`) и вставки живёт после конца. Лишний кадр стоит
# только времени браузера, недостающий — обрезанной анимации.
LEAD_FRAMES = 2
TAIL_FRAMES = 18
# Вставка b-roll ухода после конца не имеет: `Broll.tsx` после `endFrame` не
# рисует ничего, и 18 кадров запаса были бы 18 пустыми кадрами браузера.
BROLL_TAIL_FRAMES = 1

# Подложка карточки b-roll — копия чисел `render/src/layers/Broll.tsx` (тест
# читает их оттуда и сверяет).
FADE_MS = 220
ENTER_MS = 600
# Под вырезкой без фона (`PlanBroll.glass`) кадр уходит в размытие и
# возвращается быстрее, чем под карточкой в рамке, и без пола в восемь кадров.
CUTOUT_BACKDROP_MS = 200
BACKDROP_BLUR = 0.022
BACKDROP_BRIGHTNESS = 0.55
SOFT = (0.33, 0, 0.25, 1)
# Если браузеру всё равно снимать большую часть кадров целиком, быстрый путь
# не быстрее обычного рендера: такой ролик уходит в Remotion целиком.
MAX_UNDER_SHARE = 0.6


@dataclass(frozen=True, slots=True)
class BrowserWork:
    """Что достаётся браузеру: номера «его» блоков и кадры двух проходов."""

    blocks: tuple[int, ...] = ()
    under: tuple[int, ...] = ()  # целый кадр: слою нужны пиксели видео
    overlay: tuple[int, ...] = ()  # прозрачный слой поверх кадра ffmpeg
    # Кадр слоя → кадр, который браузер уже снял и который выглядит так же
    # (`_changing`): такие кадры браузер не снимает вовсе.
    reuse: dict[int, int] = field(default_factory=dict)
    # Сцена без видео (`Reel.tsx`, слои `stage`): фон, корпус рамки и тень окна,
    # видео в окно ставит `_Painter`. В покое сцены кадр один на всю сцену —
    # остальные кадры берут его (`stage_reuse`).
    stage: tuple[int, ...] = ()
    stage_reuse: dict[int, int] = field(default_factory=dict)

    @property
    def frames(self) -> int:
        return len(self.under) + len(self.overlay) + len(self.stage)


def _browser_block(b: Any) -> bool:
    """Блок, который libass так же не нарисует: заголовок, плашка, значок,
    панель, уход за голову, эмодзи (цветных глифов в libass нет), свой цвет
    светлой сцены (`ink`: тёмный текст на светлой карточке — libass взял бы
    белый цвет темы), привязка к голове (`anchor_path`: libass ставит блок
    неподвижно) и тихий регистр (у левого края, а libass центрирует)."""
    if b.title_card or b.pill or b.icon or b.behind or b.panel:
        return True
    if getattr(b, "ink", None) or getattr(b, "anchor_path", None) or getattr(b, "quiet", False):
        return True
    return any(w.emoji for w in b.words)


def _kill_group(proc: subprocess.Popen[Any]) -> None:
    """Снять Node вместе с его Chromium. `proc.kill()` убил бы один Node, а
    браузер остался бы сиротой (то же, что `render._kill_tree`)."""
    with suppress(ProcessLookupError, PermissionError, OSError):
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()


def _span(start: float, end: float, fps: float, total: int, tail: int = TAIL_FRAMES) -> range:
    first = max(0, _js_round(start * fps) - LEAD_FRAMES)
    last = min(total - 1, _js_round(end * fps) + tail)
    return range(first, last + 1)


def _editorial_span(start: float, end: float, fps: float, total: int) -> range:
    """Editorial scene visibility is an exact half-open frame interval."""
    return range(max(0, _js_round(start * fps)), min(total, _js_round(end * fps)))


def _frosted(plan: RenderPlan, b: Any) -> bool:
    """Размывает ли блок видео под собой — условие `backdropFilter` в
    `Captions.tsx` (`glass && p.blur > 0`), где `p` — панель РЕГИСТРА блока.

    У плашки (`pill`) регистр подменяет панель своей (`registerOf`): она
    включена всегда, а размытие — `caption.pill.blur` (16 почти во всех темах).
    У остальных блоков стекло — флаг `panel` при включённой панели темы и её
    `panel.blur`; без размытия (у большинства тем `blur: 0`) это просто
    полупрозрачная заливка, ей хватает прозрачного слоя.
    """
    panel = plan.preset.get("panel") or {}
    if b.pill is not None:
        pill = (plan.preset.get("caption") or {}).get("pill")
        if pill:
            return (pill.get("blur") or 0) > 0
        return bool(panel.get("enabled", True)) and (panel.get("blur") or 0) > 0
    if not b.panel:
        return False
    return bool(panel.get("enabled", True)) and (panel.get("blur") or 0) > 0


# Запас к каждому окну изменений, в кадрах. Ноль — проверено 02.12.2026 на
# настоящем Chromium: все кадры слоя сняты подряд в одной вкладке, и каждый
# пропущенный кадр побайтно равен своему источнику — темы bold, pulse,
# cursive, glass, widescreen, со словами-криками и акцентами (924 кадра на
# тему, 60 к/с). В несколько вкладок одинаковый DOM растрируется по-разному
# (слой `willChange: transform` помнит масштаб растра с прошлого кадра своей
# вкладки) — это мерцание в 1-2 px, и повтор кадра его только убирает.
CHANGE_MARGIN = 0


def _fade_frames(ms: float, fps: float) -> int:
    """`fadeFrames` из `style.ts`: без порога в восемь кадров."""
    return max(1, _js_round(ms / 1000 * fps))


def _changing(plan: RenderPlan, blocks: tuple[int, ...], total: int,
              skip_overlays: frozenset[int] = frozenset()) -> set[int]:
    """Кадры, на которых прозрачный слой браузера МОЖЕТ отличаться от
    предыдущего кадра. На остальных он ровно такой же — их браузер не снимает.

    Субтитр меняется только около событий (`Captions.tsx`): вход блока
    (`rise` за `inFrames`), уход (`fall` за `outFrames` от `outStart`), конец
    его окна видимости (`end + tail`), начало слова (пшик `pop_ms`, проявление
    `word_in_ms`, у крика — тряска и пружина) и кадр после его конца (слово
    становится прошедшим). Между событиями блок неподвижен: непрерывной
    анимации у субтитров нет. Исключения — блок, привязанный к голове
    (`anchor_path`: сдвиг на каждом кадре), и блок «за головой» (маска на
    каждом кадре): они меняются всё время жизни. Вставки b-roll (наезд Ken
    Burns) и графика (`Overlays.tsx`) — тоже целиком: их анимации здесь не
    разбираются, и это сознательный запас.
    """
    from src.pipeline import skia_layer as SL  # только формулы: Skia тут не нужна

    fps = plan.fps
    a = plan.preset.get("animation") or {}

    def num(key: str, fallback: float) -> float:
        v = a.get(key)
        return float(v) if isinstance(v, (int, float)) else fallback

    out: set[int] = set()

    def span(first: int, last: int) -> None:
        # И кадр ПОСЛЕ окна: на нём слой меняется в последний раз (уходит в покой).
        out.update(range(max(0, first - CHANGE_MARGIN), min(total, last + CHANGE_MARGIN + 2)))

    gap_ms = num("block_gap_ms", 0)
    leaves_early = gap_ms > 0
    tail = _anim_frames(max(num("block_out_ms", 140), num("block_overlap_min_ms", 220)), fps)
    in_frames = (_fade_frames if leaves_early else _anim_frames)(num("block_in_ms", 180), fps)
    pop = _anim_frames(num("pop_ms", 160), fps)
    reveal = num("word_in_ms", 0)
    word_window = max(pop, _fade_frames(reveal, fps) if reveal > 0 else 0)
    # Крик: тряска `0.36 с` и пружина угла. Натуральную длину пружины меряет
    # `measureSpring` в браузере; здесь — две секунды с запасом: криков в
    # ролике единицы, а недоснятая пружина — это застывший наклон слова.
    shout_window = max(word_window, MIN_ANIM_FRAMES, _js_round(0.36 * fps), 2 * fps)

    for i in blocks:
        b = plan.blocks[i]
        s, e = _js_round(b.start * fps), _js_round(b.end * fps)
        if b.anchor_path or b.behind is not None:
            span(s, e + tail)
            continue
        span(s, s + in_frames)
        if leaves_early:
            out_frames = _fade_frames(num("block_out_ms", 140), fps)
            out_start = e - _fade_frames(gap_ms, fps) - out_frames
            span(out_start, out_start + out_frames)
        else:
            span(e, e + tail)
        span(e + tail, e + tail)  # конец окна видимости блока
        for w in b.words:
            ws, we = _js_round(w.start * fps), _js_round(w.end * fps)
            window = shout_window if w.emphasis == "shout" else word_window
            if SL.is_typed(a, w.text):
                # Печать числа и уход рамки-курсора (`number_type_ms`).
                window = max(window, SL.type_frames(a, w.text, fps)
                             + _fade_frames(SL.TYPE_CURSOR_OUT_MS, fps))
            span(ws, ws + window)
            span(we, we + 1)  # «звучит» → «прозвучало»

    visuals = plan.meta.get("visuals") or {}
    for k, item in enumerate(visuals.get("overlays") or []):
        if k in skip_overlays:
            continue
        o = int(item.get("out_frames") or 0)
        span(_js_round(float(item.get("start", 0)) * fps) - LEAD_FRAMES,
             _js_round(float(item.get("end", 0)) * fps) + max(TAIL_FRAMES, o + 2))
    for item in _scene_items(visuals):
        o = int(item.get("out_frames") or 0)
        span(_js_round(float(item.get("start", 0)) * fps) - LEAD_FRAMES,
             _js_round(float(item.get("end", 0)) * fps) + max(TAIL_FRAMES, o + 2))
    for item in plan.broll:
        if item.asset:
            span(_js_round(item.start * fps) - LEAD_FRAMES, _js_round(item.end * fps) + BROLL_TAIL_FRAMES)
    for scene in plan.editorial_scenes:
        # Treat the entire scene as animated: never deduplicate moving charts,
        # cards or typography. The first frame after the scene also changes
        # if an ordinary caption/overlay is still visible there.
        out.update(_editorial_span(scene.start, scene.end, fps, total))
        end = _js_round(scene.end * fps)
        if 0 <= end < total:
            out.add(end)
    return out


def browser_work(
    plan: RenderPlan, total: int, *, all_captions: bool = False, dedup: bool = True,
    skia: tuple[frozenset[int], frozenset[int]] = (frozenset(), frozenset()),
) -> BrowserWork:
    """Какие кадры и какие слои снимет браузер.

    `all_captions` — все субтитры рисует браузер (режим `hybrid`): вид ровно
    прежний, libass не участвует, а ffmpeg остаётся видео, камера и переходы.

    `skia` — номера блоков и элементов `visuals.overlays`, которые рисует
    `skia_layer` (`skia_layer.ownership`): их браузер не снимает вовсе.

    Вставки b-roll — прозрачным слоем: самой картинке видео под ней не нужно,
    а размытую подложку карточки рисует Python (`CardBackdrop`).
    """
    fps = plan.fps
    skia_blocks, skia_overlays = skia
    blocks = tuple(
        i for i, b in enumerate(plan.blocks)
        if i not in skia_blocks and (all_captions or _browser_block(b))
    )
    visuals = plan.meta.get("visuals") or {}
    under: set[int] = set()
    staged: set[int] = set()
    for scene in visuals.get("scenes") or []:
        span = _span(float(scene.get("start", 0)), float(scene.get("end", 0)), fps, total)
        (staged if _stage_in_python(scene) else under).update(span)
    for i in blocks:
        if _frosted(plan, plan.blocks[i]):
            under.update(_span(plan.blocks[i].start, plan.blocks[i].end, fps, total))
    overlay: set[int] = set()
    for scene in plan.editorial_scenes:
        overlay.update(_editorial_span(scene.start, scene.end, fps, total))
    for item in plan.broll:
        if item.asset:  # без картинки `Broll.tsx` не рисует ничего
            overlay.update(_span(item.start, item.end, fps, total, tail=BROLL_TAIL_FRAMES))
    for k, item in enumerate(visuals.get("overlays") or []):
        if k in skia_overlays:
            continue
        out = int(item.get("out_frames") or 0)
        overlay.update(_span(float(item.get("start", 0)), float(item.get("end", 0)), fps, total,
                             tail=max(TAIL_FRAMES, out + 2)))
    # Заголовок и пункты сцены, которую собирает Python: в кадре сцены от
    # браузера их нет (он снимает один фон), поэтому они идут прозрачным слоем.
    for item in _scene_items(visuals):
        out = int(item.get("out_frames") or 0)
        overlay.update(_span(float(item.get("start", 0)), float(item.get("end", 0)), fps, total,
                             tail=max(TAIL_FRAMES, out + 2)))
    for i in blocks:
        overlay.update(_span(plan.blocks[i].start, plan.blocks[i].end, fps, total))
    overlay -= under
    reuse: dict[int, int] = {}
    if dedup:
        # Снимается первый кадр каждого непрерывного куска слоя и каждый кадр,
        # где слой мог измениться; остальные — копия последнего снятого.
        changing = _changing(plan, blocks, total, skia_overlays)
        shot: set[int] = set()
        last = -1
        for f in sorted(overlay):
            if f - 1 not in overlay or f in changing:
                shot.add(f)
                last = f
            else:
                reuse[f] = last
        overlay = shot
    stage, stage_reuse = _stage_shots(plan, staged - under, total)
    return BrowserWork(blocks=blocks, under=tuple(sorted(under)),
                       overlay=tuple(sorted(overlay)), reuse=reuse,
                       stage=tuple(sorted(stage)), stage_reuse=stage_reuse)


def _scene_items(visuals: dict[str, Any]) -> list[dict[str, Any]]:
    """Заголовки и пункты сцен, которые собирает Python (`_stage_in_python`)."""
    found: list[dict[str, Any]] = []
    for scene in visuals.get("scenes") or []:
        if not isinstance(scene, dict) or not _stage_in_python(scene):
            continue
        found += [i for i in [scene.get("heading"), *(scene.get("items") or [])]
                  if isinstance(i, dict)]
    return found


def _stage_in_python(scene: dict[str, Any]) -> bool:
    """Сцена, видео в которую ставит Python, а браузер снимает только фон.

    Телефон — нет: остров с глазком камеры лежит ПОВЕРХ экрана, а слой сцены
    уходит под видео. Выключатель — `RENDER_SKIA_SCENE=0`: сцены снова целым
    кадром браузера.
    """
    from src.pipeline.skia_layer import kind_enabled

    return kind_enabled("scene") and (scene.get("chrome") or "none") != "phone"


def active_scene(scenes: list[dict[str, Any]], frame: int, fps: float) -> int:
    """`activeScene` из `motion.mjs`: номер сцены на кадре или -1."""
    for i, scene in enumerate(scenes):
        if _js_round(float(scene.get("start", 0)) * fps) <= frame <= _js_round(float(scene.get("end", 0)) * fps):
            return i
    return -1


def _stage_shots(plan: RenderPlan, frames: set[int], total: int) -> tuple[set[int], dict[int, int]]:
    """Какие кадры сцены снимает браузер: каждый кадр входа и выхода (окно
    меняет размер и тень) и первый кадр покоя — остальной покой берёт его."""
    from src.core.overlays import stage_at

    scenes = (plan.meta.get("visuals") or {}).get("scenes") or []
    shots: set[int] = set()
    reuse: dict[int, int] = {}
    rest: dict[int, int] = {}
    for f in sorted(frames):
        i = active_scene(scenes, f, plan.fps)
        if i < 0:
            continue
        p = stage_at(scenes[i], f, int(plan.fps), plan.width, plan.height)["p"]
        if p <= 0:
            continue  # окно во весь кадр: сцены на этом кадре нет
        if p < 1:
            shots.add(f)
        elif i in rest:
            reuse[f] = rest[i]
        else:
            rest[i] = f
            shots.add(f)
    return shots, reuse


def supports(plan: RenderPlan, *, all_captions: bool = False) -> tuple[bool, str]:
    """Стоит ли отдавать план быстрому рендеру и, если нет, почему.

    Почти всё, чего не умеет ffmpeg, браузер дорисует на своих кадрах
    (`browser_work`). Невыгодно одно: когда браузеру всё равно снимать
    целиком большую часть ролика (стекло с размытием у каждого блока, сцена
    на полролика) — тогда обычный рендер честнее и не медленнее.
    """
    total = max(1, _js_round(plan.duration * plan.fps))
    work = browser_work(plan, total, all_captions=all_captions)
    if len(work.under) > MAX_UNDER_SHARE * total:
        return False, f"браузеру нужен целый кадр на {len(work.under) * 100 // total} % ролика"
    return True, ""


def _js_round(x: float) -> int:
    """`Math.round` из JS: половина — вверх, а не к чётному, как `round` в Python."""
    return math.floor(x + 0.5)


def _ease_out(t: float) -> float:
    x = 1 - min(1.0, max(0.0, t))
    return 1 - x * x * x


def bezier(x1: float, y1: float, x2: float, y2: float) -> Callable[[float], float]:
    """`Easing.bezier` из Remotion (CSS `cubic-bezier`): t по x делением
    пополам до 1e-9, расхождение с Newton-Raphson Remotion — в шестом знаке."""

    def coord(t: float, p1: float, p2: float) -> float:
        return ((1 - 3 * p2 + 3 * p1) * t + (3 * p2 - 6 * p1)) * t * t + 3 * p1 * t

    def ease(x: float) -> float:
        x = min(1.0, max(0.0, x))
        if x in (0.0, 1.0):
            return x
        lo, hi = 0.0, 1.0
        for _ in range(40):
            mid = (lo + hi) / 2
            if coord(mid, x1, x2) < x:
                lo = mid
            else:
                hi = mid
        return coord((lo + hi) / 2, y1, y2)

    return ease


_soft = bezier(*SOFT)


def _anim_frames(ms: float, fps: float) -> int:
    """`animFrames` из `style.ts`: не короче порога восприятия."""
    return max(MIN_ANIM_FRAMES, _js_round(ms / 1000 * fps))


def _rect_of(rect: Any) -> tuple[float, float] | None:
    if rect is None:
        return None
    if isinstance(rect, dict):
        return float(rect["width"]), float(rect["height"])
    return float(rect.width), float(rect.height)


@dataclass(frozen=True, slots=True)
class CardBackdrop:
    """Размытая и затемнённая подложка под карточкой b-roll — то, что в
    браузере делает `backdropFilter` в `Broll.tsx`. Прозрачность —
    `appear · leave` той же кривой `SOFT` по тем же кадрам."""

    first: int  # `startFrame`
    last: int  # `endFrame`
    enter: int
    fade: int

    def opacity(self, frame: int) -> float:
        if not self.first <= frame <= self.last:
            return 0.0
        appear = _soft((frame - self.first) / self.enter)
        leave = 1 - _soft((frame - (self.last - self.fade)) / self.fade)
        return appear * leave


def card_backdrops(plan: RenderPlan) -> list[CardBackdrop]:
    """Карточки плана (`isCard` из `Broll.tsx`): есть картинка, якорь `card`
    и прямоугольник не во весь кадр — иначе это полноэкранная вставка."""
    fps, w, h = plan.fps, plan.width, plan.height
    animation = plan.preset.get("animation") or {}
    enter_ms = animation.get("broll_in_ms")
    enter = _anim_frames(enter_ms if isinstance(enter_ms, (int, float)) else ENTER_MS, fps)
    fade = _anim_frames(FADE_MS, fps)
    veil = _fade_frames(CUTOUT_BACKDROP_MS, fps)
    out = []
    for item in plan.broll:
        size = _rect_of(item.rect)
        if not item.asset or item.anchor != "card" or size is None:
            continue
        if size[0] >= w - 1 and size[1] >= h - 1:
            continue
        first, last = _js_round(item.start * fps), _js_round(item.end * fps)
        if item.series:
            # Одна подложка на серию, без мигания на стыках (см. Broll.tsx).
            if item.start != item.series[0]:
                continue
            last = _js_round(item.series[1] * fps)
            edge = max(1, _js_round((last - first) / 10))
            out.append(CardBackdrop(first, last, min(edge, enter), min(edge, fade)))
        elif getattr(item, "glass", False):  # `cutout` из `Broll.tsx`
            out.append(CardBackdrop(first, last, veil, veil))
        else:
            out.append(CardBackdrop(first, last, enter, fade))
    return out


def cut_at(cuts: Any, frame: int, fps: float, width: int, height: int) -> tuple[float, float, float, float]:
    """`(scale, dx, dy, flash)` перехода на кадре. Зеркало `cutAt` из motion.mjs."""
    if not isinstance(cuts, list):
        return 1.0, 0.0, 0.0, 0.0
    for cut in cuts:
        if not isinstance(cut, dict):
            continue
        f0 = _js_round(float(cut.get("at", 0)) * fps)
        frames = max(MIN_ANIM_FRAMES, _js_round(float(cut.get("frames") or 0)))
        if not f0 <= frame < f0 + frames:
            continue
        t = (frame - f0) / frames
        k = 1 - _ease_out(t)
        kind = cut.get("kind")
        if kind == "punch":
            return 1 + CUT_PUNCH * k, 0.0, 0.0, 0.0
        if kind in ("slide_left", "slide_right"):
            side = 1 if kind == "slide_left" else -1
            return 1 + (2 * CUT_SLIDE_RATIO + CUT_COVER) * k, side * CUT_SLIDE_RATIO * width * k, 0.0, 0.0
        if kind == "shake":
            reach = CUT_SHAKE_RATIO * width * k
            return (
                1 + (2 * CUT_SHAKE_RATIO + CUT_COVER) * k,
                reach * math.sin(TAU * CUT_SHAKE_TURNS * t),
                0.6 * reach * math.sin(TAU * CUT_SHAKE_TURNS * 1.3 * t + 1.1),
                0.0,
            )
        if kind == "flash":
            return 1.0, 0.0, 0.0, CUT_FLASH * k
    return 1.0, 0.0, 0.0, 0.0


def motion_at(plan: RenderPlan, frame: int) -> Motion:
    """Камера внутри перехода, как вложены слои в `Reel.tsx`.

    Камера: `p' = o + s1·(p − o)` (CSS `scale` с `transform-origin` в точке
    плана). Переход поверх неё: `p'' = c + d + s2·(p' − c)`, где `c` — центр
    кадра (`translate(d) scale(s2)` с началом в центре).
    """
    shots = [SimpleNamespace(**s) for s in (plan.meta.get("camera") or []) if isinstance(s, dict)]
    s1, ox, oy = state_at(shots, frame, plan.fps) if shots else (1.0, 0.0, 0.0)
    s2, dx, dy, flash = cut_at(plan.meta.get("cuts"), frame, plan.fps, plan.width, plan.height)
    cx, cy = plan.width / 2, plan.height / 2
    return Motion(
        scale=s1 * s2,
        tx=s2 * ox * (1 - s1) + cx * (1 - s2) + dx,
        ty=s2 * oy * (1 - s1) + cy * (1 - s2) + dy,
        flash=flash,
    )


def _hex_to_yuv(color: str) -> tuple[int, int, int]:
    """Цвет `#RRGGBB` в Y'CbCr BT.709 ограниченного диапазона (как у видео)."""
    c = color.lstrip("#")
    r, g, b = (int(c[i:i + 2], 16) / 255 for i in (0, 2, 4))
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    u = (b - y) / 1.8556
    v = (r - y) / 1.5748
    return round(16 + 219 * y), round(128 + 224 * u), round(128 + 224 * v)


def _progress(plan: RenderPlan) -> tuple[int, tuple[int, int, int]] | None:
    raw = plan.meta.get("progress")
    if not isinstance(raw, dict):
        return None
    height, color = raw.get("height"), raw.get("color")
    if not isinstance(color, str) or not isinstance(height, (int, float)) or height <= 0:
        return None
    return int(round(height)), _hex_to_yuv(color)


class _Painter:
    """Двигает и докрашивает кадр yuv420p: сдвиг и масштаб — cv2, остальное — numpy."""

    def __init__(
        self, plan: RenderPlan, total: int
    ) -> None:
        import cv2

        self.cv2 = cv2
        self.plan = plan
        self.w, self.h = plan.width, plan.height
        self.total = max(1, total)
        self.bar = _progress(plan)
        self.cards = card_backdrops(plan)
        # CSS `blur(Npx)` — гаусс с σ = N пикселей кадра.
        self.sigma = float(_js_round(self.h * BACKDROP_BLUR))
        self._windows: dict[tuple, tuple] = {}
        # Папка задачи: от неё считаются относительные пути масок выреза.
        self.work_dir: Path | None = None

    def _soften(self, plane: np.ndarray, sigma: float) -> np.ndarray:
        """Гаусс с большим σ: на уменьшенной плоскости, потом обратно. Так же
        поступает и Skia в Chromium; усреднение при уменьшении добавляет к σ
        меньше десятой доли пикселя, а время падает в десятки раз."""
        cv2 = self.cv2
        h, w = plane.shape[:2]
        d = max(1, int(sigma // 8))
        small = cv2.resize(plane, (max(1, w // d), max(1, h // d)), interpolation=cv2.INTER_AREA)
        # Край — зеркалом, как у `backdrop-filter` в Chromium.
        small = cv2.GaussianBlur(small, (0, 0), sigma / d, borderType=cv2.BORDER_REFLECT)
        return cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)

    def _backdrop(self, y, u, v, a: float):
        """Подложка карточки: `blur(σ) brightness(0.55)` над кадром, с
        прозрачностью `a`.

        Считается в RGB, как в браузере: Chromium переводит видео в RGB и
        обрезает всё, что темнее чёрного и ярче белого (у камер в тенях
        Y' < 16 и цветность с выбросами). Без обрезки подложка выходила темнее
        браузерной на 4-5 уровней и с зелёным отливом (замер 02.12.2026).
        Обрезка — на половинном разрешении (там же, где цветность): после
        гаусса с σ в 42 px разница с полным неразличима, а время вчетверо меньше.
        """
        cv2 = self.cv2
        h2, w2 = u.shape
        yy = (cv2.resize(y, (w2, h2), interpolation=cv2.INTER_AREA).astype(np.float32) - 16) / 219
        cb = (u.astype(np.float32) - 128) / 224
        cr = (v.astype(np.float32) - 128) / 224
        r = np.clip(yy + 1.5748 * cr, 0, 1)
        b = np.clip(yy + 1.8556 * cb, 0, 1)
        g = np.clip((yy - 0.2126 * (yy + 1.5748 * cr) - 0.0722 * (yy + 1.8556 * cb)) / 0.7152, 0, 1)
        rgb = self._soften(np.dstack([r, g, b]), self.sigma / 2) * BACKDROP_BRIGHTNESS
        r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
        by = 0.2126 * r + 0.7152 * g + 0.0722 * b
        dy = 16 + 219 * cv2.resize(by, (self.w, self.h), interpolation=cv2.INTER_LINEAR)
        du = 128 + 224 * (b - by) / 1.8556
        dv = 128 + 224 * (r - by) / 1.5748
        out = []
        for plane, dark in ((y, dy), (u, du), (v, dv)):
            src = plane.astype(np.float32)
            out.append(np.clip(src + (dark - src) * a + 0.5, 0, 255).astype(np.uint8))
        return out

    def _rgb_to_yuv(self, rgb: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """RGB браузера → Y'CbCr BT.709 ограниченного диапазона, как у видео.

        Chromium сам декодирует видео по BT.709 (замер 2026-11-28: кадр
        браузера против кадра файла — расхождение меньше уровня яркости),
        поэтому обратный перевод той же матрицей сшивает кадры без скачка цвета.
        """
        x = rgb.astype(np.float32) * (1 / 255)
        r, g, b = x[..., 0], x[..., 1], x[..., 2]
        yy = 0.2126 * r + 0.7152 * g + 0.0722 * b
        return (16 + 219 * yy,
                128 + 224 * (b - yy) / 1.8556,
                128 + 224 * (r - yy) / 1.5748)

    def _half(self, plane: np.ndarray) -> np.ndarray:
        return self.cv2.resize(plane, (plane.shape[1] // 2, plane.shape[0] // 2),
                               interpolation=self.cv2.INTER_AREA)

    def _read(self, path: Path, flags: int) -> np.ndarray | None:
        # `imdecode`, а не `imread`: OpenCV не открывает пути с кириллицей.
        data = np.fromfile(str(path), dtype=np.uint8)
        img = self.cv2.imdecode(data, flags) if data.size else None
        if img is None or img.shape[0] != self.h or img.shape[1] != self.w:
            log.warning("кадр браузера %s не прочитан — кадр без него", path.name)
            return None
        return img

    def _whole(self, bgr: np.ndarray):
        y, u, v = self._rgb_to_yuv(bgr[..., 2::-1])
        planes = (np.clip(y + 0.5, 0, 255).astype(np.uint8),
                  np.clip(self._half(u) + 0.5, 0, 255).astype(np.uint8),
                  np.clip(self._half(v) + 0.5, 0, 255).astype(np.uint8))
        # Только для чтения: слой может достаться и следующим кадрам
        # (`BrowserWork.reuse`), а `paint` докрашивает полосу на месте — с
        # запретом записи он сначала снимет копию.
        for p in planes:
            p.setflags(write=False)
        return "under", planes

    def prepare(self, kind: str, path: Path | None):
        """Кадр браузера → готовые к наложению плоскости. Идёт в потоке: cv2 и
        numpy отпускают GIL, и разбор PNG не тормозит основной цикл.

        `("under", (y, u, v))` — кадр целиком; `("overlay", (x0, y0, x1, y1,
        ly, lu, lv, a, a2))` — непустой прямоугольник слоя; `None` — нечего
        накладывать.
        """
        if path is None:
            return None
        if kind in ("under", "stage"):
            img = self._read(path, self.cv2.IMREAD_COLOR)
            if img is None:
                return None
            whole = self._whole(img)
            return whole if kind == "under" else ("stage", whole[1])
        img = self._read(path, self.cv2.IMREAD_UNCHANGED)
        if img is None:
            return None
        if img.ndim == 2:
            img = self.cv2.cvtColor(img, self.cv2.COLOR_GRAY2BGR)
        if img.shape[2] == 3:
            # Слой закрыл кадр целиком (полноэкранная вставка): PNG такого
            # кадра Chromium пишет БЕЗ альфа-канала. Это не пустой слой, а
            # непрозрачный — кадр браузера целиком.
            return self._whole(img)
        if img.shape[2] != 4:
            return None
        alpha = img[..., 3]
        if not alpha.any():
            return None
        # Только прямоугольник, где слой не пуст: стикер — пара процентов
        # кадра. Края чётные: у цветности половинное разрешение.
        x0, y0, bw, bh = self.cv2.boundingRect(alpha)
        x0, y0 = x0 // 2 * 2, y0 // 2 * 2
        x1 = min(self.w, (x0 + bw + 2) // 2 * 2)
        y1 = min(self.h, (y0 + bh + 2) // 2 * 2)
        tile = img[y0:y1, x0:x1]
        a = tile[..., 3].astype(np.float32) * (1 / 255)
        ly, lu, lv = self._rgb_to_yuv(tile[..., 2::-1])
        return "overlay", (x0, y0, x1, y1, ly, self._half(lu), self._half(lv), a, self._half(a))

    def skia_tiles(self, tiles) -> list[tuple]:
        """Плитки `skia_layer` → готовые к наложению плоскости.

        Плитка — байты (4, h, w): Y', Cb, Cr и альфа, все с УМНОЖЕННОЙ альфой
        (`skia_layer._to_u8`, `_as_bytes`). Наложение — `кадр·(1 − a) + слой`,
        без деления на альфу. Цветность — среднее по 2×2 тоже с умноженной
        альфой: так усредняет и сам ffmpeg при 4:2:0.
        """
        out = []
        for x0, y0, tile in tiles:
            ly, lu, lv, a = (p.astype(np.float32) for p in tile)
            a *= 1 / 255
            out.append((x0, y0, x0 + tile.shape[2], y0 + tile.shape[1],
                        ly, self._half(lu), self._half(lv), 1 - a, 1 - self._half(a)))
        return out

    @staticmethod
    def _blend_premul(y, u, v, data):
        x0, y0, x1, y1, ly, lu, lv, keep, keep2 = data
        y, u, v = (p if p.flags.writeable else p.copy() for p in (y, u, v))
        ys = y[y0:y1, x0:x1].astype(np.float32)
        y[y0:y1, x0:x1] = np.clip(ys * keep + ly + 0.5, 0, 255).astype(np.uint8)
        cy0, cy1, cx0, cx1 = y0 // 2, y1 // 2, x0 // 2, x1 // 2
        for plane, layer in ((u, lu), (v, lv)):
            ps = plane[cy0:cy1, cx0:cx1].astype(np.float32)
            plane[cy0:cy1, cx0:cx1] = np.clip(ps * keep2 + layer + 0.5, 0, 255).astype(np.uint8)
        return y, u, v

    @staticmethod
    def _blend(y, u, v, data):
        x0, y0, x1, y1, ly, lu, lv, a, a2 = data
        y, u, v = (p if p.flags.writeable else p.copy() for p in (y, u, v))
        ys = y[y0:y1, x0:x1].astype(np.float32)
        y[y0:y1, x0:x1] = np.clip(ys + (ly - ys) * a + 0.5, 0, 255).astype(np.uint8)
        cy0, cy1, cx0, cx1 = y0 // 2, y1 // 2, x0 // 2, x1 // 2
        for plane, layer in ((u, lu), (v, lv)):
            ps = plane[cy0:cy1, cx0:cx1].astype(np.float32)
            plane[cy0:cy1, cx0:cx1] = np.clip(ps + (layer - ps) * a2 + 0.5, 0, 255).astype(np.uint8)
        return y, u, v

    def _window(self, frame: int):
        """Окно сцены на кадре: (матрица видео 3×3, маска окна, маска на
        половинном разрешении) или None — сцены нет. Маска — скруглённый
        прямоугольник окна с наклоном, умноженный на покрытие блока видео W×H:
        где блок окно не накрыл, виден фон сцены, как и в браузере."""
        from src.core.overlays import stage_at

        scenes = (self.plan.meta.get("visuals") or {}).get("scenes") or []
        i = active_scene(scenes, frame, self.plan.fps)
        if i < 0:
            return None
        st = stage_at(scenes[i], frame, int(self.plan.fps), self.w, self.h)
        if st["p"] <= 0:
            return None
        cut = scenes[i].get("cutout") or None
        p = float(st["p"])
        key = tuple(round(float(st[k]), 4) for k in ("x", "y", "width", "height", "radius", "tilt",
                                                     "scale", "tx", "ty"))
        # Смена фона (`matte.CUTOUT_IN_PLACE`): окно — весь кадр, краёв у него нет.
        soft = bool(cut) and cut.get("feather", True) is not False
        if soft:
            key += (round(p, 4),)
        cached = self._windows.get(key)
        if cached is not None:
            return (*cached, cut, p)
        cv2 = self.cv2
        x, y, ww, wh, radius, tilt, scale, tx, ty = key[:9]
        cx, cy = x + ww / 2, y + wh / 2
        a = math.radians(tilt)
        c, sn = math.cos(a), math.sin(a)
        rot = np.array([[c, -sn, cx - c * cx + sn * cy], [sn, c, cy - sn * cx - c * cy], [0, 0, 1]])
        place = rot @ np.array([[1, 0, x], [0, 1, y], [0, 0, 1]], dtype=np.float64)
        video = place @ np.array([[scale, 0, tx], [0, scale, ty], [0, 0, 1]], dtype=np.float64)
        # Окно: скруглённый прямоугольник в своих координатах → кадр.
        from src.pipeline.skia_layer import skia

        if soft:
            # Вырезанный спикер: у окна нет ни углов, ни кромки — края тают.
            mask = cv2.warpAffine(_feather(ww, wh, p), place[:2].astype(np.float32),
                                  (self.w, self.h), flags=cv2.INTER_LINEAR,
                                  borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        else:
            surface = skia.Surface(self.w, self.h)
            canvas = surface.getCanvas()
            canvas.clear(skia.ColorTRANSPARENT)
            canvas.concat(skia.Matrix.MakeAll(*place[0], *place[1], *place[2]))
            r = max(0.0, min(radius, ww / 2, wh / 2))
            canvas.drawRRect(skia.RRect.MakeRectXY(skia.Rect.MakeXYWH(0, 0, ww, wh), r, r),
                             skia.Paint(AntiAlias=True, Color=skia.ColorWHITE))
            mask = surface.makeImageSnapshot().toarray()[..., 3].astype(np.float32) * (1 / 255)
        cover = cv2.warpAffine(np.ones((self.h, self.w), np.float32), video[:2].astype(np.float32),
                               (self.w, self.h), flags=cv2.INTER_LINEAR,
                               borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        alpha = mask * cover
        out = (video, alpha, self._half(alpha))
        if len(self._windows) > 64:
            self._windows.clear()
        self._windows[key] = out
        return (*out, cut, p)

    def _person(self, cut: dict[str, Any], frame: int, motion) -> np.ndarray | None:
        """Маска человека кадра (`matte.write_person_masks`) в координатах
        видео ПОСЛЕ камеры и перехода: 0..1, размер кадра. Нет файла — None."""
        cv2 = self.cv2
        n = min(int(cut["last"]), max(int(cut["first"]), frame))
        root = Path(str(cut["dir"]))
        if not root.is_absolute() and self.work_dir is not None:
            root = self.work_dir / root
        try:
            data = np.fromfile(str(root / f"{n:05d}.png"), dtype=np.uint8)
        except OSError:
            return None
        img = cv2.imdecode(data, cv2.IMREAD_UNCHANGED) if data.size else None
        if img is None:
            return None
        if img.ndim == 3:
            img = img[..., -1]
        mask = cv2.resize(img, (self.w, self.h), interpolation=cv2.INTER_LINEAR)
        if motion is not None and not motion.still:
            full = np.float32([[motion.scale, 0, motion.tx], [0, motion.scale, motion.ty]])
            mask = cv2.warpAffine(mask, full, (self.w, self.h), flags=cv2.INTER_LINEAR,
                                  borderMode=cv2.BORDER_REPLICATE)
        return mask.astype(np.float32) * (1 / 255)

    def _in_scene(self, y, u, v, frame: int, stage, motion=None):
        """Видео — в окно сцены поверх её фона (`Stage.tsx`): блок W×H с
        transform контракта, окно режет его по скруглённому прямоугольнику.

        У сцены с вырезом (`cutout`, `matte.cut_out_scenes`) от видео остаётся
        один человек: чем дальше ход сцены `p`, тем меньше видно всё, что маска
        человеком не считает. Под ним на лист ложится мягкая тень.
        """
        win = self._window(frame)
        if win is None:
            return y, u, v
        cv2 = self.cv2
        video, alpha, alpha2, cut, p = win
        sy, su, sv = stage
        person = self._person(cut, frame, motion) if cut else None
        if person is not None:
            moved = cv2.warpAffine(person, video[:2].astype(np.float32), (self.w, self.h),
                                   flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                                   borderValue=0)
            alpha = alpha * (1.0 - p * (1.0 - moved))
            alpha2 = self._half(alpha)
            # Тень: тот же силуэт, размытый и сдвинутый вниз, темнит лист.
            k = self.h / 1920
            small = cv2.resize(alpha * moved, (self.w // 4, self.h // 4),
                               interpolation=cv2.INTER_AREA)
            small = cv2.GaussianBlur(small, (0, 0), CUTOUT_SHADOW_BLUR * k / 4)
            shade = cv2.warpAffine(
                cv2.resize(small, (self.w, self.h), interpolation=cv2.INTER_LINEAR),
                np.float32([[1, 0, 0], [0, 1, CUTOUT_SHADOW_DY * k]]), (self.w, self.h),
                flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
            keep = 1.0 - CUTOUT_SHADOW * p * shade
            sy = 16.0 + (sy.astype(np.float32) - 16.0) * keep
        half = np.array([[0.5, 0, 0], [0, 0.5, 0], [0, 0, 1]]) @ video @ np.array(
            [[2, 0, 0], [0, 2, 0], [0, 0, 1]], dtype=np.float64)
        out = []
        for plane, bg, m, a, size in ((y, sy, video, alpha, (self.w, self.h)),
                                      (u, su, half, alpha2, (self.w // 2, self.h // 2)),
                                      (v, sv, half, alpha2, (self.w // 2, self.h // 2))):
            moved = cv2.warpAffine(plane, m[:2].astype(np.float32), size, flags=cv2.INTER_LINEAR,
                                   borderMode=cv2.BORDER_CONSTANT, borderValue=0).astype(np.float32)
            base = bg.astype(np.float32)
            out.append(np.clip(base + (moved - base) * a + 0.5, 0, 255).astype(np.uint8))
        return tuple(out)

    def paint(self, buf: np.ndarray, frame: int, layer=None, skia=None, stage=None) -> np.ndarray:
        cv2 = self.cv2
        w, h = self.w, self.h
        y = buf[: w * h].reshape(h, w)
        u = buf[w * h : w * h * 5 // 4].reshape(h // 2, w // 2)
        v = buf[w * h * 5 // 4 :].reshape(h // 2, w // 2)

        kind, data = layer if layer else (None, None)
        m = motion_at(self.plan, frame)
        if kind == "under":
            # Кадр целиком из браузера: камера, переход и вспышка в нём уже есть.
            y, u, v = data
        else:
            if not m.still:
                full = np.float32([[m.scale, 0, m.tx], [0, m.scale, m.ty]])
                half = np.float32([[m.scale, 0, m.tx / 2], [0, m.scale, m.ty / 2]])
                flags = cv2.INTER_LINEAR
                border = cv2.BORDER_REPLICATE
                y = cv2.warpAffine(y, full, (w, h), flags=flags, borderMode=border)
                u = cv2.warpAffine(u, half, (w // 2, h // 2), flags=flags, borderMode=border)
                v = cv2.warpAffine(v, half, (w // 2, h // 2), flags=flags, borderMode=border)
            if stage is not None:
                # Сцена (`Stage.tsx`) лежит под вспышкой: видео с камерой и
                # переходом — в окно поверх фона сцены, вспышка — поверх всего.
                y, u, v = self._in_scene(y, u, v, frame, stage[1], m)
            if m.flash > 0:
                # Белый слой поверх видео с прозрачностью `flash` (`CutFlash`).
                a = m.flash
                y = (y * (1 - a) + 235 * a).astype(np.uint8)
                u = (u * (1 - a) + 128 * a).astype(np.uint8)
                v = (v * (1 - a) + 128 * a).astype(np.uint8)
            # Подложка карточки лежит над видео со вспышкой и под самой
            # карточкой (слой браузера ниже): порядок слоёв `Reel.tsx`.
            for card in self.cards:
                a = card.opacity(frame)
                if a > 0:
                    y, u, v = self._backdrop(y, u, v, a)
        if kind == "overlay":
            y, u, v = self._blend(y, u, v, data)
        # Слой Skia — субтитры и стикеры — над слоем браузера: в `Reel.tsx`
        # субтитры лежат выше всего, а графика выше вставок b-roll.
        for tile in skia or ():
            y, u, v = self._blend_premul(y, u, v, tile)
        if self.bar:
            # Полоса прогресса (`ProgressBar`): во всю ширину, растёт слева.
            height, (by, bu, bv) = self.bar
            done = min(1.0, (frame + 1) / self.total)
            px = int(round(w * done)) // 2 * 2
            if px > 0:
                y, u, v = (p if p.flags.writeable else p.copy() for p in (y, u, v))
                y[:height, :px] = by
                u[: max(1, height // 2), : px // 2] = bu
                v[: max(1, height // 2), : px // 2] = bv
        return np.concatenate([y.reshape(-1), u.reshape(-1), v.reshape(-1)])


# Края окна у вырезанного спикера (`Stage.tsx` держит те же доли): слева и
# справа, сверху и снизу — в долях ширины и высоты окна. Низ тает дольше всех:
# там окно режет человека по груди, и ровный срез выглядел бы обрубком.
CUTOUT_FEATHER_X = 0.07
CUTOUT_FEATHER_TOP = 0.04
CUTOUT_FEATHER_BOTTOM = 0.16
# Тень выреза на листе: плотность, размытие и сдвиг вниз (px кадра 1920).
CUTOUT_SHADOW = 0.22
CUTOUT_SHADOW_BLUR = 26.0
CUTOUT_SHADOW_DY = 14.0


def _feather(width: float, height: float, p: float) -> np.ndarray:
    """Окно вырезанного спикера: единица внутри, к краям — плавно в ноль.
    Ширина растушёвки растёт с ходом сцены: окно во весь кадр краёв не имеет."""
    w, h = max(1, int(math.ceil(width))), max(1, int(math.ceil(height)))

    def ramp(n: int, size: float, head: float, tail: float) -> np.ndarray:
        at = np.arange(n, dtype=np.float32) + 0.5
        out = np.ones(n, np.float32)
        if head > 0:
            out = np.minimum(out, at / (head * size))
        if tail > 0:
            out = np.minimum(out, (size - at) / (tail * size))
        return np.clip(out, 0.0, 1.0)

    xs = ramp(w, width, CUTOUT_FEATHER_X * p, CUTOUT_FEATHER_X * p)
    ys = ramp(h, height, CUTOUT_FEATHER_TOP * p, CUTOUT_FEATHER_BOTTOM * p)
    return np.outer(ys, xs)


def _resolve(path: str | None, work_dir: Path) -> str | None:
    if not path:
        return None
    p = Path(path)
    return str(p if p.is_absolute() else work_dir / p)


def _filter_path(path: Path) -> str:
    """Путь внутри строки фильтра ffmpeg: двоеточия и кавычки экранируются."""
    return str(path).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")


_FRAME_DONE = re.compile(r"\[render\] frame (under|overlay|stage) (\d+)")


class _BrowserFeed:
    """Браузер снимает свои кадры ПАРАЛЛЕЛЬНО с конвейером ffmpeg.

    Замер 2026-11-28 (план 27.5 с, 442 кадра графики, 3 ядра): по очереди —
    браузер 34.5 с, потом конвейер 45 с. Конвейер ждёт кадр браузера, только
    когда до него дошёл, а `render.mjs` сообщает о каждом готовом кадре строкой
    `[render] frame <проход> <номер>` — файл к этому моменту уже записан.
    """

    def __init__(
        self, plan: RenderPlan, work: BrowserWork, work_dir: Path, cfg: Settings,
        on_progress: Callable[[float], None] | None,
        skia_overlays: frozenset[int] = frozenset(),
        stand_in: str | None = None,
    ) -> None:
        from src.pipeline import render as R

        self.work = work
        self.kind = {f: "under" for f in work.under} | {f: "overlay" for f in work.overlay}
        self.stage = frozenset(work.stage)
        self.dirs = {"under": work_dir / "browser-under", "overlay": work_dir / "browser-overlay",
                     "stage": work_dir / "browser-stage"}
        # Готовые кадры по (проход, номер): кадр сцены и слой поверх него — разные файлы.
        self.ready: dict[tuple[str, int], Path | None] = {}
        self.cond = threading.Condition()
        self.finished = False
        self.tail: list[str] = []
        self.on_progress = on_progress
        self.started = time.monotonic()

        # Копия ГЛУБОКАЯ: `prepare_assets` переписывает на месте пути масок
        # (`block.behind.dir`) и вставок. С мелкой копией они менялись и в
        # исходном плане, и если быстрый путь упадёт, обычный рендер искал бы
        # маски по относительному пути — титр «за головой» рисовался бы поверх лица.
        own = copy.deepcopy(plan)
        if stand_in is not None:
            # Видео ленивое (`pipeline/lazy.py`), а браузер снимает одни
            # прозрачные слои и видео не открывает: в план идёт файл нарезки —
            # только чтобы было что положить в папку задачи.
            own.video = stand_in
        # Стикеры, которые рисует Skia (`skia_layer`), браузеру не отдаются.
        # Метка — на самом элементе, а не номер: `stage_visual_assets` ниже
        # выбрасывает элементы без картинки, и номера после него съезжают.
        visuals = own.meta.get("visuals") if isinstance(own.meta, dict) else None
        if skia_overlays and isinstance(visuals, dict):
            for k, item in enumerate(visuals.get("overlays") or []):
                if k in skia_overlays and isinstance(item, dict):
                    item["_skia"] = True
        staged = R.prepare_assets(own, work_dir, cfg=cfg)
        visuals = staged.meta.get("visuals") if isinstance(staged.meta, dict) else None
        if skia_overlays and isinstance(visuals, dict):
            visuals["overlays"] = [o for o in visuals.get("overlays") or []
                                   if not (isinstance(o, dict) and o.get("_skia"))]
        req = R.RenderRequest(
            plan=staged, out=work_dir / "browser.unused.mp4", assets_dir=work_dir,
            job_key=f"{work_dir.name}-fast", crf=cfg.render_crf,
            concurrency=cfg.render_concurrency, x264_preset=cfg.render_x264_preset,
            gl=cfg.render_gl or None,
        )
        payload = json.loads(R._request_payload(req))
        passes = [
            {"layers": kind, "frames": list(frames), "dir": str(self.dirs[kind].resolve())}
            for kind, frames in (("under", work.under), ("overlay", work.overlay), ("stage", work.stage))
            if frames
        ]
        # Проход, чьи кадры нужны конвейеру раньше, идёт первым.
        payload["passes"] = sorted(passes, key=lambda p: p["frames"][0])
        payload["browserBlocks"] = list(work.blocks)
        payload["totalFrames"] = work.frames
        self.proc = subprocess.Popen(
            ["node", str(R.RENDER_CLI)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            # Своя группа процессов: снимать Node — значит снимать и его Chromium.
            **R._OWN_GROUP,
        )
        # Убит после того, как отдал все кадры: это не сбой (см. `close`).
        self.killed_when_done = False
        self.alarm = deadline(self.proc, FAST_TIMEOUT, kill=_kill_group)
        self.alarm.__enter__()
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False))
        self.proc.stdin.close()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _file(self, kind: str, frame: int) -> Path | None:
        folder = self.dirs[kind]
        ext = "png" if kind == "overlay" else "jpeg"
        top = max([*self.kind, *self.stage])
        for pad in {1, len(str(frame)), len(str(top)), len(str(top + 1))}:
            p = folder / f"element-{frame:0{pad}d}.{ext}"
            if p.exists():
                return p
        hits = [p for p in folder.glob(f"element-*.{ext}") if p.stem.split("-", 1)[1].lstrip("0") == str(frame).lstrip("0")]
        return hits[0] if hits else None

    def _read(self) -> None:
        from src.pipeline import render as R

        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            m = _FRAME_DONE.search(line)
            if m:
                kind, frame = m.group(1), int(m.group(2))
                path = self._file(kind, frame)
                with self.cond:
                    self.ready[(kind, frame)] = path
                    self.cond.notify_all()
                continue
            self.tail.append(line.rstrip())
            del self.tail[:-100]
            p = R._PROGRESS.search(line)
            if p and self.on_progress:
                self.on_progress(min(1.0, int(p.group(1)) / 100))
        self.proc.wait()
        with self.cond:
            self.finished = True
            self.cond.notify_all()

    def wait(self, frame: int, kind: str | None = None) -> Path | None:
        """Файл кадра браузера; ждёт, пока он не снят. Не снялся — None.
        `kind` — проход; без него — тот, что у кадра в `kind` (под слоем или поверх)."""
        key = (kind or self.kind[frame], frame)
        with self.cond:
            while key not in self.ready and not self.finished:
                self.cond.wait(timeout=5)
            path = self.ready.get(key)
        if path is None and self.finished:
            # Строка о кадре могла не дойти: последняя попытка — по диску.
            path = self._file(*key)
        return path

    def close(self) -> None:
        """Снять браузер. Если он отдал все кадры и только закрывает Chromium —
        дать ему выйти самому: убитый в этот момент Node возвращал ненулевой
        код, и целиком собранный ролик выбрасывался ради обычного рендера."""
        if self.proc.poll() is None:
            with self.cond:
                done = (all((k, f) in self.ready for f, k in self.kind.items())
                        and all(("stage", f) in self.ready for f in self.stage))
            if done:
                try:
                    self.proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    self.killed_when_done = True
                    _kill_group(self.proc)
            else:
                _kill_group(self.proc)
        else:
            # Node вышел, а его Chromium мог остаться: группу снимаем в любом случае.
            _kill_group(self.proc)
        self.alarm.__exit__(None, None, None)
        with suppress(Exception):
            self.proc.wait(timeout=10)
        self.reader.join(timeout=10)

    def check(self) -> None:
        if self.proc.returncode not in (0, None) and not self.killed_when_done:
            raise FastRenderError("кадры браузера не сняты:\n" + "\n".join(self.tail[-30:]))


# Сколько кадров браузера разбирать заранее: столько потоков и держит пул.
PREFETCH = 6
# Добавка к пресету x264. superfast сам по себе раздувает файл в полтора раза
# (нет mbtree); с mbtree он даёт размер и качество veryfast за половину времени.
# Замер 03.12.2026 на проде, 1331 кадр 1080×1920, crf 22: veryfast 105 с /
# 26 МБ / SSIM 0.9887; superfast 49 с / 42 МБ / 0.9909; superfast + mbtree
# 46 с / 26 МБ / 0.9884.
X264_EXTRA = {"superfast": ["-x264-params", "rc-lookahead=10:mbtree=1"]}
# На сколько кадров ленивое видео (`pipeline/lazy.py`) может оказаться короче плана.
LAZY_SHORT_FRAMES = 3
# Слой Skia: процессы (`skia_layer.LayerPool`; в потоках ему мешает GIL). Больше
# четырёх не нужно — остальные ядра заняты декодером, кодером и докраской.
# Меньше `SKIA_PROCESS_MIN` кадров слоя — считаем в этом же процессе: запуск
# процесса с numpy, OpenCV и Skia стоит дороже такого слоя.
SKIA_WORKERS = max(1, min(4, (os.cpu_count() or 2) - 1))
SKIA_PROCESS_MIN = 150
# Докраска кадров (`_Painter.paint`): потоки и сколько готовых кадров держать
# перед кодером. Кадр — 3 МБ, так что запас в 12 — это 36 МБ.
PAINT_WORKERS = max(1, min(4, (os.cpu_count() or 2) - 1))
PAINT_AHEAD = 12


def _painted(painter: "_Painter", buf: np.ndarray, frame: int, layer, tiles, stage=None) -> bytes:
    if stage is not None:
        painted = painter.paint(buf, frame, layer, painter.skia_tiles(tiles) if tiles else None, stage)
    elif tiles:
        painted = painter.paint(buf, frame, layer, painter.skia_tiles(tiles))
    else:
        painted = painter.paint(buf, frame, layer)
    return painted.tobytes()


def render_fast(
    plan: RenderPlan,
    out: str | Path,
    *,
    work_dir: str | Path,
    cfg: Settings | None = None,
    on_progress: Callable[[float], None] | None = None,
    all_captions: bool = False,
    crf: int | None = None,
    cancel: threading.Event | None = None,
) -> Path:
    """Собрать ролик: кадр — ffmpeg, свои слои — браузер. Блокирующий вызов.

    `cancel` — выставленное событие обрывает сборку между кадрами: поток из
    `asyncio.to_thread` иначе не отменить, а выкладка ждёт конца задачи.
    """
    from concurrent.futures import Future, ThreadPoolExecutor

    from src.pipeline import fit
    from src.pipeline.subs_ass import font_em_scale, write_ass

    cfg = cfg or default_settings
    work_dir = Path(work_dir)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    w, h, fps = plan.width, plan.height, plan.fps
    if w % 2 or h % 2:
        raise FastRenderError(f"кадр {w}x{h}: для yuv420p стороны должны быть чётными")
    total = max(1, _js_round(plan.duration * fps))

    from src.pipeline.lazy import ensure_real, load_lazy

    video = _resolve(plan.video, work_dir)
    audio = _resolve(plan.audio, work_dir)
    # Ленивое видео (`pipeline/lazy.py`): файла нет, кадры снимаются с исходника.
    lazy = load_lazy(video)
    if not video or (lazy is None and not Path(video).exists()):
        raise FastRenderError(f"нет видео плана: {plan.video}")

    # Обычные субтитры и стикеры рисует Skia (`skia_layer`): кадр браузера
    # стоил ~230 мс, кадр Skia — единицы миллисекунд. Не собрался слой — всё
    # как раньше, браузер.
    from src.pipeline import skia_layer

    skia_own = skia_layer.ownership(plan)
    sk = skia_layer.make_layer(plan, work_dir, cfg, total, *skia_own) if any(skia_own) else None
    if sk is None:
        skia_own = (frozenset(), frozenset())
    work = browser_work(plan, total, all_captions=all_captions, skia=skia_own)
    if lazy is not None and work.under:
        # Целые кадры браузер снимает вместе с видео — ему нужен файл.
        ensure_real(video)
        lazy = None

    # Блоки браузера и Skia libass не рисует: иначе они вышли бы дважды.
    own = set(work.blocks) | set(skia_own[0])
    simple = replace(plan, blocks=[b for i, b in enumerate(plan.blocks) if i not in own])
    font_file = cfg.fonts_dir / (plan.preset.get("font") or {}).get("file", "")
    em = font_em_scale(font_file)
    ass = write_ass(simple, work_dir / "captions.ass", em_scale=em, place=True)

    threads = ["-threads", str(cfg.ffmpeg_threads)] if cfg.ffmpeg_threads > 0 else []
    # `cover`, как у <Video objectFit="cover">: файл другой пропорции не
    # растягивается, а заполняет кадр с обрезкой краёв.
    cover = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},fps={fps}"
    if lazy is None:
        source = ["-i", video, "-map", "0:v:0", "-vf", cover]
    elif (lazy.width, lazy.height, lazy.fps) == (w, h, fps):
        source = lazy.inputs()
    else:
        source = lazy.inputs(cover, "[fit]")
    decode = [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", *threads, *source,
        "-frames:v", str(total),
        "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1",
    ]
    vf = f"subtitles='{_filter_path(ass)}':fontsdir='{_filter_path(cfg.fonts_dir)}'"
    cap = fit.render_cap(plan.duration, cfg)
    rate = (
        ["-maxrate", f"{cap.video_kbps}k", "-bufsize", f"{cap.video_kbps * 2}k"] if cap else []
    )
    audio_kbps = (cap.audio_kbps if cap and cap.audio_kbps else 192)
    audio_in = ["-i", audio] if audio else ["-i", lazy.audio if lazy is not None else video]
    encode = [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", *threads,
        "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{w}x{h}", "-r", str(fps), "-i", "pipe:0",
        *audio_in, "-map", "0:v:0", "-map", "1:a:0?",
        "-vf", vf, "-c:v", "libx264", "-preset", cfg.fast_x264_preset,
        *X264_EXTRA.get(cfg.fast_x264_preset, []),
        "-crf", str(cfg.render_crf if crf is None else crf),
        *rate, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", f"{audio_kbps}k",
        "-shortest", "-movflags", "+faststart", str(out),
    ]

    painter = _Painter(plan, total)
    size = w * h * 3 // 2
    started = time.monotonic()
    feed_extra = {"stand_in": lazy.audio} if lazy is not None else {}
    feed = (
        _BrowserFeed(plan, work, work_dir, cfg, None, skia_own[1], **feed_extra)
        if work.frames else None
    )
    pool = ThreadPoolExecutor(max_workers=PREFETCH) if feed else None
    pending: dict[int, Future] = {}
    paint_pool = ThreadPoolExecutor(max_workers=PAINT_WORKERS)
    painting: deque[Future] = deque()
    sk_frames = sk.frames() if sk is not None else set()
    # Ядра делятся между роликами, которые воркер собирает одновременно
    # (`max_concurrent_jobs`): два ролика по четыре процесса слоя на шести
    # ядрах только мешали бы друг другу.
    jobs = max(1, int(getattr(cfg, "max_concurrent_jobs", 1) or 1))
    skia_workers = max(1, SKIA_WORKERS // jobs)
    sk_pool = (
        skia_layer.LayerPool(sk, sk_frames,
                             workers=skia_workers if len(sk_frames) >= SKIA_PROCESS_MIN else 0)
        if sk is not None and sk_frames else None
    )

    stage_shots = frozenset(getattr(feed, "stage", ()) or ())
    stage_pending: dict[int, Future] = {}

    def schedule(upto: int) -> None:
        if feed is None or pool is None:
            return
        for f in range(upto, min(total, upto + PREFETCH)):
            if f in feed.kind and f not in pending:
                pending[f] = pool.submit(
                    lambda f=f: painter.prepare(feed.kind[f], feed.wait(f))
                )
            if f in stage_shots and f not in stage_pending:
                stage_pending[f] = pool.submit(
                    lambda f=f: painter.prepare("stage", feed.wait(f, "stage"))
                )

    dec = subprocess.Popen(decode, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    dec_alarm = deadline(dec, FAST_TIMEOUT)
    dec_alarm.__enter__()
    enc = subprocess.Popen(encode, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    enc_alarm = deadline(enc, FAST_TIMEOUT)
    enc_alarm.__enter__()
    errs: dict[str, bytes] = {}

    def drain(name: str, stream) -> None:  # stderr читаем сразу: полный буфер вешает ffmpeg
        errs[name] = stream.read()

    readers = [
        threading.Thread(target=drain, args=("dec", dec.stderr), daemon=True),
        threading.Thread(target=drain, args=("enc", enc.stderr), daemon=True),
    ]
    for r in readers:
        r.start()

    frame = 0
    missing = 0
    finished = False
    held: tuple[int, Any] = (-1, None)
    stage_held: tuple[int, Any] = (-1, None)
    # Байты последнего прочитанного кадра — как их отдал декодер. Буфер кадра
    # `paint` красит на месте, поэтому удерживать надо именно байты, а не буфер.
    last_raw = bytes(size)
    try:
        assert dec.stdout is not None and enc.stdin is not None
        while frame < total:
            if cancel is not None and cancel.is_set():
                raise FastRenderError("сборка отменена")
            schedule(frame)
            raw = dec.stdout.read(size)
            if len(raw) < size:
                # Видео на кадр-другой короче плана: держим последний кадр, как
                # держит его <Video> в браузере.
                if frame == 0:
                    break
                if lazy is not None and total - frame > LAZY_SHORT_FRAMES:
                    # С исходника пришло заметно меньше, чем обещало описание:
                    # это оборванный ffmpeg, а не округление — застывший хвост
                    # ролика хуже повтора сборки по файлу (`render._arender_fast`).
                    raise FastRenderError(
                        f"кадры с исходника оборвались на {frame} из {total}")
                # Свежая копия нетронутых байт: удержанный кадр рисуется с чистого
                # листа, а не поверх отрисовки прошлого кадра.
                buf = np.frombuffer(last_raw, dtype=np.uint8).copy()
            else:
                # Копия: буфер из `read` только для чтения, а полосу красим на месте.
                buf = np.frombuffer(raw, dtype=np.uint8).copy()
                last_raw = raw
            layer = None
            if frame in pending:
                layer = pending.pop(frame).result()
                if layer is None and feed is not None and feed.kind[frame] == "under":
                    missing += 1
                held = (frame, layer)
            elif frame in work.reuse:
                # Кадр слоя такой же, как снятый раньше: его разобранные
                # плоскости и кладём. Источник — всегда последний снятый кадр
                # слоя (`browser_work`), поэтому хранить больше одного незачем.
                src, kept = held
                layer = kept if src == work.reuse[frame] else None
                if src != work.reuse[frame]:
                    log.warning("кадр %d: нет снятого кадра %d — кадр без слоя", frame, work.reuse[frame])
            # Фон сцены: снятый на этом кадре или — в покое — снятый раньше.
            stage = None
            if frame in stage_pending:
                stage = stage_pending.pop(frame).result()
                stage_held = (frame, stage)
                if stage is None:
                    missing += 1
            elif frame in work.stage_reuse:
                src, kept = stage_held
                stage = kept if src == work.stage_reuse[frame] else None
                if stage is None:
                    missing += 1
                    log.warning("кадр %d: нет фона сцены с кадра %d", frame, work.stage_reuse[frame])
            # Сбой Skia не прячется: ролик без субтитров хуже обычного рендера,
            # а `render._arender_fast` на исключении соберёт его браузером.
            tiles = sk_pool.take(frame) if sk_pool is not None and frame in sk_frames else None
            # Докраска кадра — в пуле: кадры друг от друга не зависят, а cv2 и
            # numpy отпускают GIL. В один поток кодер ждал её: на ролике 59 с
            # цикл шёл 66 с при кодере в 21 с (замер 02.12.2026). В кодер кадры
            # уходят строго по порядку.
            painting.append(paint_pool.submit(_painted, painter, buf, frame, layer, tiles, stage))
            while len(painting) > PAINT_AHEAD:
                enc.stdin.write(painting.popleft().result())
            frame += 1
            if on_progress and frame % max(1, total // 50) == 0:
                on_progress(frame / total)
        while painting:
            enc.stdin.write(painting.popleft().result())
        enc.stdin.close()
        finished = True
    except BrokenPipeError:
        pass
    finally:
        # Каждый шаг уборки — свой: сбой одного не должен оставить живыми
        # остальные процессы (ffmpeg, Node с Chromium) до их двухчасовых сроков.
        with suppress(Exception):
            dec.kill()
            dec.wait(timeout=30)
        if not finished:
            # Цикл оборвался (отмена выкладкой, сбой кадра): кодер ждёт вход и
            # сам не выйдет — без этого `wait` висел бы 10 минут и прятал
            # настоящую ошибку за TimeoutExpired.
            with suppress(Exception):
                enc.stdin.close()
            with suppress(Exception):
                enc.kill()
        with suppress(Exception):
            enc.wait(timeout=600)
        dec_alarm.__exit__(None, None, None)
        enc_alarm.__exit__(None, None, None)
        for r in readers:
            r.join(timeout=5)
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
        paint_pool.shutdown(wait=False, cancel_futures=True)
        if sk_pool is not None:
            sk_pool.close()
        if feed is not None:
            feed.close()

    if feed is not None:
        feed.check()
    if frame == 0:
        raise FastRenderError(f"видео не прочиталось: {errs.get('dec', b'').decode(errors='replace')[-800:]}")
    if enc.returncode != 0 or not out.exists():
        raise FastRenderError(f"кодирование упало: {errs.get('enc', b'').decode(errors='replace')[-800:]}")
    if missing:
        log.warning("быстрый рендер: %d целых кадров браузера не снялись — там кадр ffmpeg", missing)
    seconds = time.monotonic() - started
    log.info(
        "быстрый рендер: %d кадров (браузер — %d, повтором — %d, Skia — %d: блоков %d, стикеров %d) "
        "за %.1f с (%.2fx реального времени)",
        frame, work.frames, len(work.reuse), len(sk_frames), len(skia_own[0]), len(skia_own[1]),
        seconds, seconds / max(0.001, plan.duration),
    )
    return out
