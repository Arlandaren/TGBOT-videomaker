"""Слой субтитров и стикеров без браузера: рисует Skia, как рисовал Chromium.

Зачем. В быстрой сборке (`fastrender.py`) видео, камеру и переходы уже считает
ffmpeg, а браузер снимал прозрачный слой с субтитрами и графикой. Субтитры идут
почти весь ролик, слова анимируются почти на каждом кадре, и браузеру
доставался КАЖДЫЙ кадр: замер 02.12.2026 на сервере, ролик 59 с — 1768 кадров
из 1768, 403 с рендера. Кадр браузера стоил ~230 мс при шести вкладках; тот же
кадр здесь — единицы миллисекунд на одном ядре.

Как устроено. Chromium рисует слово с `will-change: transform, opacity`
отдельным слоем: растрирует его один раз, а движение, масштаб и прозрачность
накладывает уже на готовый растр. Здесь то же самое: каждое слово (с тенью) и
каждый стикер растрируются ОДИН раз в спрайт двойной плотности, а на кадре
спрайт только ставится матрицей и гасится альфой.

Что здесь зеркало чего (числа сверяют тесты `tests/test_skia_layer.py`):

- раскладка слов — `src/core/geometry.py`: те же ширины, пробел кеглем строки,
  базовая линия строчного бокса; текст шейпит HarfBuzz (SkParagraph), ширины
  совпадают с `measure_word` до сотых пикселя;
- анимация блока и слова — `render/src/layers/Captions.tsx` и
  `render/src/style.ts`; пружина крика — `spring` из Remotion;
- правило контраста — `lookFor` из `Captions.tsx`;
- движение стикера — `overlayAt` из `render/src/visuals/motion.mjs`, вид —
  `StickerImage`/`StickerGlyph` из `Overlays.tsx`.

Из графики Skia рисует стикеры, декор (`DECOR_GLYPHS` — та же разметка SVG,
что в `Overlays.tsx`) и плашки (`chip_sprite`). Декор и плашка уходят в Skia
только без браузерных соседей на экране (`_alone`): слой Skia лежит поверх
браузерного. Каждый перенос сверяется с браузером по пикселям:
`tools/skia_parity.py`.

Чего здесь нет — такие блоки и элементы остаются браузеру (`owns_block`,
`owns_overlay`): титр, плашка-пункт, значок, стекло с размытием, уход за
голову, тема с парой шрифтов (у выделенного слова), блок без прямоугольника в
плане; из графики — маркер, фото, карта, сцены.

Выключатель — `RENDER_SKIA=0` в окружении: всё снова рисует браузер;
`RENDER_SKIA_DECOR=0`, `RENDER_SKIA_CHIP=0` — только этот вид.
"""

from __future__ import annotations

import copy
import logging
import math
import os
import re
import threading
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np

from src.core.render_plan import PlanBlock, PlanWord, RenderPlan

log = logging.getLogger(__name__)

try:  # Пакет есть не везде, а на Linux ему ещё нужны libEGL и libGL.
    import skia
    from skia import textlayout as _tl
except Exception as _e:  # noqa: BLE001 — ImportError и OSError от системных библиотек
    skia = None  # type: ignore[assignment]
    _tl = None  # type: ignore[assignment]
    _IMPORT_ERROR: Exception | None = _e
else:
    _IMPORT_ERROR = None


def available() -> bool:
    """Можно ли рисовать без браузера: пакет есть и не выключен руками."""
    if os.environ.get("RENDER_SKIA", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    if skia is None:
        log.info("Skia недоступна (%s) — субтитры рисует браузер", _IMPORT_ERROR)
        return False
    return True


def kind_enabled(kind: str) -> bool:
    """Свой выключатель у каждого вида графики, перенесённого из браузера:
    `RENDER_SKIA_DECOR=0` — декор снова рисует браузер. Откат без выкладки."""
    value = os.environ.get(f"RENDER_SKIA_{kind.upper()}", "1").strip().lower()
    return value not in ("0", "false", "no", "off")


# ============================================================ кривые (style.ts)

MIN_ANIM_FRAMES = 8


def _js_round(x: float) -> int:
    """`Math.round` из JS: половина — вверх."""
    return math.floor(x + 0.5)


def anim_frames(ms: float, fps: float) -> int:
    return max(MIN_ANIM_FRAMES, _js_round(ms / 1000 * fps))


def fade_frames(ms: float, fps: float) -> int:
    return max(1, _js_round(ms / 1000 * fps))


def _clamp01(t: float) -> float:
    return 1.0 if t >= 1 else (t if t > 0 else 0.0)


def ease_out(t: float) -> float:
    """`easeOut` из `style.ts` и `motion.mjs` — одна и та же кубика."""
    x = 1 - _clamp01(t)
    return 1 - x * x * x


def smooth_step(t: float) -> float:
    x = _clamp01(t)
    return x * x * (3 - 2 * x)


def pop_bump(q: float, rise: float = 0.45) -> float:
    if q <= 0 or q >= 1:
        return 0.0
    return smooth_step(q / rise) if q < rise else 1 - smooth_step((q - rise) / (1 - rise))


def _ramp(x: float, x0: float, x1: float) -> float:
    """`interpolate(x, [x0, x1], [0, 1], clamp)`."""
    if x1 <= x0:
        return 1.0 if x >= x1 else 0.0
    return _clamp01((x - x0) / (x1 - x0))


def anim_num(a: dict[str, Any], key: str, fallback: float) -> float:
    v = a.get(key)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else fallback


# ------------------------------------------------------------ пружина Remotion
#
# Копия `remotion/dist/cjs/spring/spring-utils.js` и `measure-spring.js`
# (Remotion 4.0.520): та же пошаговая интеграция по кадрам, тот же шаг не длиннее
# 64 мс, тот же порог 0.005 и двадцать кадров «успокоения».


def _advance(last: float, current: float, velocity: float, now: float,
             c: float, m: float, k: float) -> tuple[float, float, float]:
    t = min(now - last, 64) / 1000
    v0 = -velocity
    x0 = 1 - current
    zeta = c / (2 * math.sqrt(k * m))
    omega0 = math.sqrt(k / m)
    if zeta < 1:
        omega1 = omega0 * math.sqrt(1 - zeta**2)
        sin1, cos1 = math.sin(omega1 * t), math.cos(omega1 * t)
        env = math.exp(-zeta * omega0 * t)
        frag = env * (sin1 * ((v0 + zeta * omega0 * x0) / omega1) + x0 * cos1)
        pos = 1 - frag
        vel = zeta * omega0 * frag - env * (cos1 * (v0 + zeta * omega0 * x0) - omega1 * x0 * sin1)
    else:
        env = math.exp(-omega0 * t)
        pos = 1 - env * (x0 + (v0 + omega0 * x0) * t)
        vel = env * (v0 * (t * omega0 - 1) + t * x0 * omega0 * omega0)
    return now, pos, vel


@lru_cache(maxsize=4096)
def spring_calc(frame: float, fps: float, c: float, m: float, k: float) -> float:
    last, current, velocity = 0.0, 0.0, 0.0
    fc = max(0.0, frame)
    rest = fc % 1
    for f in range(math.floor(fc) + 1):
        last, current, velocity = _advance(last, current, velocity, f / fps * 1000, c, m, k)
    if rest > 0:
        last, current, velocity = _advance(last, current, velocity, fc / fps * 1000, c, m, k)
    return current


@lru_cache(maxsize=64)
def measure_spring(fps: float, c: float, m: float, k: float, threshold: float = 0.005) -> int:
    frame = 0
    diff = abs(spring_calc(frame, fps, c, m, k) - 1)
    while diff >= threshold:
        frame += 1
        diff = abs(spring_calc(frame, fps, c, m, k) - 1)
    finished = frame
    i = 0
    while i < 20:
        frame += 1
        diff = abs(spring_calc(frame, fps, c, m, k) - 1)
        if diff >= threshold:
            i = 0
            finished = frame + 1
        i += 1
    return finished


def spring(frame: float, fps: float, c: float, m: float, k: float, duration: int) -> float:
    """`spring({frame, fps, config, durationInFrames})`, from 0 to 1."""
    natural = measure_spring(fps, c, m, k)
    if duration and frame > duration:
        return 1.0
    return spring_calc(frame / (duration / natural), fps, c, m, k)


def spring_frames(fps: float, c: float, m: float, k: float) -> int:
    return max(MIN_ANIM_FRAMES, measure_spring(fps, c, m, k))


# ============================================================ контраст (Captions.tsx)


def _channels(hex_color: str) -> tuple[float, float, float]:
    v = hex_color.lstrip("#")
    if len(v) == 3:
        v = "".join(ch * 2 for ch in v)
    return int(v[0:2], 16) / 255, int(v[2:4], 16) / 255, int(v[4:6], 16) / 255


def _to_hex(rgb: tuple[float, float, float]) -> str:
    return "#" + "".join(f"{_js_round(_clamp01(c) * 255):02x}" for c in rgb)


def _to_linear(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _to_srgb(lum: float) -> float:
    return lum * 12.92 if lum <= 0.0031308 else 1.055 * lum ** (1 / 2.4) - 0.055


def _luminance(hex_color: str) -> float:
    r, g, b = (_to_linear(c) for c in _channels(hex_color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _ratio(a: float, b: float) -> float:
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


def _mix(a: str, b: str, t: float) -> str:
    ca, cb = _channels(a), _channels(b)
    return _to_hex(tuple(ca[i] + (cb[i] - ca[i]) * t for i in range(3)))  # type: ignore[arg-type]


def _panel_opacity_for(bg: float, panel: float, text: float, min_ratio: float) -> float:
    target = (text + 0.05) / min_ratio - 0.05 if text > panel else min_ratio * (text + 0.05) - 0.05
    src, dst = _to_srgb(_clamp01(bg)), _to_srgb(_clamp01(panel))
    if abs(dst - src) < 1e-6:
        return 0.0
    return _clamp01((_to_srgb(_clamp01(target)) - src) / (dst - src))


def look_for(preset: dict[str, Any], bg_luma: float | None) -> tuple[float, str]:
    """`lookFor`: прозрачность заслонки панели и цвет обычного слова под фоном."""
    panel, colors = preset["panel"], preset["colors"]
    base = (float(panel.get("opacity", 0.0)), colors["active"])
    rule = preset.get("contrast") or {}
    if not rule.get("enabled") or bg_luma is None or not math.isfinite(bg_luma):
        return base
    span = rule["luma_light"] - rule["luma_dark"]
    if span > 1e-6:
        t = _clamp01((bg_luma - rule["luma_dark"]) / span)
    else:
        t = 1.0 if bg_luma > rule["luma_dark"] else 0.0
    styled = _mix(rule["text_dark"], rule["text_light"], t)
    styled_opacity = rule["panel_opacity_dark"] + (
        rule["panel_opacity_light"] - rule["panel_opacity_dark"]) * t
    panel_luma = _luminance(panel["color"])
    enabled = bool(panel.get("enabled", True))

    def under(opacity: float) -> float:
        if not enabled:
            return _clamp01(bg_luma)
        s = _to_srgb(_clamp01(bg_luma))
        return _to_linear(s + (_to_srgb(panel_luma) - s) * opacity)

    def attempt(text: str) -> tuple[float, str, float]:
        lum = _luminance(text)
        opacity = styled_opacity
        if enabled and _ratio(lum, under(opacity)) < rule["min_ratio"]:
            opacity = max(opacity, _panel_opacity_for(bg_luma, panel_luma, lum, rule["min_ratio"]))
        opacity = _clamp01(opacity)
        return opacity, text, _ratio(lum, under(opacity))

    stylish = attempt(styled)
    if stylish[2] >= rule["min_ratio"]:
        return stylish[0], stylish[1]
    best = stylish
    for cand in (attempt(rule["text_dark"]), attempt(rule["text_light"])):
        if cand[2] > best[2]:
            best = cand
    return best[0], best[1]


# ============================================================ движение стикера (motion.mjs)

POP_FROM = 0.6
POP_OVERSHOOT = 0.03
POP_PEAK_AT = 0.6
POP_FADE = 0.4
POP_OUT = 0.86
SPIN_DEG = {"sticker": 16, "photo": 7, "map": 7, "chip": 5}
SLIDE_RATIO = 0.5
SLIDE_MIN_PX = 24
SLIDE_MAX_PX = 120
FLOAT_PERIOD_S = 2.6
FLOAT_SWAY_DEG = 1.6
SIDE_RATIO = 0.9
SIDE_MIN_PX = 60
SIDE_MAX_PX = 320
SIDE_FADE = 0.5
DROP_RATIO = 1.2
DROP_MIN_PX = 80
DROP_MAX_PX = 260
DROP_FADE = 0.3
DROP_FALL = 0.7
DROP_HOP = 0.08
STAMP_FROM = 1.6
STAMP_FADE = 0.35
WIPE_FADE = 0.2
TAU = math.pi * 2
# Знаки декора (`markAt`, `markDelay` в `motion.mjs`).
MARK_STAGGER_S = 0.09
MARK_FROM = 0.3
MARK_OUT = 0.55
MARK_BACK = 2.6
MARK_FADE = 2.5
MARK_TWIST_DEG = 22
MARK_PERIOD_S = 2.6
MARK_FLOAT_RATIO = 0.06
MARK_DRIFT_RATIO = 0.045
MARK_SWAY_DEG = 5


def _num(v: Any) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if math.isfinite(x) else 0.0


def _overlay_frames(n: Any) -> int:
    """`animFrames` из `motion.mjs`: число плана, но не меньше порога."""
    return max(MIN_ANIM_FRAMES, _js_round(_num(n)))


def _pop_scale(t: float) -> float:
    if t >= 1:
        return 1.0
    if t <= 0:
        return POP_FROM
    peak = 1 + POP_OVERSHOOT
    if t < POP_PEAK_AT:
        return POP_FROM + (peak - POP_FROM) * math.sin((t / POP_PEAK_AT) * (math.pi / 2))
    return 1 + POP_OVERSHOOT * (1 - smooth_step((t - POP_PEAK_AT) / (1 - POP_PEAK_AT)))


def _rect_size(o: dict[str, Any]) -> tuple[float, float]:
    r = o.get("rect") or {}
    return _num(r.get("width")), _num(r.get("height"))


def _spin_of(o: dict[str, Any]) -> float:
    amount = SPIN_DEG.get(o.get("kind"), 0)
    if not amount:
        return 0.0
    rest = _num(o.get("rotate"))
    if o.get("kind") == "chip" and rest == 0:
        return 0.0
    if rest != 0:
        return amount if rest > 0 else -amount
    return -amount if (math.floor(_num(o.get("seed"))) & 1) == 0 else amount


def _phase_of(seed: Any) -> float:
    v = _num(seed) * 0.6180339887498949
    return v - math.floor(v)


def _drop_lift(t: float) -> float:
    if t >= 1:
        return 0.0
    if t <= 0:
        return 1.0
    if t < DROP_FALL:
        u = t / DROP_FALL
        return 1 - u * u
    return DROP_HOP * math.sin(math.pi * ((t - DROP_FALL) / (1 - DROP_FALL)))


def overlay_at(o: dict[str, Any], frame: int, fps: float) -> dict[str, float | bool]:
    """`overlayAt`: видимость, альфа, масштаб, сдвиг и полный угол элемента."""
    rest = _num(o.get("rotate"))
    f0 = _js_round(_num(o.get("start")) * fps)
    f1 = _js_round(_num(o.get("end")) * fps)
    if not (f0 < frame < f1):
        return {"visible": False, "opacity": 0.0, "scale": 1.0, "dx": 0.0, "dy": 0.0, "rotate": rest}
    t = _clamp01((frame - f0) / _overlay_frames(o.get("in_frames")))
    q = _clamp01((f1 - frame) / _overlay_frames(o.get("out_frames")))
    gone = 1 - q
    opacity = min(smooth_step(t), smooth_step(q))
    scale, dx, dy, rotate = 1.0, 0.0, 0.0, rest
    anim = o.get("anim")
    w, h = _rect_size(o)
    if anim == "pop":
        opacity = min(smooth_step(t / POP_FADE), smooth_step(q))
        scale = _pop_scale(t) * (1 - (1 - POP_OUT) * gone * gone)
        rotate += _spin_of(o) * (1 - ease_out(t))
    elif anim == "slide":
        px = min(SLIDE_MAX_PX, max(SLIDE_MIN_PX, h * SLIDE_RATIO))
        opacity = min(smooth_step(t / 0.6), smooth_step(q))
        dy = px * (1 - ease_out(t)) - px * 0.5 * gone * gone
    elif anim in ("from_left", "from_right"):
        side = -1 if anim == "from_left" else 1
        px = min(SIDE_MAX_PX, max(SIDE_MIN_PX, w * SIDE_RATIO))
        opacity = min(smooth_step(t / SIDE_FADE), smooth_step(q))
        dx = side * px * (1 - ease_out(t)) + side * px * 0.4 * gone * gone
        rotate += _spin_of(o) * 0.5 * (1 - ease_out(t))
    elif anim == "drop":
        px = min(DROP_MAX_PX, max(DROP_MIN_PX, h * DROP_RATIO))
        opacity = min(smooth_step(t / DROP_FADE), smooth_step(q))
        dy = -px * _drop_lift(t) - px * 0.25 * gone * gone
    elif anim == "stamp":
        opacity = min(smooth_step(t / STAMP_FADE), smooth_step(q))
        scale = (1 + (STAMP_FROM - 1) * (1 - ease_out(t))) * (1 - (1 - POP_OUT) * gone * gone)
    elif anim == "wipe":
        opacity = min(smooth_step(t / WIPE_FADE), smooth_step(q))
    amplitude = _num(o.get("float_px"))
    if amplitude > 0:
        seconds = (frame - f0) / fps
        phase = _phase_of(o.get("seed"))
        envelope = smooth_step(t)

        def swing(period: float, shift: float) -> float:
            return envelope * math.sin(TAU * (seconds / period + shift))

        dy += amplitude * swing(FLOAT_PERIOD_S, phase)
        dx += amplitude * 0.35 * swing(FLOAT_PERIOD_S * 1.37, phase * 1.7)
        rotate += FLOAT_SWAY_DEG * swing(FLOAT_PERIOD_S * 1.2, phase + 0.25)
    return {"visible": opacity > 0, "opacity": opacity, "scale": scale, "dx": dx, "dy": dy,
            "rotate": rotate}


def mark_delay(o: dict[str, Any], index: int, fps: float) -> int:
    """`markDelay`: знаки проступают по очереди, но все успевают до ухода."""
    count = len(o.get("marks") or [])
    if count < 2 or index <= 0:
        return 0
    life = _js_round(_num(o.get("end")) * fps) - _js_round(_num(o.get("start")) * fps)
    room = life - _overlay_frames(o.get("in_frames")) - _overlay_frames(o.get("out_frames"))
    fits = math.floor(max(0, room) / (count - 1))
    return min(_js_round(MARK_STAGGER_S * fps), fits) * index


def mark_at(o: dict[str, Any], index: int, frame: int, fps: float) -> dict[str, float | bool]:
    """`markAt`: знак декора — со своей задержкой вылетает из точки
    (`from_x`, `from_y`), перелетает размер и садится с доворотом, потом плывёт
    вверх и покачивается со своей фазой. `rotate` — полный угол."""
    marks = o.get("marks") or []
    mark = marks[index] if 0 <= index < len(marks) else None
    rest = _num(mark.get("rotate")) if mark else 0.0
    f0 = _js_round(_num(o.get("start")) * fps)
    f1 = _js_round(_num(o.get("end")) * fps)
    begin = f0 + mark_delay(o, index, fps)
    if not mark or not (begin < frame < f1):
        return {"visible": False, "opacity": 0.0, "scale": 1.0, "dx": 0.0, "dy": 0.0, "rotate": rest}
    t = _clamp01((frame - begin) / _overlay_frames(o.get("in_frames")))
    q = _clamp01((f1 - frame) / _overlay_frames(o.get("out_frames")))
    gone = 1 - q
    fade = min(smooth_step(t * MARK_FADE), smooth_step(q))
    opacity = _num(mark.get("opacity")) * fade
    u = t - 1
    back = 1 + (MARK_BACK + 1) * u * u * u + MARK_BACK * u * u
    scale = (1 - (1 - MARK_FROM) * (1 - back)) * (1 - (1 - MARK_OUT) * gone * gone)
    away = 1 - ease_out(t)
    twist = (1 if index % 2 else -1) * MARK_TWIST_DEG * away
    seconds = (frame - f0) / fps
    size = _num(mark.get("size"))
    phase = _num(mark.get("phase"))
    wave = size * MARK_FLOAT_RATIO
    lived = (frame - begin) / fps
    return {
        "visible": opacity > 0,
        "opacity": opacity,
        "scale": scale,
        "dx": (_num(mark.get("from_x")) * away
               + wave * 0.6 * math.cos(TAU * (seconds / (MARK_PERIOD_S * 1.3) + phase))),
        "dy": (_num(mark.get("from_y")) * away
               + wave * math.sin(TAU * (seconds / MARK_PERIOD_S + phase))
               - size * MARK_DRIFT_RATIO * lived),
        "rotate": (rest + twist
                   + MARK_SWAY_DEG * math.sin(TAU * (seconds / (MARK_PERIOD_S * 0.9) + phase))),
    }


def count_at(o: dict[str, Any], frame: int, fps: float) -> int | None:
    """`countAt`: число счётчика плашки на кадре или None — счёта нет или он добежал."""
    count = o.get("count")
    if not isinstance(count, dict) or not (_num(count.get("value")) > 0):
        return None
    f0 = _js_round(_num(o.get("start")) * fps)
    frames = _overlay_frames(count.get("frames"))
    if frame >= f0 + frames:
        return None
    value = math.floor(_num(count.get("value")))
    floor = 10 ** (len(str(value)) - 1)
    t = (frame - f0) / frames
    return max(floor, min(value, _js_round(floor + (value - floor) * ease_out(t))))


def counted_words(words: list[str], o: dict[str, Any], value: int | None) -> list[str]:
    """`countedWords`: цифры числа заменены текущим значением, остальное как было."""
    count = o.get("count")
    if value is None or not isinstance(count, dict):
        return list(words)
    digits = str(value)
    first, last = int(_num(count.get("first"))), int(_num(count.get("last")))
    out = []
    for i, word in enumerate(words):
        m = re.match(r"^(\D*)(\d+)(\D*)$", word) if first <= i <= last else None
        if not m:
            out.append(word)
            continue
        taken, digits = digits[: len(m.group(2))], digits[len(m.group(2)):]
        out.append(f"{m.group(1)}{taken.rjust(len(m.group(2)), '0')}{m.group(3)}")
    return out


# ============================================================ что рисует Skia


def _accent_font(preset: dict[str, Any]) -> Any:
    return preset.get("accent_font")


# Вторые шрифты, которые Skia набирает так же, как браузер: в них НЕТ
# контекстных замен (`calt`), а только их браузеру и приходится выключать
# (`ACCENT_FONT_FEATURES` в `Captions.tsx`) — отсюда выключить их нечем. Список
# сверен с таблицей GSUB каждого файла (`tests/test_skia_layer.py`).
SKIA_ACCENT_FONTS = frozenset({"Oswald-SemiBold.ttf", "Unbounded-ExtraBold.ttf"})


def _accent_drawn(preset: dict[str, Any]) -> bool:
    """Второй шрифт темы есть, и Skia умеет им рисовать."""
    accent = _accent_font(preset)
    return isinstance(accent, dict) and accent.get("file") in SKIA_ACCENT_FONTS


def _accented(w: PlanWord) -> bool:
    return w.emphasis in ("accent", "shout")


def owns_block(plan: RenderPlan, b: PlanBlock) -> bool:
    """Блок, который Skia рисует так же, как браузер."""
    if b.rect is None or not b.lines:
        return False
    # Титр за головой рисует браузер (у титра своя вёрстка), обычный блок за
    # головой — здесь: маска кадра ложится на готовый слой блока (`_mask`).
    if b.title_card or b.pill is not None or b.icon is not None:
        return False
    if b.panel:
        return False
    if _accent_font(plan.preset) and not _accent_drawn(plan.preset) and any(
        _accented(w) for line in b.lines for w in line
    ):
        # Выделенное слово второго шрифта набрано с `font-feature-settings:
        # "calt" 0`, а управлять функциями шрифта отсюда нечем. Шрифты без
        # контекстных замен (`SKIA_ACCENT_FONTS`) рисуются как у браузера.
        return False
    return True


def owns_overlay(o: dict[str, Any]) -> bool:
    """Элемент графики, который Skia рисует так же, как браузер: стикер и декор."""
    if o.get("behind"):
        return False
    kind = o.get("kind")
    if kind == "sticker":
        return bool(o.get("asset") or o.get("emoji"))
    if kind == "decor" and kind_enabled("decor"):
        return o.get("glyph") in DECOR_GLYPHS and bool(o.get("marks"))
    if kind == "chip" and kind_enabled("chip"):
        return _chip_drawable(o)
    return False


_HEX = re.compile(r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _chip_drawable(o: dict[str, Any]) -> bool:
    """Плашка, которую Skia рисует так же, как `Chip` в `Overlays.tsx`.

    Остаются браузеру: маркер (заливка выезжает слоем `scaleX`), второй шрифт
    темы (`calt` 0 — функциями шрифта отсюда не управлять), цвета не `#RRGGBB`
    (`tint` отдаёт такие браузеру как есть) и значок без цветного шрифта.
    """
    if o.get("anim") == "wipe" or o.get("font") == "accent":
        return False
    if not [w for w in o.get("words") or [] if str(w).strip()]:
        return False
    w, h = _rect_size(o)
    if w <= 0 or h <= 0:
        return False
    for key in ("color", "fill", "border_color"):
        value = o.get(key)
        if value and not _HEX.match(str(value)):
            return False
    if o.get("emoji") and _num(o.get("emoji_box")) > 0:
        from src.core.config import settings as default_settings

        if not Path(default_settings.emoji_font).exists():
            return False
    return True


# Виды графики, перенесённые из браузера: им нужен `_alone` (стикеры были в
# Skia раньше и так и остались).
MOVED_KINDS = ("decor", "chip")

# Запас ко времени соседа браузера: блок субтитров уходит ещё после `end`, а
# элемент — с хвостом анимации.
BROWSER_NEIGHBOUR_PAD_S = 0.6


def _browser_spans(plan: RenderPlan, blocks: frozenset[int], overlays: frozenset[int]
                   ) -> list[tuple[float, float]]:
    """Когда на экране есть что-то, что рисует браузер: элементы графики не
    Skia, блоки субтитров не Skia, вставки b-roll и сцены."""
    spans: list[tuple[float, float]] = []
    for k, o in enumerate(overlay_items(plan)):
        if k not in overlays:
            spans.append((_num(o.get("start")), _num(o.get("end"))))
    for i, b in enumerate(plan.blocks):
        if i not in blocks:
            spans.append((float(b.start), float(b.end)))
    for item in plan.broll:
        if item.asset:
            spans.append((float(item.start), float(item.end)))
    visuals = plan.meta.get("visuals") if isinstance(plan.meta, dict) else None
    for scene in (visuals or {}).get("scenes") or []:
        if isinstance(scene, dict):
            spans.append((_num(scene.get("start")), _num(scene.get("end"))))
    return spans


def _alone(o: dict[str, Any], spans: list[tuple[float, float]]) -> bool:
    """Элемент не встречается на экране с тем, что рисует браузер.

    Слой Skia ложится ПОВЕРХ слоя браузера (`fastrender._Painter.paint`), а в
    `Reel.tsx` декор лежит под плашками, вставками и субтитрами. Пока рядом нет
    ничего браузерного, порядок слоёв не виден; встретились — элемент остаётся
    браузеру целиком, и кадр выходит ровно прежним.
    """
    pad = BROWSER_NEIGHBOUR_PAD_S
    a0, a1 = _num(o.get("start")) - pad, _num(o.get("end")) + pad
    return not any(s0 < a1 and a0 < s1 for s0, s1 in spans)


def overlay_items(plan: RenderPlan) -> list[dict[str, Any]]:
    visuals = plan.meta.get("visuals") if isinstance(plan.meta, dict) else None
    items = visuals.get("overlays") if isinstance(visuals, dict) else None
    return [o for o in items or [] if isinstance(o, dict)]


def ownership(plan: RenderPlan) -> tuple[frozenset[int], frozenset[int]]:
    """Номера блоков и элементов `visuals.overlays`, которые рисует Skia."""
    if not available():
        return frozenset(), frozenset()
    blocks = frozenset(i for i, b in enumerate(plan.blocks) if owns_block(plan, b))
    items = overlay_items(plan)
    overlays = frozenset(i for i, o in enumerate(items) if owns_overlay(o))
    # Декор — только без браузерных соседей (`_alone`). Соседи считаются от
    # уже отобранного: отданный браузеру декор сам становится соседом, поэтому
    # круг повторяется, пока выбор не перестанет меняться.
    while True:
        spans = _browser_spans(plan, blocks, overlays)
        keep = frozenset(i for i in overlays
                         if items[i].get("kind") not in MOVED_KINDS or _alone(items[i], spans))
        if keep == overlays:
            return blocks, overlays
        overlays = keep


# ============================================================ раскладка блока


def _ns(value: Any) -> Any:
    """Словарь пресета → объект с атрибутами: так его читает `geometry`."""
    if isinstance(value, dict):
        return SimpleNamespace(**{k: _ns(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_ns(v) for v in value]
    return value


def register_preset(preset: dict[str, Any], b: PlanBlock) -> dict[str, Any]:
    """Пресет, которым нарисован ЭТОТ блок: тема или её тихий регистр.

    Копия `registerOf` из `Captions.tsx` для тихого регистра (STYLE_PLAN
    §1.4.1): мелкий кегль, свои отступ и межстрочие, выключка, панель по флагу
    регистра, выделений нет. Место блока у левого края уже в его прямоугольнике
    (`Quiet.left_x`), здесь его считать не нужно. Титр и плашка — другие
    регистры, их рисует браузер (`owns_block`).
    """
    quiet = (preset.get("caption") or {}).get("quiet")
    if not b.quiet or not isinstance(quiet, dict) or not quiet.get("enabled"):
        return preset
    panel = preset["panel"]
    geometry = preset.get("geometry") or {}
    return {
        **preset,
        "accent_font": None,
        "font": {**preset["font"], "size": quiet["font_size"]},
        "caption": {**preset["caption"], "margin": quiet["margin"],
                    "line_height": quiet["line_height"], "align": quiet["align"]},
        "panel": {**panel, "enabled": bool(quiet.get("panel")) and bool(panel.get("enabled", True))},
        "geometry": {**geometry, "max_line_width_ratio":
                     quiet.get("max_line_width_ratio") or geometry.get("max_line_width_ratio")},
        "animation": {**preset["animation"], "accent_scale": 1, "shout_scale": 1},
    }


def _word_size(w: PlanWord, preset: dict[str, Any]) -> float:
    if w.size and w.size > 0:
        return float(w.size)
    a = preset["animation"]
    accent = _accent_font(preset)
    own = float(accent.get("scale", 1.0)) if isinstance(accent, dict) else 1.0
    base = float(preset["font"]["size"])
    if w.emphasis == "accent":
        return base * float(a["accent_scale"]) * own
    if w.emphasis == "shout":
        return base * float(a["shout_scale"]) * own
    return base


@dataclass(slots=True)
class _WordBox:
    word: PlanWord
    x: float  # левый край бокса слова (inline-block) в кадре, без анимации
    top: float
    width: float
    height: float  # кегль × межстрочие — бокс слова
    size: float
    baseline: float  # от верха бокса до базовой линии


@dataclass(slots=True)
class _BlockLayout:
    index: int
    block: PlanBlock
    x: float
    y: float
    width: float
    height: float
    words: list[_WordBox]
    panel_opacity: float
    neutral: str
    colors: dict[str, str]
    start: int
    end: int
    tail: int
    preset: dict[str, Any]  # пресет регистра блока (`register_preset`)


def _block_out_frames(preset: dict[str, Any], fps: float) -> int:
    a = preset["animation"]
    return anim_frames(max(float(a["block_out_ms"]), anim_num(a, "block_overlap_min_ms", 220)), fps)


def layout_block(plan: RenderPlan, index: int) -> _BlockLayout:
    """Где стоит каждое слово блока — теми же числами, что мерил Python."""
    from src.core import geometry as G

    b = plan.blocks[index]
    preset = register_preset(plan.preset, b)
    ns = _ns(preset)
    metrics = G.metrics_for(ns)
    fps = plan.fps
    font = preset["font"]
    fs = float(font["size"])
    ls = float(font.get("letter_spacing") or 0.0)
    ws = float(font.get("word_spacing") or 0.0)
    lh = float(preset["caption"]["line_height"])
    panel = preset["panel"]
    enabled = bool(panel.get("enabled", True))
    bw = float(panel.get("border_width") or 0.0) if enabled else 0.0
    pad_x = float(panel.get("padding_x") or 0.0) + bw if enabled else 0.0
    pad_y = float(panel.get("padding_y") or 0.0) + bw if enabled else 0.0
    half = (metrics.ascender + metrics.descender) / (2 * metrics.units_per_em)
    # Второй шрифт темы: у выделенного слова свои ширины и своя базовая линия.
    # Регистр блока без него (тихий, плашка) приходит с `accent_font: None`.
    own = G.load_metrics(_accent_font(preset)["file"]) if _accent_drawn(preset) else None
    own_half = (own.ascender + own.descender) / (2 * own.units_per_em) if own else half
    rect = b.rect
    assert rect is not None
    content_w = rect.width - 2 * pad_x
    align_left = preset["caption"].get("align") == "left"

    words: list[_WordBox] = []
    y = rect.y + pad_y
    gap = G.line_gap(ns)
    for li, line in enumerate(l for l in b.lines if l):
        sizes = [_word_size(w, preset) for w in line]
        texts = [f"{w.text} {w.emoji}" if w.emoji else w.text for w in line]
        faces = [own if own is not None and _accented(w) else None for w in line]
        widths = [
            G.measure_word(t, s, metrics=f or metrics, letter_spacing=ls, spacing_size=fs,
                           word_spacing=ws)
            for t, s, f in zip(texts, sizes, faces)
        ]
        space = G.space_width(G.line_size(sizes), metrics=metrics, letter_spacing=ls,
                              word_spacing=ws)
        line_w = sum(widths) + space * (len(line) - 1)
        if any(faces):
            # Строка двух шрифтов: подъём над базовой линией берёт то слово, у
            # которого он выше, — тем же правилом, что `G.line_box_height`.
            line_h = G.line_box_height(sizes, ns, metrics=metrics, fonts=faces)
            rise = max(
                [fs * (lh / 2 + half)]
                + [s * (lh / 2 + (own_half if f else half)) for s, f in zip(sizes, faces)]
            )
        else:
            line_h = G.line_box_height(sizes, ns, metrics=metrics)
            rise = G.line_rise(sizes, ns, metrics=metrics)  # от верха строки до базовой линии
        if li:
            y += gap
        x = rect.x + pad_x + (0.0 if align_left else (content_w - line_w) / 2)
        base = y + rise
        for w, s, width, f in zip(line, sizes, widths, faces):
            word_rise = s * (lh / 2 + (own_half if f else half))
            words.append(_WordBox(w, x, base - word_rise, width, s * lh, s, word_rise))
            x += width + space
        y += line_h

    ink = b.ink
    colors = dict(preset["colors"])
    if ink:
        colors.update(active=ink["text"], past=ink["text"], ghost=ink["text"],
                      accent=ink["accent"], shout=ink["accent"],
                      outline=ink.get("outline", colors.get("outline")),
                      shadow=ink.get("shadow", colors.get("shadow")))
        opacity, neutral = float(panel.get("opacity", 0.0)), colors["active"]
    else:
        opacity, neutral = look_for(preset, b.bg_luma)
    return _BlockLayout(
        index=index, block=b, x=rect.x, y=rect.y, width=rect.width, height=rect.height,
        words=words, panel_opacity=opacity if enabled else 0.0, neutral=neutral, colors=colors,
        start=_js_round(b.start * fps), end=_js_round(b.end * fps),
        # Хвост — по теме, не по регистру: так его считает и `Captions` (`tail`).
        tail=_block_out_frames(plan.preset, fps), preset=preset,
    )


# ============================================================ спрайты
#
# Растр — Skia (шейпинг HarfBuzz, цветные эмодзи, размытие), один раз на слово
# и стикер. Движение на кадре — OpenCV: в сборке skia-python 144 наложение
# картинки с поворотом или масштабом идёт медленным путём (28 мс против 1 мс у
# `cv2.warpAffine`, замер 02.12.2026), а сам Chromium делает то же самое —
# растр слоя `will-change` один, дальше его двигает компоновщик билинейно.


def _color4(hex_color: str, alpha: float = 1.0) -> Any:
    r, g, b = _channels(hex_color)
    return skia.Color4f(r, g, b, max(0.0, min(1.0, alpha)))


def _shadows(preset: dict[str, Any]) -> list[tuple[float, float, float, float]]:
    """`softShadow`: (сдвиг x, сдвиг y, радиус размытия CSS, альфа), сверху вниз."""
    s = float(preset["font"]["size"])
    # Плотность тени темы (`caption.shadow_strength`) — как в `softShadow`.
    k = float((preset.get("caption") or {}).get("shadow_strength") or 1.0)
    return [
        (0, 0, _js_round(s * 0.07), min(1.0, 0.5 * k)),
        (0, max(1, _js_round(s * 0.012)), _js_round(s * 0.03), min(1.0, 0.55 * k)),
        (0, _js_round(s * 0.05), _js_round(s * 0.1), min(1.0, 0.42 * k)),
        (0, _js_round(s * 0.11), _js_round(s * 0.26), min(1.0, 0.3 * k)),
    ]


# Радиус свечения выделенного слова, доля его кегля (`GLOW_RADIUS` в
# `Captions.tsx`).
GLOW_RADIUS = 0.2


def _glow(preset: dict[str, Any], word: PlanWord, size: float, color: str) -> tuple[float, float]:
    """Свечение слова его цветом, как `wordShadow` в `Captions.tsx`: (радиус
    размытия CSS, прозрачность) или (0, 0), если слову свечения не положено."""
    glow = float((preset.get("caption") or {}).get("accent_glow") or 0.0)
    if glow <= 0 or not _accented(word) or not _HEX.match(str(color)):
        return 0.0, 0.0
    return float(_js_round(size * GLOW_RADIUS)), min(1.0, glow)


class _Fonts:
    """Шрифт субтитра и цветной шрифт эмодзи в одной коллекции SkParagraph."""

    def __init__(self, caption_file: Path, emoji_file: Path,
                 accent_file: Path | None = None) -> None:
        self.caption = skia.Typeface.MakeFromData(skia.Data.MakeFromFileName(str(caption_file)))
        if self.caption is None:
            raise RuntimeError(f"шрифт {caption_file} не читается")
        self.emoji = (
            skia.Typeface.MakeFromData(skia.Data.MakeFromFileName(str(emoji_file)))
            if Path(emoji_file).exists() else None
        )
        # Второй шрифт темы — выделенному слову. Не прочитался — слово выйдет
        # шрифтом строки, как у браузера без `accentFontUrl`.
        self.accent = (
            skia.Typeface.MakeFromData(skia.Data.MakeFromFileName(str(accent_file)))
            if accent_file is not None and Path(accent_file).exists() else None
        )
        provider = _tl.TypefaceFontProvider()
        provider.registerTypeface(self.caption, "ReelbotCaption")
        if self.accent is not None:
            provider.registerTypeface(self.accent, "ReelbotAccent")
        if self.emoji is not None:
            provider.registerTypeface(self.emoji, "ReelbotEmoji")
        self.collection = _tl.FontCollection()
        self.collection.setDefaultFontManager(provider)
        self.unicode = skia.Unicode.ICU_Make()
        self.provider = provider  # держим ссылку: коллекция её не владеет
        # SkParagraph и шрифты — не для нескольких потоков разом.
        self.lock = threading.Lock()

    def paragraph(self, text: str, size: float, *, paint: Any, letter_px: float = 0.0,
                  word_px: float = 0.0,
                  families: tuple[str, ...] = ("ReelbotCaption", "ReelbotEmoji"),
                  line_height: float | None = None, accent: bool = False) -> Any:
        own = self.accent if accent else None
        if own is not None:
            families = ("ReelbotAccent", *(f for f in families if f != "ReelbotCaption"))
        ts = _tl.TextStyle()
        ts.setFontFamilies(list(families))
        ts.setFontSize(size)
        ts.setFontStyle((own or self.caption).fontStyle())
        ts.setLetterSpacing(letter_px)
        ts.setWordSpacing(word_px)
        ts.setForegroundPaint(paint)
        if line_height is not None:
            ts.setHeight(line_height)
            ts.setHeightOverride(True)
            ts.setHalfLeading(True)
        ps = _tl.ParagraphStyle()
        ps.setTextStyle(ts)
        builder = _tl.ParagraphBuilder(ps, self.collection, self.unicode)
        builder.pushStyle(ts)
        builder.addText(text)
        p = builder.Build()
        p.layout(100000)
        return p


@dataclass(slots=True)
class Sprite:
    """Растр с запасом под тень: Y'CbCrA с умноженной альфой, uint8 (`_to_u8`).

    `density` — пикселей растра на пиксель кадра; `(ox, oy)` — где лежит его
    левый верхний угол в координатах объекта (бокса слова, прямоугольника
    стикера), в пикселях кадра.
    """

    pixels: np.ndarray
    ox: float
    oy: float
    density: float = 1.0


def _new_surface(w: float, h: float, density: float) -> tuple[Any, Any]:
    surface = skia.Surface(max(1, math.ceil(w * density)), max(1, math.ceil(h * density)))
    canvas = surface.getCanvas()
    canvas.clear(skia.ColorTRANSPARENT)
    canvas.scale(density, density)
    return surface, canvas


def _pixels(surface: Any) -> np.ndarray:
    return np.ascontiguousarray(surface.makeImageSnapshot().toarray(
        colorType=skia.ColorType.kRGBA_8888_ColorType, alphaType=skia.AlphaType.kPremul_AlphaType))


def _premul(rgba: np.ndarray) -> np.ndarray:
    return rgba.astype(np.float32) * (1 / 255)


def _over(dst: np.ndarray, src: np.ndarray) -> np.ndarray:
    """`src` поверх `dst`, обе premultiplied float32 0..1, на месте в `dst`."""
    dst *= 1 - src[..., 3:4]
    dst += src
    return dst


def _shadow(alpha: np.ndarray, dx: float, dy: float, css_blur: float, density: float,
            rgb: tuple[float, float, float], opacity: float) -> np.ndarray:
    """Тень по силуэту: сдвиг, гаусс с σ = r/2 (так размывает CSS и канва 2D) и
    цвет с прозрачностью. Размывает OpenCV: в skia-python 144 фильтр размытия
    шёл десятки миллисекунд на слово (замер 02.12.2026)."""
    import cv2

    a = alpha
    if dx or dy:
        m = np.float32([[1, 0, dx * density], [0, 1, dy * density]])
        a = cv2.warpAffine(a, m, (a.shape[1], a.shape[0]), flags=cv2.INTER_LINEAR,
                           borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    sigma = css_blur / 2 * density
    if sigma > 0:
        a = cv2.GaussianBlur(a, (0, 0), sigma, borderType=cv2.BORDER_CONSTANT)
    a = a * opacity
    out = np.empty(a.shape + (4,), dtype=np.float32)
    out[..., 0] = a * rgb[0]
    out[..., 1] = a * rgb[1]
    out[..., 2] = a * rgb[2]
    out[..., 3] = a
    return out


def _to_u8(premul: np.ndarray) -> np.ndarray:
    """Premultiplied RGBA (float 0..1) → premultiplied Y'CbCrA BT.709 в uint8.

    Перевод в Y'CbCr — тот же, каким `fastrender._Painter` переводит кадры
    браузера, только с умноженной альфой: `Y' = 16·a + 219·яркость`. Он
    линеен, поэтому двигать и складывать спрайты в Y'CbCr — то же, что в RGB с
    переводом в конце, а перевод делается один раз на спрайт, а не на каждом
    кадре (16 с на ролик 59 с, замер 02.12.2026). Все каналы ≤ 240·a и
    укладываются в байт.
    """
    r, g, b, a = (premul[..., i] for i in range(4))
    yy = 0.2126 * r + 0.7152 * g + 0.0722 * b
    out = np.empty(premul.shape, dtype=np.float32)
    out[..., 0] = 16 * a + 219 * yy
    out[..., 1] = 128 * a + 224 * (b - yy) / 1.8556
    out[..., 2] = 128 * a + 224 * (r - yy) / 1.5748
    out[..., 3] = 255 * a
    return np.ascontiguousarray(np.clip(out + 0.5, 0, 255).astype(np.uint8))


def word_sprite(fonts: _Fonts, preset: dict[str, Any], box: _WordBox, color: str) -> Sprite:
    """Слово целиком, как `<span>` в `Captions.tsx`: текст с мягкой тенью и,
    если есть, эмодзи без тени. Плотность 1: Chromium растрирует слой слова в
    пикселях кадра, а «пшик» и наезд накладывает уже на готовый растр."""
    font = preset["font"]
    fs = float(font["size"])
    letter_px = float(font.get("letter_spacing") or 0.0) * fs
    word_px = float(font.get("word_spacing") or 0.0) * fs
    shadows = _shadows(preset)
    shadow_hex = preset["colors"].get("shadow") or "#000000"
    glow_r, glow_a = _glow(preset, box.word, box.size, color)
    reach = math.ceil(max(glow_r * 1.6, *(r * 1.6 + abs(dy) for _dx, dy, r, _a in shadows))) + 2
    w, h = box.width + 2 * reach, box.height + 2 * reach

    text = box.word.text
    with fonts.lock:
        fill = skia.Paint(AntiAlias=True)
        fill.setColor4f(_color4(color))
        accent = _accent_drawn(preset) and _accented(box.word)
        full = fonts.paragraph(f"{text} {box.word.emoji}" if box.word.emoji else text, box.size,
                               paint=fill, letter_px=letter_px, word_px=word_px, accent=accent)
        top = reach + box.baseline - full.AlphabeticBaseline
        surface, canvas = _new_surface(w, h, 1.0)
        full.paint(canvas, reach, top)
        body = _premul(_pixels(surface))
        mask = None
        if text.strip():
            # Тень по силуэту ТЕКСТА: у эмодзи её нет (`textShadow: none`).
            shape = fonts.paragraph(text, box.size, paint=skia.Paint(AntiAlias=True,
                                                                     Color=skia.ColorWHITE),
                                    letter_px=letter_px, word_px=word_px, accent=accent)
            mask_surface, mask_canvas = _new_surface(w, h, 1.0)
            shape.paint(mask_canvas, reach, top)
            mask = _premul(_pixels(mask_surface))[..., 3]
    out = np.zeros_like(body)
    if mask is not None:
        rgb = _channels(shadow_hex)
        # CSS рисует первую тень списка верхней: копим с конца.
        for dx, dy, r, alpha in reversed(shadows):
            _over(out, _shadow(mask, dx, dy, r, 1.0, rgb, alpha))
        if glow_a > 0:
            # Ореол — первая тень списка, то есть верхняя (`wordShadow`).
            _over(out, _shadow(mask, 0, 0, glow_r, 1.0, _channels(color), glow_a))
    _over(out, body)
    return Sprite(_to_u8(out), -reach, -reach, 1.0)


def blur_sprite(sprite: Sprite, radius: float) -> Sprite:
    """Спрайт в расфокусе, как CSS `filter: blur(radius)` на слове: гаусс с
    σ = radius по готовому растру вместе с тенью. Поле вокруг — три сигмы.
    Y'CbCrA с умноженной альфой линейны, поэтому размывать можно прямо их."""
    import cv2

    sigma = radius * sprite.density
    pad = max(1, math.ceil(sigma * 3))
    wide = cv2.copyMakeBorder(sprite.pixels, pad, pad, pad, pad, cv2.BORDER_CONSTANT,
                              value=(0, 0, 0, 0))
    soft = cv2.GaussianBlur(wide, (0, 0), sigma, borderType=cv2.BORDER_CONSTANT)
    return Sprite(np.ascontiguousarray(soft), sprite.ox - pad / sprite.density,
                  sprite.oy - pad / sprite.density, sprite.density)


BLUR_STEP = 0.5  # шаг радиуса расфокуса, px: у каждого шага свой спрайт в кеше

# Печать числа (`number_type_ms`, см. `Word` в `Captions.tsx`), мс.
TYPE_MIN_MS = 240
TYPE_MAX_MS = 900
TYPE_CURSOR_OUT_MS = 140


def is_typed(a: dict[str, Any], text: str) -> bool:
    """Слово, которое печатается: тема просит и в слове две цифры и больше."""
    return anim_num(a, "number_type_ms", 0) > 0 and sum(c in "0123456789" for c in text) >= 2


def type_frames(a: dict[str, Any], text: str, fps: float) -> int:
    ms = anim_num(a, "number_type_ms", 0) * len(text)
    return fade_frames(max(TYPE_MIN_MS, min(TYPE_MAX_MS, ms)), fps)


def type_cursor(size: float) -> dict[str, int]:
    """`typeCursor` из `Captions.tsx`: размеры рамки-курсора от кегля слова."""
    width = _js_round(size * 0.5)
    stroke = max(2, _js_round(size * 0.05))
    return {"width": width, "height": 2 * _js_round(size * 0.43), "stroke": stroke,
            "arm": max(stroke + 1, _js_round(width * 0.3)), "gap": _js_round(size * 0.08)}


def cursor_sprite(size: float, color: str) -> Sprite:
    """Рамка-курсор: четыре уголка цветом текста, без тени."""
    c = type_cursor(size)
    w, h, t, arm = c["width"], c["height"], c["stroke"], c["arm"]
    mask = np.zeros((h, w), dtype=np.float32)
    for ys in (slice(0, arm), slice(h - arm, h)):
        for xs in (slice(0, arm), slice(w - arm, w)):
            horizontal = slice(0, t) if ys.start == 0 else slice(h - t, h)
            vertical = slice(0, t) if xs.start == 0 else slice(w - t, w)
            mask[horizontal, xs] = 1
            mask[ys, vertical] = 1
    r, g, b = _channels(color)
    out = np.empty((h, w, 4), dtype=np.float32)
    out[..., 0], out[..., 1], out[..., 2], out[..., 3] = mask * r, mask * g, mask * b, mask
    return Sprite(_to_u8(out), 0.0, 0.0, 1.0)

STICKER_DENSITY = 1.5  # `Overlays.tsx`: плотность канвы стикера


def sticker_sprite(fonts: _Fonts, o: dict[str, Any], assets_dir: Path) -> Sprite | None:
    """Стикер: `StickerImage` (картинка с тенью канвы) или `StickerGlyph`
    (эмодзи с двумя мягкими тенями, без обводки)."""
    w, h = _rect_size(o)
    if w <= 0 or h <= 0:
        return None
    d = STICKER_DENSITY
    asset = o.get("asset")
    if asset:
        path = Path(asset)
        path = path if path.is_absolute() else assets_dir / path
        data = skia.Data.MakeFromFileName(str(path)) if path.exists() else None
        image = skia.Image.MakeFromEncoded(data) if data is not None else None
        if image is None:
            log.warning("картинка стикера %s не читается — стикер без картинки", path)
            return None
        side = max(w, h)
        pad = math.ceil(side * 0.2)
        surface, canvas = _new_surface(w + 2 * pad, h + 2 * pad, d)
        fit = min(w / image.width(), h / image.height())
        iw, ih = image.width() * fit, image.height() * fit
        canvas.drawImageRect(
            image, skia.Rect.MakeXYWH(pad + (w - iw) / 2, pad + (h - ih) / 2, iw, ih),
            skia.SamplingOptions(skia.CubicResampler.Mitchell()), skia.Paint(AntiAlias=True))
        body = _premul(_pixels(surface))
        # Тень канвы 2D: shadowBlur = side·0.085 пикселей КАНВЫ, то есть σ =
        # side·0.085·плотность/2; сдвиг side·0.04 — тоже в пикселях канвы.
        out = _shadow(body[..., 3], 0, side * 0.04, side * 0.085, d, (0.0, 0.0, 0.0), 0.36)
        return Sprite(_to_u8(_over(out, body)), -pad, -pad, d)

    emoji = o.get("emoji")
    if not emoji or fonts.emoji is None:
        return None
    size = _num(o.get("glyph_size")) or min(w, h) * 0.8
    edge = size * 0.055
    reach = math.ceil(edge + size * 0.09 + size * 0.2 * 1.6) + 4
    sw, sh = w + 2 * reach, h + 2 * reach
    with fonts.lock:
        glyph = fonts.paragraph(emoji, size, paint=skia.Paint(AntiAlias=True),
                                families=("ReelbotEmoji",), line_height=1.0)
        gx = reach + (w - glyph.MaxIntrinsicWidth) / 2
        gy = reach + (h - glyph.Height) / 2
        shape_surface, shape_canvas = _new_surface(sw, sh, d)
        glyph.paint(shape_canvas, gx, gy)
    body = _premul(_pixels(shape_surface))
    alpha = body[..., 3]
    # text-shadow: первая в списке — верхняя; копим с конца. Сдвиги — как в
    # строке стиля (`toFixed`): тени до десятых, кольцо до сотых.
    out = _shadow(alpha, 0, round(edge + size * 0.09, 1), round(size * 0.2, 1), d,
                  (0.0, 0.0, 0.0), 0.30)
    _over(out, _shadow(alpha, 0, round(edge + size * 0.035, 1), round(size * 0.07, 1), d,
                       (0.0, 0.0, 0.0), 0.34))
    # Белого кольца-обводки нет (просьба владельца 04.12.2026) — как и в
    # `StickerGlyph`; сдвиги теней оставлены прежними.
    return Sprite(_to_u8(_over(out, body)), -reach, -reach, d)


# Знаки декора — та же разметка SVG, что `GLYPHS` в `Overlays.tsx` (сверяет
# тест): `{c}` — цвет. Рисует их SVG-движок Skia — тот же, что в Chromium.
DECOR_GLYPHS: dict[str, tuple[tuple[int, int], str]] = {
    "question": ((100, 140),
                 '<path d="M27 46 A23 23 0 1 1 66.26 62.26 C58.3 70.3 50 78 50 90 L50 93" fill="none" '
                 'stroke="{c}" stroke-width="20" stroke-linecap="round" stroke-linejoin="round"/>'
                 '<circle cx="50" cy="124" r="11.5" fill="{c}"/>'),
    "exclaim": ((100, 140),
                '<path d="M34 22 C34 10 66 10 66 22 L58 92 C57 102 43 102 42 92 Z" fill="{c}"/>'
                '<circle cx="50" cy="124" r="11.5" fill="{c}"/>'),
    "sparkle": ((100, 100),
                '<path d="M50 2 C54 32 68 46 98 50 C68 54 54 68 50 98 C46 68 32 54 2 50 C32 46 46 32 50 2 Z" '
                'fill="{c}"/>'),
    "confetti": ((100, 56), '<rect x="4" y="4" width="92" height="48" rx="12" fill="{c}"/>'),
    "arrow": ((100, 100),
              '<g fill="none" stroke="{c}" stroke-width="11" stroke-linecap="round" stroke-linejoin="round">'
              '<path d="M12 78 C22 40 52 22 84 26"/><path d="M60 12 L86 26 L66 48"/></g>'),
}
# `CONFETTI` из `Overlays.tsx`: цвет кусочка — по номеру знака.
CONFETTI = ["#FFC83D", "#FF5A5F", "#2F6BFF", "#27C281", "#FF8FD1", "#FFFFFF"]
DECOR_DENSITY = 2.0


def decor_box(o: dict[str, Any], index: int) -> tuple[float, float]:
    """Ширина и высота бокса знака: кегль — высота, ширина — по пропорции знака.
    Знак с картинкой из набора (`asset`) — квадрат: картинка вписывается в него."""
    (bw, bh), _ = DECOR_GLYPHS[o["glyph"]]
    size = _num((o.get("marks") or [])[index].get("size"))
    return (size, size) if o.get("asset") else (size * bw / bh, size)


def mark_sprite(fonts: _Fonts, o: dict[str, Any], index: int, assets_dir: Path) -> Sprite | None:
    """Знак декора: картинка из набора тем же вырезанным стикером с тенью
    (`StickerImage`), а без неё или с нечитаемой — контур (`decor_sprite`)."""
    if o.get("asset"):
        w, h = decor_box(o, index)
        art = sticker_sprite(fonts, {"rect": {"width": w, "height": h}, "asset": o["asset"]},
                             assets_dir)
        if art is not None:
            return art
    return decor_sprite(o, index)


def decor_sprite(o: dict[str, Any], index: int) -> Sprite | None:
    """Знак декора с тёмным оттиском (`Decor` в `Overlays.tsx`): копия контура
    чёрным со сдвигом вниз на 3 % высоты, группой с прозрачностью 0.32, и сам знак."""
    glyph = o.get("glyph")
    if glyph not in DECOR_GLYPHS:
        return None
    (bw, bh), body = DECOR_GLYPHS[glyph]
    w, h = decor_box(o, index)
    if w <= 0 or h <= 0:
        return None
    color = CONFETTI[index % len(CONFETTI)] if glyph == "confetti" else (o.get("color") or "#FFFFFF")
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {bw} {bh}" width="{w}" height="{h}">'
        f'<g transform="translate(0 {bh * 0.03:.1f})" opacity="0.32">{body.replace("{c}", "#000000")}</g>'
        f'{body.replace("{c}", str(color))}</svg>'
    )
    dom = skia.SVGDOM.MakeFromStream(skia.MemoryStream(svg.encode("utf-8")))
    if dom is None:
        return None
    pad = 2
    surface, canvas = _new_surface(w + 2 * pad, h + 2 * pad, DECOR_DENSITY)
    canvas.translate(pad, pad)
    dom.setContainerSize(skia.Size(w, h))
    dom.render(canvas)
    return Sprite(_to_u8(_premul(_pixels(surface))), -pad, -pad, DECOR_DENSITY)


def _rrect_alpha(sw: int, sh: int, x: float, y: float, w: float, h: float, r: float,
                 density: float = 1.0) -> np.ndarray:
    """Маска скруглённого прямоугольника на холсте sw×sh (в пикселях кадра), 0..1."""
    surface, canvas = _new_surface(sw, sh, density)
    if w > 0 and h > 0:
        r = max(0.0, min(r, w / 2, h / 2))
        canvas.drawRRect(skia.RRect.MakeRectXY(skia.Rect.MakeXYWH(x, y, w, h), r, r),
                         skia.Paint(AntiAlias=True, Color=skia.ColorWHITE))
    return _premul(_pixels(surface))[..., 3].copy()


def _flat(alpha: np.ndarray, rgb: tuple[float, float, float], opacity: float) -> np.ndarray:
    a = alpha * opacity
    out = np.empty(a.shape + (4,), dtype=np.float32)
    out[..., 0], out[..., 1], out[..., 2], out[..., 3] = a * rgb[0], a * rgb[1], a * rgb[2], a
    return out


def _is_light(color: str) -> bool:
    """`isLight` из `Overlays.tsx`: только решает, нужна ли тексту тень."""
    if not _HEX.match(color or ""):
        return True
    r, g, b = (c * 255 for c in _channels(color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b > 150


# Плотность 1, как у слов субтитра: Chromium растрирует слой в пикселях кадра.
# Сверка с браузером (tools/skia_parity.py): при 2 текст плашки уходил на
# 1-1.5 px ниже, при 1 — до 0.9 px.
CHIP_DENSITY = 1.0


def chip_sprite(fonts: _Fonts, o: dict[str, Any], words: list[str], preset: dict[str, Any]) -> Sprite | None:
    """Плашка — `Chip` из `Overlays.tsx` в порядке рисования CSS: внешние тени
    (`chipShadow`), заливка, внутренние тени, рамка, затем значок и текст по
    центру коробки."""
    w, h = _rect_size(o)
    if w <= 0 or h <= 0:
        return None
    style = o.get("style")
    radius = _num(o.get("radius"))
    border = _num(o.get("border_width")) if o.get("border_color") else 0.0
    filled = bool(o.get("fill")) and _num(o.get("fill_opacity")) > 0
    color = o.get("color") or "#FFFFFF"
    size = _num(o.get("font_size"))
    icon = o.get("emoji") if o.get("emoji") and _num(o.get("emoji_box")) > 0 else None

    drops: list[tuple[float, float, float]] = []  # (dy, blur, opacity)
    insets: list[tuple[float, tuple[float, float, float], float]] = []  # (dy, rgb, opacity)
    if filled:
        drops = [(round(h * 0.14, 1), round(h * 0.34, 1), 0.30), (round(h * 0.03, 1), round(h * 0.07, 1), 0.24)]
        if style == "tag":
            insets = [(-round(h * 0.05, 1), (0.0, 0.0, 0.0), 0.07)]
        elif style != "label":
            insets = [(round(h * 0.035, 1), (1.0, 1.0, 1.0), 0.30),
                      (-round(h * 0.045, 1), (0.0, 0.0, 0.0), 0.12)]
    text_shadow = None
    if not filled and _is_light(color):
        text_shadow = (round(size * 0.04, 1), round(size * 0.16, 1), 0.45)
    blurs = [dy + b * 1.6 for dy, b, _a in drops] + ([abs(text_shadow[0]) + text_shadow[1] * 1.6]
                                                      if text_shadow else [])
    reach = math.ceil(max(blurs, default=0.0)) + 2
    d = CHIP_DENSITY
    sw, sh = math.ceil(w + 2 * reach), math.ceil(h + 2 * reach)

    out = np.zeros((math.ceil(sh * d), math.ceil(sw * d), 4), dtype=np.float32)
    box = _rrect_alpha(sw, sh, reach, reach, w, h, radius, density=d)
    for dy, blur, opacity in reversed(drops):  # первая тень списка — верхняя
        shade = _shadow(box, 0, dy, blur, d, (0.0, 0.0, 0.0), opacity)
        shade *= (1 - box)[..., None]  # внешняя тень под коробкой не рисуется
        _over(out, shade)
    if filled:
        _over(out, _flat(box, _channels(o["fill"]), min(1.0, max(0.0, _num(o.get("fill_opacity"))))))
        inner = _rrect_alpha(sw, sh, reach + border, reach + border, w - 2 * border, h - 2 * border,
                             max(0.0, radius - border), density=d)
        for dy, rgb, opacity in reversed(insets):
            moved = _rrect_alpha(sw, sh, reach + border, reach + border + dy, w - 2 * border,
                                 h - 2 * border, max(0.0, radius - border), density=d)
            _over(out, _flat(inner * (1 - moved), rgb, opacity))
    if border > 0:
        inner = _rrect_alpha(sw, sh, reach + border, reach + border, w - 2 * border, h - 2 * border,
                             max(0.0, radius - border), density=d)
        _over(out, _flat(np.clip(box - inner, 0, 1), _channels(o["border_color"]), 1.0))

    letter_px = _num(o.get("letter_spacing")) * size
    word_px = _num(o.get("word_spacing")) * size
    lh = _num(o.get("line_height")) or 1.0
    with fonts.lock:
        fill = skia.Paint(AntiAlias=True)
        fill.setColor4f(_color4(color))
        text = fonts.paragraph(" ".join(words), size, paint=fill, letter_px=letter_px,
                               word_px=word_px, families=("ReelbotCaption",), line_height=lh)
        room = (_num(o.get("emoji_box")) + _num(o.get("emoji_gap"))) if icon else 0.0
        # По горизонтали — по замеру Python (`overlays.measure_chip`), сверенному
        # с Chromium: коробка = текст + значок + два поля, и группа по центру
        # начинается ровно с поля. Ширина строки SkParagraph расходилась с
        # Chromium на 2-3 px и сдвигала текст на 1-1.5 px. Счётчик меняет цифры —
        # тогда центр по своей ширине, как у Chromium.
        pad_x = _num(o.get("padding_x"))
        if pad_x > 0 and o.get("count") is None:
            x0 = reach + pad_x
        else:
            x0 = reach + (w - (room + text.MaxIntrinsicWidth)) / 2
        # Базовая линия — как ставит её Blink: подъём и спуск шрифта округлены до
        # целых пикселей, половина интерлиньяжа — вниз до целого, строчный бокс
        # высотой size·lh — по центру коробки. Сверено с кадрами Chromium
        # (tools/skia_parity.py): плашка 38 px — 0.2 px против 1.07 px по
        # формуле без округлений.
        from src.core import geometry as G

        metrics = G.metrics_for(_ns(preset))
        ascent = _js_round(metrics.ascender / metrics.units_per_em * size)
        descent = _js_round(-metrics.descender / metrics.units_per_em * size)
        line = size * lh
        baseline = reach + (h - line) / 2 + math.floor((line - (ascent + descent)) / 2) + ascent
        ty = baseline - text.AlphabeticBaseline
        layer, canvas = _new_surface(sw, sh, d)
        if icon and fonts.emoji is not None:
            glyph = fonts.paragraph(icon, _num(o.get("emoji_size")), paint=skia.Paint(AntiAlias=True),
                                    families=("ReelbotEmoji",), line_height=1.0)
            glyph.paint(canvas, x0 + (_num(o.get("emoji_box")) - glyph.MaxIntrinsicWidth) / 2,
                        reach + (h - glyph.Height) / 2)
        icon_px = _premul(_pixels(layer))
        words_surface, words_canvas = _new_surface(sw, sh, d)
        text.paint(words_canvas, x0 + room, ty)
        words_px = _premul(_pixels(words_surface))
    if text_shadow is not None:
        dy, blur, opacity = text_shadow
        _over(out, _shadow(words_px[..., 3], 0, dy, blur, d, (0.0, 0.0, 0.0), opacity))
    _over(out, icon_px)
    _over(out, words_px)
    return Sprite(_to_u8(out), -reach, -reach, d)


def panel_sprite(width: float, height: float, radius: float, color: str, opacity: float) -> Sprite:
    """Заслонка панели (`backgroundImage` с прозрачностью из `lookFor`)."""
    surface, canvas = _new_surface(width + 2, height + 2, 1.0)
    p = skia.Paint(AntiAlias=True)
    p.setColor4f(_color4(color, opacity))
    canvas.drawRRect(skia.RRect.MakeRectXY(skia.Rect.MakeXYWH(1, 1, width, height), radius, radius), p)
    return Sprite(_to_u8(_premul(_pixels(surface))), -1, -1, 1.0)


# ============================================================ аффинная геометрия


def _t(x: float, y: float) -> np.ndarray:
    return np.array([[1, 0, x], [0, 1, y], [0, 0, 1]], dtype=np.float64)


def _s(k: float) -> np.ndarray:
    return np.array([[k, 0, 0], [0, k, 0], [0, 0, 1]], dtype=np.float64)


def _r(deg: float) -> np.ndarray:
    """CSS `rotate(deg)`: по часовой при оси y вниз."""
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]], dtype=np.float64)


@dataclass(slots=True)
class _Op:
    sprite: Sprite
    matrix: np.ndarray  # кадр ← координаты объекта
    alpha: float
    group: int  # -1 — сразу в слой, иначе номер блока с общей прозрачностью


# ============================================================ слой кадра


class SkiaLayer:
    """Субтитры и стикеры кадра одним прозрачным слоем.

    `render(frame)` — `(x0, y0, rgba)`: непустой прямоугольник слоя с чётными
    краями (у цветности половинное разрешение), RGBA с умноженной альфой во
    float32 0..1. Потокобезопасен: спрайты общие, кадр — свой у каждого вызова.
    """

    def __init__(self, plan: RenderPlan, assets_dir: Path, *, fonts_dir: Path, emoji_font: Path,
                 blocks: frozenset[int], stickers: list[tuple[int, dict[str, Any]]],
                 total: int) -> None:
        if skia is None:
            raise RuntimeError(f"Skia недоступна: {_IMPORT_ERROR}")
        import cv2

        self.cv2 = cv2
        self.plan = plan
        self.fps = plan.fps
        self.w, self.h = plan.width, plan.height
        self.total = total
        self.assets_dir = Path(assets_dir)
        accent = _accent_font(plan.preset)
        self.fonts = _Fonts(
            fonts_dir / plan.preset["font"]["file"], emoji_font,
            fonts_dir / accent["file"] if _accent_drawn(plan.preset) else None,
        )
        self.block_ids = sorted(blocks)
        self.stickers = stickers
        self._layouts: dict[int, _BlockLayout] = {}
        self._sprites: dict[tuple, Sprite | None] = {}
        self._lock = threading.Lock()
        a = plan.preset["animation"]
        self.spring_cfg = (float(a["spring_damping"]), float(a["spring_mass"]),
                           float(a["spring_stiffness"]))
        self.tail = _block_out_frames(plan.preset, self.fps)
        self._spans = {i: self._block_span(i) for i in self.block_ids}
        self._behind = {i: plan.blocks[i].behind for i in self.block_ids
                        if plan.blocks[i].behind is not None}
        self._sticker_spans = [(i, o, self._sticker_span(o)) for i, o in stickers]
        # Всё, из чего слой собирается заново в другом процессе (`LayerPool`).
        self.spec = {"plan": plan, "assets_dir": self.assets_dir, "fonts_dir": fonts_dir,
                     "emoji_font": emoji_font, "blocks": blocks, "stickers": stickers,
                     "total": total}

    # --- какие кадры

    def _block_span(self, i: int) -> range:
        b = self.plan.blocks[i]
        first = max(0, _js_round(b.start * self.fps))
        last = min(self.total - 1, _js_round(b.end * self.fps) + self.tail)
        return range(first, last + 1)

    def _sticker_span(self, o: dict[str, Any]) -> range:
        f0 = _js_round(_num(o.get("start")) * self.fps)
        f1 = _js_round(_num(o.get("end")) * self.fps)
        return range(max(0, f0 + 1), min(self.total, f1))

    def frames(self) -> set[int]:
        out: set[int] = set()
        for span in self._spans.values():
            out.update(span)
        for _i, _o, span in self._sticker_spans:
            out.update(span)
        return out

    # --- кеш

    def _layout(self, i: int) -> _BlockLayout:
        lay = self._layouts.get(i)
        if lay is None:
            lay = layout_block(self.plan, i)
            with self._lock:
                lay = self._layouts.setdefault(i, lay)
        return lay

    def _sprite(self, key: tuple, make) -> Sprite | None:
        found = self._sprites.get(key, False)
        if found is not False:
            return found  # type: ignore[return-value]
        made = make()
        with self._lock:
            return self._sprites.setdefault(key, made)

    def forget_before(self, frame: int) -> None:
        """Выбросить спрайты блоков, ушедших из кадра давно: слов в ролике сотни."""
        with self._lock:
            gone = {i for i, span in self._spans.items() if span.stop < frame and i in self._layouts}
            for i in gone:
                del self._layouts[i]
            for key in [k for k in self._sprites if k[0] in ("w", "p", "m") and k[1] in gone]:
                del self._sprites[key]

    # --- кадр

    def render(self, frame: int) -> list[tuple[int, int, np.ndarray]]:
        """Плитки слоя кадра: `(x0, y0, planes)`, у каждой чётные края (у
        цветности половинное разрешение); `planes` — (4, h, w) float32:
        Y', Cb, Cr и альфа, все с умноженной альфой и в долях от 255
        (`_to_u8`). Плиток несколько, когда объекты далеко друг от друга:
        стикер наверху и субтитр внизу — две плитки, а не полкадра пустоты."""
        ops: list[_Op] = []
        groups: dict[int, float] = {}
        for i, o, span in self._sticker_spans:
            if frame in span:
                self._sticker_ops(i, o, frame, ops)
        for i in self.block_ids:
            if frame in self._spans[i]:
                self._block_ops(i, frame, ops, groups)
        return self._compose(ops, groups, frame)

    # --- блок за головой

    def _load_mask(self, folder: str, n: int) -> np.ndarray | None:
        """Маска «не человек» кадра `n` (`matte.write_masks`): float32 0..1."""
        from PIL import Image

        path = Path(folder)
        if not path.is_absolute():
            path = self.assets_dir / path
        try:
            with Image.open(path / f"{n:05d}.png") as im:
                return np.asarray(im.getchannel("A"), dtype=np.float32) / 255
        except (OSError, ValueError):
            return None  # без маски блок рисуется поверх, как у браузера

    def _mask(self, i: int, frame: int, box: tuple[int, int, int, int]) -> np.ndarray | None:
        """Маска блока `i` в прямоугольнике `box` кадра — то же, что
        `behindStyle` в Behind.tsx: вне отрезка держится крайняя маска, а сама
        маска снята ДО камеры и едет вместе с видео (`fastrender.motion_at`)."""
        behind = self._behind.get(i)
        if behind is None:
            return None
        n = min(behind.last, max(behind.first, frame))
        full = self._sprite(("m", i, n), lambda: self._load_mask(behind.dir, n))
        if full is None:
            return None
        from src.pipeline.fastrender import motion_at  # он импортирует этот модуль

        mo = motion_at(self.plan, frame)
        mh, mw = full.shape
        m = (_t(-box[0], -box[1]) @ _t(mo.tx, mo.ty) @ _s(mo.scale)
             @ np.diag([self.w / mw, self.h / mh, 1.0]))
        return self.cv2.warpAffine(
            full, m[:2].astype(np.float32), (box[2] - box[0], box[3] - box[1]),
            flags=self.cv2.INTER_LINEAR, borderMode=self.cv2.BORDER_REPLICATE)

    def _bbox(self, op: _Op) -> tuple[int, int, int, int] | None:
        sp = op.sprite
        hgt, wid = sp.pixels.shape[:2]
        x0, y0 = sp.ox, sp.oy
        x1, y1 = x0 + wid / sp.density, y0 + hgt / sp.density
        pts = op.matrix @ np.array([[x0, x1, x0, x1], [y0, y0, y1, y1], [1, 1, 1, 1]])
        bx0 = max(0, math.floor(pts[0].min()) - 1)
        by0 = max(0, math.floor(pts[1].min()) - 1)
        bx1 = min(self.w, math.ceil(pts[0].max()) + 1)
        by1 = min(self.h, math.ceil(pts[1].max()) + 1)
        if bx1 <= bx0 or by1 <= by0:
            return None
        return bx0, by0, bx1, by1

    def _warp(self, op: _Op, box: tuple[int, int, int, int]) -> np.ndarray:
        """Спрайт в прямоугольник `box` кадра: premultiplied float32 0..1."""
        cv2 = self.cv2
        sp = op.sprite
        bx0, by0, bx1, by1 = box
        # кадр ← пиксели спрайта: объект ← растр — сдвиг и масштаб 1/density.
        m = _t(-bx0, -by0) @ op.matrix @ _t(sp.ox, sp.oy) @ _s(1 / sp.density)
        if (abs(m[0, 0] - 1) < 1e-9 and abs(m[1, 1] - 1) < 1e-9 and abs(m[0, 1]) < 1e-9
                and abs(m[1, 0]) < 1e-9):
            # Чистый сдвиг: Chromium ставит такой слой в целые пиксели.
            m[0, 2], m[1, 2] = round(m[0, 2]), round(m[1, 2])
        patch = cv2.warpAffine(sp.pixels, m[:2].astype(np.float32), (bx1 - bx0, by1 - by0),
                               flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                               borderValue=(0, 0, 0, 0))
        # Плоскости (4, h, w): у numpy операции с четырьмя каналами в последней
        # оси идут поэлементно и были главной ценой кадра (6 мс на слово).
        planes = patch.transpose(2, 0, 1).astype(np.float32)
        planes *= op.alpha / 255
        return planes

    def _compose(self, ops: list[_Op], groups: dict[int, float],
                 frame: int = 0) -> list[tuple[int, int, np.ndarray]]:
        placed = [(op, self._bbox(op)) for op in ops if op.alpha > 0]
        placed = [(op, box) for op, box in placed if box is not None]
        if not placed:
            return []
        # Скопления: объекты, чьи коробки (с группой блока целиком) пересекаются.
        # Порядок рисования внутри скопления — порядок `ops`.
        clusters: list[list[int]] = []
        boxes: list[list[int]] = []
        for k, (op, box) in enumerate(placed):
            merged = [c for c, b in enumerate(boxes)
                      if not (box[2] < b[0] or b[2] < box[0] or box[3] < b[1] or b[3] < box[1])
                      or (op.group >= 0 and any(placed[j][0].group == op.group for j in clusters[c]))]
            if not merged:
                clusters.append([k])
                boxes.append(list(box))
                continue
            keep = merged[0]
            for c in reversed(merged[1:]):
                clusters[keep].extend(clusters.pop(c))
                b = boxes.pop(c)
                boxes[keep] = [min(boxes[keep][0], b[0]), min(boxes[keep][1], b[1]),
                               max(boxes[keep][2], b[2]), max(boxes[keep][3], b[3])]
            clusters[keep].append(k)
            b = boxes[keep]
            boxes[keep] = [min(b[0], box[0]), min(b[1], box[1]), max(b[2], box[2]), max(b[3], box[3])]
        return [self._tile([placed[k] for k in sorted(members)], groups, frame)
                for members in clusters]

    def _tile(self, placed: list[tuple[_Op, tuple[int, int, int, int]]],
              groups: dict[int, float], frame: int = 0) -> tuple[int, int, np.ndarray]:
        x0 = min(b[0] for _o, b in placed) // 2 * 2
        y0 = min(b[1] for _o, b in placed) // 2 * 2
        x1 = min(self.w, (max(b[2] for _o, b in placed) + 1) // 2 * 2)
        y1 = min(self.h, (max(b[3] for _o, b in placed) + 1) // 2 * 2)
        tile = np.zeros((4, y1 - y0, x1 - x0), dtype=np.float32)

        def over(dst: np.ndarray, src: np.ndarray, ox: int, oy: int) -> None:
            region = dst[:, oy:oy + src.shape[1], ox:ox + src.shape[2]]
            region *= 1 - src[3]
            region += src

        current: int | None = None
        buf: np.ndarray | None = None
        buf_box = (0, 0, 0, 0)

        def flush() -> None:
            nonlocal buf, current
            if buf is not None and current is not None:
                buf *= groups[current]
                mask = self._mask(current, frame, buf_box)
                if mask is not None:
                    buf *= mask
                over(tile, buf, buf_box[0] - x0, buf_box[1] - y0)
            buf, current = None, None

        for op, box in placed:
            if op.group != current:
                flush()
                if op.group >= 0:
                    current = op.group
                    members = [b for o, b in placed if o.group == op.group]
                    buf_box = (min(b[0] for b in members), min(b[1] for b in members),
                               max(b[2] for b in members), max(b[3] for b in members))
                    buf = np.zeros((4, buf_box[3] - buf_box[1], buf_box[2] - buf_box[0]),
                                   dtype=np.float32)
            patch = self._warp(op, box)
            if buf is not None:
                over(buf, patch, box[0] - buf_box[0], box[1] - buf_box[1])
            else:
                over(tile, patch, box[0] - x0, box[1] - y0)
        flush()
        return x0, y0, tile

    # --- стикер

    def _decor_ops(self, i: int, o: dict[str, Any], frame: int, ops: list[_Op]) -> None:
        """Знаки декора: у каждого свой бокс вокруг центра (`mark.x`, `mark.y`)
        и свой transform: translate(dx, dy) rotate(r) scale(s) от центра."""
        for k, mark in enumerate(o.get("marks") or []):
            state = mark_at(o, k, frame, self.fps)
            if not state["visible"]:
                continue
            sprite = self._sprite(
                ("d", i, k), lambda k=k: mark_sprite(self.fonts, o, k, self.assets_dir))
            if sprite is None:
                continue
            w, h = decor_box(o, k)
            cx, cy = _num(mark.get("x")), _num(mark.get("y"))
            m = (_t(cx + float(state["dx"]), cy + float(state["dy"]))
                 @ _r(float(state["rotate"])) @ _s(float(state["scale"])) @ _t(-w / 2, -h / 2))
            ops.append(_Op(sprite, m, float(state["opacity"]), -1))

    def _sticker_ops(self, i: int, o: dict[str, Any], frame: int, ops: list[_Op]) -> None:
        if o.get("kind") == "decor":
            self._decor_ops(i, o, frame, ops)
            return
        state = overlay_at(o, frame, self.fps)
        if not state["visible"]:
            return
        if o.get("kind") == "chip":
            # Счётчик меняет текст — у каждого значения свой спрайт.
            words = counted_words(o.get("words") or [], o, count_at(o, frame, self.fps))
            sprite = self._sprite(("c", i, tuple(words)),
                                  lambda: chip_sprite(self.fonts, o, words, self.plan.preset))
        else:
            sprite = self._sprite(("s", i), lambda: sticker_sprite(self.fonts, o, self.assets_dir))
        if sprite is None:
            return
        r = o.get("rect") or {}
        x, y = _num(r.get("x")), _num(r.get("y"))
        w, h = _rect_size(o)
        # Бокс в (x, y), transform: translate(dx, dy) rotate(r) scale(s) от центра.
        m = (_t(x + w / 2 + float(state["dx"]), y + h / 2 + float(state["dy"]))
             @ _r(float(state["rotate"])) @ _s(float(state["scale"])) @ _t(-w / 2, -h / 2))
        ops.append(_Op(sprite, m, float(state["opacity"]), -1))

    # --- блок

    def _block_ops(self, i: int, frame: int, ops: list[_Op], groups: dict[int, float]) -> None:
        lay = self._layout(i)
        preset = lay.preset  # регистр блока: кегль, панель
        a = preset["animation"]
        fps = self.fps
        start, end = lay.start, lay.end
        gap_ms = anim_num(a, "block_gap_ms", 0)
        leaves_early = gap_ms > 0
        gap_frames = fade_frames(gap_ms, fps)
        in_frames = (fade_frames(a["block_in_ms"], fps) if leaves_early
                     else anim_frames(a["block_in_ms"], fps))
        room = self.total - 1 - end
        if leaves_early:
            out_frames = fade_frames(a["block_out_ms"], fps)
        elif room >= MIN_ANIM_FRAMES:
            out_frames = min(lay.tail, room)
        else:
            out_frames = 0
        out_start = end - gap_frames - out_frames if leaves_early else end
        rise = _ramp(frame, start, start + in_frames)
        appear = rise if leaves_early else ease_out(rise)
        falloff = anim_num(a, "block_leave_falloff", 1.35) * (out_frames / in_frames)
        fall = 0.0 if out_frames == 0 else _ramp(frame, out_start, out_start + out_frames)
        if out_frames == 0:
            disappear = 1.0
        elif leaves_early:
            disappear = 1 - fall
        else:
            disappear = (1 - ease_out(fall)) ** falloff
        # Уход стиранием (`block_out_sweep`, см. `Captions.tsx`): блок стоит, слова
        # по очереди уходят в расфокус. Только с паузой между блоками.
        share = min(0.9, max(0.0, anim_num(a, "block_out_sweep", 0)))
        sweeps = leaves_early and share > 0 and out_frames > 0
        presence = (0.0 if fall >= 1 else appear) if sweeps else min(appear, disappear)
        if presence <= 0:
            return
        fs = float(preset["font"]["size"])
        shift = anim_num(a, "block_shift_px", _js_round(fs * 0.28))
        leave_px = anim_num(a, "block_leave_px", _js_round(fs * 0.73))
        leave = leave_px if leaves_early else max(leave_px, lay.height)
        direction = -1 if lay.block.position == "top" else 1
        offset_y = (1 - appear) * shift + (0.0 if sweeps else (1 - disappear) * leave * direction)
        leave_scale = 1.0 if sweeps else anim_num(a, "block_leave_scale", 0.9)
        in_zoom = anim_num(a, "block_in_zoom", 0.035)
        zoom = (1 - in_zoom + appear * in_zoom) * (leave_scale + (1 - leave_scale) * disappear)

        # Обёртка: сдвиг привязки к голове (М2); блок: translateY + scale от центра.
        bm = np.eye(3)
        path = lay.block.anchor_path
        if path:
            point = path[min(len(path) - 1, max(0, frame - start))]
            bm = _t(float(point[0]) if point else 0.0, float(point[1]) if len(point) > 1 else 0.0)
        cx, cy = lay.x + lay.width / 2, lay.y + lay.height / 2
        bm = bm @ _t(cx, cy + offset_y) @ _s(zoom) @ _t(-cx, -cy)

        # Прозрачность блока — группой, как CSS `opacity` на контейнере.
        # Блок за головой — тоже группой: маска ложится на блок целиком.
        group = i if presence < 1 or i in self._behind else -1
        if group >= 0:
            groups[i] = presence
        panel = preset["panel"]
        if panel.get("enabled", True) and lay.panel_opacity > 0:
            sprite = self._sprite(("p", i), lambda: panel_sprite(
                lay.width, lay.height, float(panel.get("radius") or 0), panel["color"],
                lay.panel_opacity))
            if sprite is not None:
                ops.append(_Op(sprite, bm @ _t(lay.x, lay.y), (1 - fall) if sweeps else 1.0, group))
        count = len(lay.words)
        for wi, box in enumerate(lay.words):
            gone = 0.0
            if sweeps:
                delay = share * wi / (count - 1) if count > 1 else 0.0
                gone = _clamp01((fall - delay) / (1 - share))
            self._word_op(lay, wi, box, frame, bm, a, group, ops, gone)

    def _word_op(self, lay: _BlockLayout, wi: int, box: _WordBox, frame: int, bm: np.ndarray,
                 a: dict[str, Any], group: int, ops: list[_Op], gone: float = 0.0) -> None:
        fps = self.fps
        w = box.word
        ws = _js_round(w.start * fps)
        we = _js_round(w.end * fps)
        state = "ghost" if frame < ws else ("active" if frame <= we else "past")
        since = frame - ws
        colors = lay.colors
        spoken = state != "ghost"
        bump = pop_bump(since / anim_frames(a["pop_ms"], fps)) if spoken else 0.0
        scale = 1 + (float(a["pop_scale"]) - 1) * bump
        rotate = 0.0
        if w.emphasis == "shout" and spoken:
            c, m, k = self.spring_cfg
            rotate = float(a["shout_rotate"]) * spring(max(0, since), fps, c, m, k,
                                                       spring_frames(fps, c, m, k))
        if w.emphasis == "accent" and spoken:
            color = colors["accent"]
        elif w.emphasis == "shout" and spoken:
            color = colors["shout"]
        else:
            color = lay.neutral
        ghost = float(colors["ghost_opacity"])
        target = 1.0 if state == "active" else (
            float(colors["past_opacity"]) if state == "past" else ghost)
        reveal = anim_num(a, "word_in_ms", 0)
        typed = is_typed(a, w.text)
        if typed:
            revealed = 1.0  # число показывает сама печать: ни проявления, ни подъёма
        else:
            revealed = _ramp(since, 0, fade_frames(reveal, fps)) if reveal > 0 and spoken else 1.0
        opacity = (ghost + (target - ghost) * revealed) * (1 - gone)
        if opacity <= 0:
            return
        blur = anim_num(a, "word_blur_px", 0) * min(1.0, ((1 - revealed) if spoken else 0.0) + gone)
        rise = anim_num(a, "word_rise_px", 0) * (1 - revealed)
        shake = 0.0
        shake_t = since / max(MIN_ANIM_FRAMES, _js_round(0.36 * fps))
        if w.emphasis == "shout" and spoken and 0 <= shake_t < 1:
            shake = round(anim_num(a, "shout_shake_px", 0) * (1 - shake_t) ** 2
                          * math.sin(math.pi * 2 * 3 * shake_t), 2)
        sprite = self._sprite(("w", lay.index, wi, color),
                              lambda: word_sprite(self.fonts, lay.preset, box, color))
        if sprite is None:
            return
        if blur > 0.01:
            step = max(1, _js_round(blur / BLUR_STEP))
            base = sprite
            sprite = self._sprite(("w", lay.index, wi, color, step),
                                  lambda: blur_sprite(base, step * BLUR_STEP))
        # translate(shake, rise) scale(s) rotate(r) от середины низа бокса слова.
        ox, oy = box.x + box.width / 2, box.top + box.height
        own = bm @ _t(ox + shake, oy + rise) @ _s(scale) @ _r(rotate)
        m = own @ _t(box.x - ox, box.top - oy)
        if typed and spoken:
            span = type_frames(a, w.text, fps)
            share = min(1.0, (since + 1) / span)
            if share < 1:
                # `clip-path: inset(... (1 - share) ...)` — правый край по боксу слова.
                cut = _js_round((share * box.width - sprite.ox) * sprite.density)
                if cut <= 0:
                    return
                sprite = Sprite(np.ascontiguousarray(sprite.pixels[:, :cut]), sprite.ox, sprite.oy,
                                sprite.density)
            ops.append(_Op(sprite, m, opacity, group))
            cursor = (min(1.0, (since + 1) / 2)
                      * (1 - _ramp(since, span, span + fade_frames(TYPE_CURSOR_OUT_MS, fps)))
                      * (1 - gone))
            if cursor > 0:
                c = type_cursor(box.size)
                mark = self._sprite(("w", lay.index, wi, lay.neutral, "cursor"),
                                    lambda: cursor_sprite(box.size, lay.neutral))
                at = _t(share * box.width + c["gap"] - box.width / 2,
                        -box.height / 2 - c["height"] / 2)
                ops.append(_Op(mark, own @ at, cursor, group))
            return
        ops.append(_Op(sprite, m, opacity, group))


def _as_bytes(tiles: list[tuple[int, int, np.ndarray]]) -> list[tuple[int, int, np.ndarray]]:
    """Плитки на передачу между процессами: те же доли от 255, но в байтах —
    вчетверо меньше, а точность та же, что у PNG браузера."""
    return [(x0, y0, np.clip(t * 255 + 0.5, 0, 255).astype(np.uint8)) for x0, y0, t in tiles]


_WORKER: SkiaLayer | None = None


def _init_worker(spec: dict[str, Any]) -> None:
    global _WORKER
    _WORKER = SkiaLayer(**spec)


def _render_chunk(frames: list[int]) -> list[tuple[int, list[tuple[int, int, np.ndarray]]]]:
    assert _WORKER is not None
    _WORKER.forget_before(frames[0])
    return [(f, _as_bytes(_WORKER.render(f))) for f in frames]


class LayerPool:
    """Кадры слоя в отдельных процессах, кусками подряд идущих кадров.

    Потоки здесь не помогали: в рендере много мелкой работы Python и numpy, и
    четыре потока на 16 ядрах считали слой не быстрее одного — мешает GIL
    (замер 02.12.2026: 205 с процессорного времени слоя на ролик, ожидание
    главного цикла не уменьшилось). Процесс собирает слой сам по `spec` и
    кеширует спрайты своих блоков; куски подряд идущих кадров — чтобы блок
    почти всегда целиком доставался одному процессу.

    `workers == 0` — без процессов, в этом же потоке (короткий ролик, тесты):
    запуск процесса с numpy, OpenCV и Skia стоит секунду-другую.
    """

    def __init__(self, layer: SkiaLayer, frames: set[int], *, workers: int, chunk: int = 16,
                 ahead: int | None = None) -> None:
        self.layer = layer
        order = sorted(frames)
        self.chunks = [order[i:i + chunk] for i in range(0, len(order), chunk)]
        self.chunk_of = {f: ci for ci, part in enumerate(self.chunks) for f in part}
        self.ahead = ahead if ahead is not None else max(2, workers * 2)
        self.ready: dict[int, list] = {}
        self.futures: dict[int, Any] = {}
        self.scheduled: set[int] = set()
        self.executor = None
        if workers > 0 and self.chunks:
            import multiprocessing
            from concurrent.futures import ProcessPoolExecutor

            # spawn, а не fork: в процессе уже живут потоки (чтение ffmpeg,
            # браузер), и копия их замков в дочернем процессе — вечный висяк.
            self.executor = ProcessPoolExecutor(
                max_workers=workers, mp_context=multiprocessing.get_context("spawn"),
                initializer=_init_worker, initargs=(layer.spec,))
            self._schedule(0)  # процессы стартуют, пока конвейер разгоняется

    def _schedule(self, ci: int) -> None:
        if self.executor is None:
            return
        for k in range(ci, min(len(self.chunks), ci + self.ahead)):
            if k not in self.scheduled:
                self.scheduled.add(k)
                self.futures[k] = self.executor.submit(_render_chunk, self.chunks[k])

    def take(self, frame: int) -> list[tuple[int, int, np.ndarray]]:
        """Плитки кадра (байты, `_as_bytes`). Ждёт, если кусок ещё считается."""
        if frame in self.ready:
            return self.ready.pop(frame)
        ci = self.chunk_of.get(frame)
        if ci is None:
            return []
        if self.executor is None:
            self.layer.forget_before(frame)
            return _as_bytes(self.layer.render(frame))
        self._schedule(ci)
        for f, tiles in self.futures.pop(ci).result():
            self.ready[f] = tiles
        self._schedule(ci + 1)
        return self.ready.pop(frame, [])

    def close(self) -> None:
        if self.executor is not None:
            self.executor.shutdown(wait=False, cancel_futures=True)


def make_layer(plan: RenderPlan, work_dir: Path, cfg: Any, total: int,
               blocks: frozenset[int], overlays: frozenset[int]) -> SkiaLayer | None:
    """Слой для `render_fast` или `None`, если рисовать нечего или нечем."""
    if not blocks and not overlays:
        return None
    from src.core.overlays import _glyph_fallback, _stage

    # Картинки — тем же `_stage`, что и для браузера (`stage_visual_assets`), но
    # по одной: тот список выбрасывает элементы без картинки, и номера стикеров
    # в нём съехали бы. Правило то же: нет файла — глиф, нет и эмодзи — пропуск.
    items = overlay_items(plan)
    stickers: list[tuple[int, dict[str, Any]]] = []
    for i in sorted(overlays):
        if i >= len(items):
            continue
        o = copy.deepcopy(items[i])
        if o.get("asset"):
            staged = _stage(o["asset"], Path(work_dir))
            if staged is not None:
                o["asset"] = staged
            elif o.get("emoji"):
                o["asset"] = None
                o["glyph_size"] = _glyph_fallback(o)
            elif o.get("kind") == "decor":
                o["asset"] = None  # знак без картинки рисуется контуром
            else:
                continue
        stickers.append((i, o))
    try:
        return SkiaLayer(plan, Path(work_dir), fonts_dir=Path(cfg.fonts_dir),
                         emoji_font=Path(cfg.emoji_font), blocks=blocks, stickers=stickers,
                         total=total)
    except Exception as e:  # noqa: BLE001 — без слоя ролик соберёт браузер
        log.warning("слой Skia не собрался (%s: %s) — всё рисует браузер", type(e).__name__, e)
        return None
