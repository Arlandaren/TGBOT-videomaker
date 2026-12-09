"""Слой Skia (`src/pipeline/skia_layer.py`) — зеркало браузерного рисования.

Формулы сверяются с тем кодом, который уходит в кадр браузером: движение
стикера — с `render/src/visuals/motion.mjs`, пружина крика — с Remotion из
`render/node_modules` (обоих считает node). Раскладка — с `src/core/geometry.py`,
которым Python мерил строки и который сверен с Chromium до 2 px.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from src.core.config import settings
from src.core.geometry import Rect as PlanRect
from src.core.render_plan import PlanBlock, PlanWord, RenderPlan
from src.pipeline import fastrender as fr
from src.pipeline import skia_layer as SL

ROOT = Path(__file__).resolve().parents[1]
MOTION = ROOT / "render" / "src" / "visuals" / "motion.mjs"
STYLE = ROOT / "render" / "src" / "style.ts"
CAPTIONS = ROOT / "render" / "src" / "layers" / "Captions.tsx"
REMOTION_SPRING = ROOT / "render" / "node_modules" / "remotion" / "dist" / "cjs" / "spring" / "index.js"

needs_skia = pytest.mark.skipif(SL.skia is None, reason=f"нет skia-python: {SL._IMPORT_ERROR}")


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("нет node — эталонные формулы не считаются")
    return node


def _run_node(code: str, *, module: bool) -> object:
    args = [_node(), *(["--input-type=module"] if module else []), "-e", code]
    out = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _preset() -> dict:
    from src.core.preset import load_preset

    return load_preset("pulse").model_dump()


def _plan(blocks: list[PlanBlock] | None = None, overlays: list[dict] | None = None,
          preset: dict | None = None, duration: float = 6.0) -> RenderPlan:
    plan = RenderPlan(version=1, fps=30, width=1080, height=1920, duration=duration,
                      video="in.mp4", preset=preset or _preset(),
                      meta={"visuals": {"overlays": overlays or [], "scenes": []}})
    plan.blocks = blocks or []
    return plan


def _block(texts: list[list[str]], *, start: float = 0.5, step: float = 0.3,
           preset: dict, **kw) -> PlanBlock:
    """Блок с прямоугольником, посчитанным тем же `geometry`, что и план."""
    from src.core import geometry as G

    lines, t, idx = [], start, 0
    for line in texts:
        row = []
        for text in line:
            row.append(PlanWord(text=text, start=t, end=t + step * 0.8, emphasis=kw.get("emphasis", "none"),
                                emoji=None, word_idx=idx, size=float(preset["font"]["size"])))
            t += step
            idx += 1
        lines.append(row)
    block = PlanBlock(start=start, end=t, position="bottom", lines=lines)
    r = G.caption_rect(block, SL._ns(preset), (1080, 1920))
    block.rect = PlanRect(x=r.x, y=r.y, width=r.width, height=r.height)
    return block


# ------------------------------------------------------------------ константы


def test_motion_constants_are_the_ones_the_browser_uses():
    code = MOTION.read_text(encoding="utf-8")
    for name in ("MIN_ANIM_FRAMES", "POP_FROM", "POP_OVERSHOOT", "POP_PEAK_AT", "POP_FADE", "POP_OUT",
                 "SLIDE_RATIO", "SLIDE_MIN_PX", "SLIDE_MAX_PX", "FLOAT_PERIOD_S", "FLOAT_SWAY_DEG",
                 "SIDE_RATIO", "SIDE_MIN_PX", "SIDE_MAX_PX", "SIDE_FADE", "DROP_RATIO", "DROP_MIN_PX",
                 "DROP_MAX_PX", "DROP_FADE", "DROP_FALL", "DROP_HOP", "STAMP_FROM", "STAMP_FADE",
                 "WIPE_FADE"):
        m = re.search(rf"export const {name} = ([0-9.]+);", code)
        assert m, f"в motion.mjs нет {name}"
        assert float(m.group(1)) == pytest.approx(getattr(SL, name)), name
    spin = re.search(r"export const SPIN_DEG = \{([^}]*)\}", code)
    assert spin
    for kind, value in re.findall(r"(\w+): (\d+)", spin.group(1)):
        assert SL.SPIN_DEG[kind] == int(value)


def test_caption_curves_are_the_ones_the_browser_uses():
    style = STYLE.read_text(encoding="utf-8")
    assert re.search(r"export const MIN_ANIM_FRAMES = 8;", style)
    assert "popBump = (q: number, rise = 0.45)" in style
    assert "1 - Math.pow(1 - Math.max(0, Math.min(1, t)), 3)" in style
    captions = CAPTIONS.read_text(encoding="utf-8")
    # Тень и тряска крика — числами из Captions.tsx.
    for frag in ("s * 0.07", "s * 0.012", "s * 0.03", "s * 0.05", "s * 0.1)", "s * 0.11", "s * 0.26",
                 "Math.round(0.36 * fps)", "Math.PI * 2 * 3 * shakeT", 'transformOrigin: "center bottom"'):
        assert frag in captions, frag


# ------------------------------------------------------------------ кривые


def test_pop_bump_rises_and_falls_to_zero():
    assert SL.pop_bump(0) == 0 and SL.pop_bump(1) == 0
    assert SL.pop_bump(0.45) == pytest.approx(1.0)
    assert 0 < SL.pop_bump(0.2) < 1 and 0 < SL.pop_bump(0.8) < 1


def test_spring_matches_remotion():
    if not REMOTION_SPRING.exists():
        pytest.skip("нет render/node_modules — Remotion не установлен")
    cfg = {"damping": 12.0, "stiffness": 190.0, "mass": 0.7}
    code = f"""
const s = require({json.dumps(str(REMOTION_SPRING))});
const fps = 30, config = {json.dumps(cfg)};
const natural = s.measureSpring({{fps, config}});
const duration = Math.max(8, natural);
const rows = [];
for (let f = 0; f <= 40; f++) rows.push(s.spring({{frame: f, fps, config, durationInFrames: duration}}));
console.log(JSON.stringify({{natural, rows}}));
"""
    ref = _run_node(code, module=False)
    c, m, k = cfg["damping"], cfg["mass"], cfg["stiffness"]
    assert SL.measure_spring(30, c, m, k) == ref["natural"]
    duration = SL.spring_frames(30, c, m, k)
    got = [SL.spring(f, 30, c, m, k, duration) for f in range(41)]
    assert got == pytest.approx(ref["rows"], abs=1e-9)


def test_sticker_motion_matches_motion_mjs():
    anims = ["pop", "slide", "from_left", "from_right", "drop", "stamp", "wipe", "fade"]
    base = {"kind": "sticker", "start": 1, "end": 4, "in_frames": 12, "out_frames": 9,
            "rect": {"x": 100, "y": 300, "width": 200, "height": 160}, "rotate": -6, "seed": 3,
            "float_px": 10}
    code = f"""
import * as m from {json.dumps(MOTION.as_uri())};
const base = {json.dumps(base)};
const out = {{}};
for (const anim of {json.dumps(anims)}) {{
  out[anim] = [];
  for (let f = 28; f <= 122; f++) out[anim].push(m.overlayAt({{...base, anim}}, f, 30));
}}
console.log(JSON.stringify(out));
"""
    ref = _run_node(code, module=True)
    for anim in anims:
        for f, want in zip(range(28, 123), ref[anim]):
            got = SL.overlay_at({**base, "anim": anim}, f, 30)
            assert got["visible"] == want["visible"], (anim, f)
            for key in ("opacity", "scale", "dx", "dy", "rotate"):
                assert got[key] == pytest.approx(want[key], abs=1e-9), (anim, f, key)


# ------------------------------------------------------------------ контраст


def test_look_without_the_rule_is_the_theme():
    preset = _preset()
    preset["contrast"] = {**(preset.get("contrast") or {}), "enabled": False}
    assert SL.look_for(preset, 0.9) == (preset["panel"]["opacity"], preset["colors"]["active"])


def test_look_lifts_the_panel_until_the_text_reads():
    preset = _preset()
    preset["panel"] = {**preset["panel"], "enabled": True, "color": "#000000", "opacity": 0.0}
    preset["contrast"] = {"enabled": True, "min_ratio": 4.5, "luma_dark": 0.2, "luma_light": 0.8,
                          "panel_opacity_dark": 0.0, "panel_opacity_light": 0.0,
                          "text_dark": "#FFFFFF", "text_light": "#FFFFFF"}
    opacity, text = SL.look_for(preset, 0.9)
    assert text.lower() == "#ffffff" and opacity > 0
    s = SL._to_srgb(0.9)
    under = SL._to_linear(s + (SL._to_srgb(0.0) - s) * opacity)
    assert SL._ratio(1.0, under) == pytest.approx(4.5, abs=0.01)


# ------------------------------------------------------------------ что рисует Skia


def test_plain_blocks_and_stickers_go_to_skia_and_the_rest_stays_in_the_browser(monkeypatch):
    monkeypatch.setattr(SL, "available", lambda: True)
    preset = _preset()
    plain = _block([["раз", "два"]], preset=preset)
    card = _block([["титр"]], preset=preset)
    card.title_card = True
    glass = _block([["стекло"]], preset=preset)
    glass.panel = True
    quiet = _block([["тихо"]], preset=preset)
    quiet.quiet = True
    loose = _block([["без", "рамки"]], preset=preset)
    loose.rect = None
    overlays = [{"kind": "sticker", "emoji": "🔥", "start": 1, "end": 2},
                {"kind": "chip", "start": 1, "end": 2},
                {"kind": "sticker", "emoji": "🔥", "behind": {"dir": "x"}, "start": 1, "end": 2},
                {"kind": "sticker", "start": 1, "end": 2}]
    plan = _plan([plain, card, glass, quiet, loose], overlays, preset)
    blocks, stickers = SL.ownership(plan)
    assert blocks == {0, 3}  # обычный и тихий регистр
    assert stickers == {0}


def test_a_quiet_block_is_set_in_its_own_register_at_the_left_edge():
    """Тихий регистр (`registerOf` в Captions.tsx): свой кегль, выключка влево."""
    preset = _preset()
    quiet = preset["caption"].get("quiet")
    if not quiet or not quiet.get("enabled"):
        pytest.skip("у темы нет тихого регистра")
    block = _block([["То", "есть", "если"]], preset=preset)
    block.quiet = True
    ps = SL.register_preset(preset, block)
    assert ps["font"]["size"] == quiet["font_size"]
    assert ps["caption"]["align"] == quiet["align"]
    assert ps["animation"]["accent_scale"] == 1
    from src.core import geometry as G

    r = G.caption_rect(block, SL._ns(ps), (1080, 1920))
    block.rect = PlanRect(x=60.0, y=r.y, width=r.width, height=r.height)
    lay = SL.layout_block(_plan([block], preset=preset), 0)
    panel = ps["panel"]
    pad = (panel["padding_x"] + panel["border_width"]) if panel.get("enabled", True) else 0
    if quiet["align"] == "left":
        assert lay.words[0].x == pytest.approx(60.0 + pad, abs=0.01)
    assert lay.words[0].size == pytest.approx(block.lines[0][0].size)
    assert lay.preset is not preset and lay.preset["font"]["size"] == quiet["font_size"]


def test_the_switch_hands_everything_back_to_the_browser(monkeypatch):
    monkeypatch.setenv("RENDER_SKIA", "0")
    preset = _preset()
    plan = _plan([_block([["раз"]], preset=preset)], [{"kind": "sticker", "emoji": "🔥"}], preset)
    assert SL.ownership(plan) == (frozenset(), frozenset())


def test_the_browser_does_not_shoot_what_skia_draws():
    preset = _preset()
    a = _block([["раз", "два"]], start=0.5, preset=preset)
    b = _block([["три"]], start=3.0, preset=preset)
    b.title_card = True
    plan = _plan([a, b], [{"kind": "sticker", "emoji": "🔥", "start": 1.0, "end": 2.0,
                           "in_frames": 9, "out_frames": 9}], preset)
    total = 180
    every = fr.browser_work(plan, total, all_captions=True, dedup=False)
    split = fr.browser_work(plan, total, all_captions=True, dedup=False,
                            skia=(frozenset({0}), frozenset({0})))
    assert every.blocks == (0, 1) and split.blocks == (1,)
    # Кадры блока 0 и стикера браузеру больше не нужны, кадры титра — нужны.
    assert 20 in every.overlay and 20 not in split.overlay
    assert 40 in every.overlay and 40 not in split.overlay
    assert 95 in split.overlay


# ------------------------------------------------------------------ раскладка


def test_layout_centres_each_line_inside_the_block_rect():
    preset = _preset()
    block = _block([["Каждый", "человек"], ["должен"]], preset=preset)
    plan = _plan([block], preset=preset)
    lay = SL.layout_block(plan, 0)
    panel = preset["panel"]
    pad = (panel["padding_x"] + panel["border_width"]) if panel.get("enabled", True) else 0
    left, right = block.rect.x + pad, block.rect.x + block.rect.width - pad
    first = [w for w in lay.words if w.word.word_idx in (0, 1)]
    assert first[0].x == pytest.approx(left, abs=0.6)  # самая длинная строка — во всю ширину
    assert first[-1].x + first[-1].width == pytest.approx(right, abs=0.6)
    second = [w for w in lay.words if w.word.word_idx == 2][0]
    assert second.x - left == pytest.approx(right - (second.x + second.width), abs=0.6)
    assert second.top > first[0].top


@needs_skia
def test_skia_shapes_words_exactly_as_python_measured_them():
    from src.core import geometry as G

    preset = _preset()
    fonts = SL._Fonts(settings.fonts_dir / preset["font"]["file"], settings.emoji_font)
    metrics = G.metrics_for(SL._ns(preset))
    fs = preset["font"]["size"]
    ls = preset["font"]["letter_spacing"]
    for text, size in (("Каждый", fs), ("человек", fs), ("истину", fs * 2.03), ("AVATAR", fs)):
        p = fonts.paragraph(text, size, paint=SL.skia.Paint(), letter_px=ls * fs)
        want = G.measure_word(text, size, metrics=metrics, letter_spacing=ls, spacing_size=fs)
        # Полпикселя, а не ноль: на дробном кегле сборки Skia под Windows и
        # Linux округляют сдвиги глифов по-разному (CI 03.12.2026: 601.74 против
        # 601.79 при 154.28). Место слова в кадре всё равно задаёт `geometry`, а
        # закон проекта — совпадение с Chromium до 2 px.
        assert p.MaxIntrinsicWidth == pytest.approx(want, abs=0.5), text


# ------------------------------------------------------------------ кадр


@needs_skia
def test_a_frame_comes_out_as_even_edged_premultiplied_tiles(tmp_path):
    preset = _preset()
    block = _block([["Каждый", "человек"]], preset=preset)
    block.end += 1.0  # хвост после последнего слова: уход не наступает на проявление
    sticker = {"kind": "sticker", "emoji": "🔥", "start": 0.4, "end": 3.0, "in_frames": 9,
               "out_frames": 9, "rect": {"x": 150, "y": 200, "width": 120, "height": 120},
               "rotate": -6, "anim": "pop", "seed": 1, "float_px": 10, "glyph_size": 100}
    plan = _plan([block], [sticker], preset)
    layer = SL.make_layer(plan, tmp_path, settings, 180, frozenset({0}), frozenset({0}))
    assert layer is not None
    frames = layer.frames()
    assert set(range(15, 34)) <= frames
    tiles = layer.render(40)  # оба слова прозвучали и проявились, блок ещё не уходит
    assert len(tiles) == 2, "стикер наверху и субтитр внизу — две плитки"
    for x0, y0, tile in tiles:
        assert x0 % 2 == 0 and y0 % 2 == 0
        assert tile.shape[0] == 4 and tile.shape[1] % 2 == 0 and tile.shape[2] % 2 == 0
        y, u, v, a = tile  # Y'CbCrA с умноженной альфой, в долях от 255
        assert a.max() > 0.99
        assert (np.maximum(np.maximum(y, u), v) <= a * 240 / 255 + 1e-3).all(), \
            "альфа должна быть умножена"
    # Субтитр лежит внутри своего прямоугольника (с запасом под тень).
    (bx, by, bt), = [t for t in tiles if t[1] > 1000]
    rect = block.rect
    assert bx >= rect.x - 80 and bx + bt.shape[2] <= rect.x + rect.width + 80
    # Второе слово ещё не прозвучало (ghost_opacity 0): в кадре его нет.
    (_gx, _gy, early), = [t for t in layer.render(20) if t[1] > 1000]
    assert early[3].sum() < bt[3].sum()


def _caption_tile(layer, frame):
    tiles = [t for t in layer.render(frame) if t[1] > 1000]
    return tiles[0] if tiles else None


@needs_skia
def test_a_word_comes_in_out_of_focus_and_lands_sharp(tmp_path):
    """`word_blur_px`: первые кадры слово размыто (пятно шире и бледнее), к
    концу `word_in_ms` — тот же растр, что без размытия."""
    sharp, soft = _preset(), _preset()
    sharp["animation"] = {**sharp["animation"], "word_blur_px": 0, "block_out_sweep": 0}
    soft["animation"] = {**soft["animation"], "word_blur_px": 12, "block_out_sweep": 0}
    layers = []
    for preset in (sharp, soft):
        block = _block([["Привет"]], start=0.5, preset=preset)
        block.end += 1.0
        layers.append(SL.make_layer(_plan([block], preset=preset), tmp_path, settings, 180,
                                    frozenset({0}), frozenset()))
    plain, blurred = layers
    start = SL._js_round(0.5 * 30)
    (_x, _y, a), (_x2, _y2, b) = _caption_tile(plain, start + 2), _caption_tile(blurred, start + 2)
    assert b.shape[2] > a.shape[2], "размытое слово занимает больше места"
    assert b[3].max() < a[3].max(), "и нигде не плотнее резкого"
    assert b[3].sum() == pytest.approx(a[3].sum(), rel=0.05), "размытие не меняет количество краски"
    done = start + SL.fade_frames(soft["animation"]["word_in_ms"], 30) + 1
    (ax, ay, a), (bx, by, b) = _caption_tile(plain, done), _caption_tile(blurred, done)
    assert (ax, ay) == (bx, by) and np.array_equal(a, b)


@needs_skia
def test_a_number_is_typed_behind_a_bracket_cursor(tmp_path):
    """`number_type_ms`: число открывается слева направо, за открытой частью
    стоит рамка-курсор; после печати — то же слово, что без неё, курсора нет."""
    plain, typing = _preset(), _preset()
    plain["animation"] = {**plain["animation"], "number_type_ms": 0, "word_blur_px": 0,
                          "word_in_ms": 0, "word_rise_px": 0, "pop_scale": 1.0}
    typing["animation"] = {**plain["animation"], "number_type_ms": 45}
    layers = []
    for preset in (plain, typing):
        block = _block([["12 000 000"]], start=0.5, preset=preset)
        block.end += 2.0
        layers.append(SL.make_layer(_plan([block], preset=preset), tmp_path, settings, 180,
                                    frozenset({0}), frozenset()))
    still, typed = layers
    a = typing["animation"]
    assert SL.is_typed(a, "12 000 000") and not SL.is_typed(a, "дом") and not SL.is_typed(a, "5")
    assert not SL.is_typed(plain["animation"], "12 000 000")
    start = SL._js_round(0.5 * 30)
    span = SL.type_frames(a, "12 000 000", 30)
    assert span == SL.fade_frames(450, 30)
    box = typed._layout(0).words[0]
    cur = SL.type_cursor(box.size)

    def ink(layer, frame):
        cols = np.zeros(1080, dtype=np.float32)
        for x0, y0, planes in layer.render(frame):  # курсор может лечь отдельной плиткой
            if y0 > 1000:
                cols[x0:x0 + planes.shape[2]] += planes[3].sum(axis=0)
        return cols

    half = ink(typed, start + span // 2)
    share = (span // 2 + 1) / span
    edge = int(box.x + share * box.width)
    full = ink(still, start + span // 2)
    assert half[int(box.x) + 4:edge - 4].sum() == pytest.approx(full[int(box.x) + 4:edge - 4].sum(), rel=0.01)
    after = edge + cur["gap"] + cur["width"] + 2
    assert half[after:].sum() == 0, "правее курсора пусто"
    assert half[edge + cur["gap"]:after].sum() > 0, "курсор стоит за открытой частью"
    done = start + span + SL.fade_frames(SL.TYPE_CURSOR_OUT_MS, 30) + 1
    (ax, ay, at), (bx, by, bt) = _caption_tile(still, done), _caption_tile(typed, done)
    assert (ax, ay) == (bx, by) and np.array_equal(at, bt)


@needs_skia
def test_a_block_is_wiped_out_left_to_right(tmp_path):
    """`block_out_sweep`: блок стоит на месте, первое слово гаснет раньше
    последнего, к концу окна ухода не остаётся ничего."""
    preset = _preset()
    preset["animation"] = {**preset["animation"], "block_gap_ms": 60, "block_out_ms": 300,
                           "block_out_sweep": 0.7, "word_blur_px": 0}
    block = _block([["раз", "два", "три"]], start=0.5, step=0.2, preset=preset)
    block.end += 1.0
    layer = SL.make_layer(_plan([block], preset=preset), tmp_path, settings, 180,
                          frozenset({0}), frozenset())
    lay = layer._layout(0)
    end = SL._js_round(block.end * 30)
    out = SL.fade_frames(300, 30)
    out_start = end - SL.fade_frames(60, 30) - out

    def ink(frame):
        tile = _caption_tile(layer, frame)
        if tile is None:
            return [0.0] * len(lay.words)
        x0, _y0, planes = tile
        cols = planes[3].sum(axis=0)
        return [float(cols[max(0, int(w.x - x0)):int(w.x + w.width - x0)].sum()) for w in lay.words]

    full = ink(out_start)
    assert all(v > 0 for v in full)
    mid = ink(out_start + out // 2)
    assert mid[0] < 0.05 * full[0], "первое слово уже стёрто"
    assert mid[2] == pytest.approx(full[2], rel=0.02), "последнее ещё стоит целиком и на месте"
    assert _caption_tile(layer, out_start + out) is None


@needs_skia
def test_a_fading_block_keeps_its_panel_under_the_text(tmp_path):
    """Прозрачность блока — группой: где буква лежит на заслонке, альфа та же,
    что у буквы, а не сумма двух полупрозрачных слоёв."""
    preset = _preset()
    preset["panel"] = {**preset["panel"], "enabled": True, "opacity": 0.6, "color": "#000000"}
    preset["contrast"] = {**(preset.get("contrast") or {}), "enabled": False}
    block = _block([["Привет"]], start=0.5, preset=preset)
    plan = _plan([block], preset=preset)
    layer = SL.make_layer(plan, tmp_path, settings, 180, frozenset({0}), frozenset())
    start = SL._js_round(block.start * 30)
    tiles = layer.render(start + 1)  # первые кадры входа: блок полупрозрачный
    (x0, y0, tile), = tiles
    assert 0 < tile[3].max() < 0.99


@needs_skia
def test_the_process_pool_draws_the_same_tiles_as_this_process(tmp_path):
    """Слой в процессах (`LayerPool`) — тот же слой: плитки байт в байт."""
    preset = _preset()
    blocks = [_block([["Каждый", "человек"]], start=0.5, preset=preset),
              _block([["должен", "понять"]], start=2.0, preset=preset)]
    plan = _plan(blocks, [], preset)
    layer = SL.make_layer(plan, tmp_path, settings, 180, frozenset({0, 1}), frozenset())
    frames = sorted(layer.frames())
    local = SL.LayerPool(layer, set(frames), workers=0)
    pool = SL.LayerPool(layer, set(frames), workers=2, chunk=8)
    try:
        for f in frames:
            a, b = local.take(f), pool.take(f)
            assert [(x, y) for x, y, _t in a] == [(x, y) for x, y, _t in b], f
            for (_x, _y, ta), (_x2, _y2, tb) in zip(a, b):
                assert ta.dtype == np.uint8 and np.array_equal(ta, tb), f
    finally:
        pool.close()


# ------------------------------------------------------------------ декор

OVERLAYS_TSX = ROOT / "render" / "src" / "visuals" / "Overlays.tsx"


def _decor(**kw) -> dict:
    marks = [{"x": 200 + 90 * i, "y": 500 + 40 * i, "size": 70 + 10 * i, "opacity": 0.8 - 0.1 * i,
              "rotate": -8 + 6 * i, "phase": 0.13 * i,
              "from_x": 60 - 45 * i, "from_y": 80 + 25 * i} for i in range(4)]
    return {"kind": "decor", "glyph": "question", "color": "#FFFFFF", "start": 1.0, "end": 3.2,
            "in_frames": 10, "out_frames": 8, "marks": marks, **kw}


def test_mark_constants_are_the_ones_the_browser_uses():
    code = MOTION.read_text(encoding="utf-8")
    for name in ("MARK_STAGGER_S", "MARK_FROM", "MARK_OUT", "MARK_BACK", "MARK_FADE",
                 "MARK_TWIST_DEG", "MARK_PERIOD_S", "MARK_FLOAT_RATIO", "MARK_DRIFT_RATIO",
                 "MARK_SWAY_DEG"):
        m = re.search(rf"export const {name} = ([0-9.]+);", code)
        assert m, f"в motion.mjs нет {name}"
        assert float(m.group(1)) == pytest.approx(getattr(SL, name)), name


def test_decor_glyphs_are_the_ones_the_browser_draws():
    """Разметка знаков — копия `GLYPHS` из Overlays.tsx: контуры, толщины, концы."""
    tsx = OVERLAYS_TSX.read_text(encoding="utf-8")
    for glyph, ((bw, bh), body) in SL.DECOR_GLYPHS.items():
        block = re.search(rf"  {glyph}: \{{\n    box: \[{bw}, {bh}\],(.*?)\n  \}},", tsx, re.S)
        assert block, f"в Overlays.tsx нет знака {glyph} с коробкой {bw}x{bh}"
        jsx = block.group(1)
        for d in re.findall(r'd="([^"]+)"', body):
            assert f'd="{d}"' in jsx, (glyph, d)
        for attr, value in re.findall(r'(stroke-width|r|rx|cx|cy)="([0-9.]+)"', body):
            name = {"stroke-width": "strokeWidth"}.get(attr, attr)
            assert f"{name}={{{value}}}" in jsx, (glyph, attr, value)
    assert re.search(r'translate\(0 \$\{\(bh \* 0\.03\)\.toFixed\(1\)\}\)`\} opacity=\{0\.32\}', tsx)
    confetti = re.search(r"const CONFETTI = \[([^\]]*)\]", tsx)
    assert confetti and re.findall(r'"(#[0-9A-F]{6})"', confetti.group(1)) == SL.CONFETTI


def test_decor_motion_matches_motion_mjs():
    o = _decor()
    code = f"""
import * as m from {json.dumps(MOTION.as_uri())};
const o = {json.dumps(o)};
const out = [];
for (let i = 0; i < o.marks.length; i++) {{
  const row = [];
  for (let f = 28; f <= 100; f++) row.push(m.markAt(o, i, f, 30));
  out.push(row);
}}
console.log(JSON.stringify(out));
"""
    ref = _run_node(code, module=True)
    for i, row in enumerate(ref):
        for f, want in zip(range(28, 101), row):
            got = SL.mark_at(o, i, f, 30)
            assert got["visible"] == want["visible"], (i, f)
            for key in ("opacity", "scale", "dx", "dy", "rotate"):
                assert got[key] == pytest.approx(want[key], abs=1e-9), (i, f, key)


def test_decor_goes_to_skia_only_without_browser_neighbours(monkeypatch):
    """Слой Skia лежит поверх браузерного: декор рядом с плашкой браузера
    остался бы над ней. Такой декор рисует браузер — кадр прежний."""
    monkeypatch.setattr(SL, "available", lambda: True)
    alone = _decor(start=1.0, end=2.0)
    near_chip = _decor(start=4.0, end=5.0)
    chip = {"kind": "chip", "start": 4.5, "end": 5.5}
    plan = _plan([], [alone, near_chip, chip], duration=8.0)
    _blocks, overlays = SL.ownership(plan)
    assert overlays == {0}


def test_decor_switch_hands_it_back_to_the_browser(monkeypatch):
    monkeypatch.setattr(SL, "available", lambda: True)
    monkeypatch.setenv("RENDER_SKIA_DECOR", "0")
    plan = _plan([], [_decor()], duration=6.0)
    assert SL.ownership(plan)[1] == frozenset()


def test_a_decor_frame_draws_each_visible_mark(tmp_path):
    if not SL.available():
        pytest.skip("нет Skia")
    plan = _plan([], [_decor()], duration=6.0)
    layer = SL.SkiaLayer(plan, tmp_path, fonts_dir=settings.fonts_dir, emoji_font=settings.emoji_font,
                         blocks=frozenset(), stickers=[(0, _decor())], total=180)
    assert 60 in layer.frames() and 30 not in layer.frames()
    tiles = layer.render(60)
    assert tiles, "знаки на середине жизни декора видны"
    alpha = sum(float(t[3].sum()) for _x, _y, t in tiles)
    assert alpha > 0


def test_a_mark_flies_out_of_its_start_and_lands_exactly():
    """Знак стартует в `from_x`/`from_y` мелким и повёрнутым, перелетает свой
    размер и к концу входа стоит ровно на месте."""
    o = _decor()
    f0 = round(o["start"] * 30)
    first = SL.mark_at(o, 0, f0 + 1, 30)
    assert first["visible"] and first["scale"] < 0.7
    assert first["dx"] > 0.6 * 60 and first["dy"] > 0.6 * 80
    assert abs(first["rotate"] - o["marks"][0]["rotate"]) > 10
    peak = max(SL.mark_at(o, 0, f, 30)["scale"] for f in range(f0 + 1, f0 + o["in_frames"]))
    assert 1.05 < peak <= 1.16
    landed = SL.mark_at(o, 0, f0 + o["in_frames"], 30)
    assert landed["scale"] == 1.0 and landed["opacity"] == pytest.approx(0.8)
    # На месте остаётся только покачивание: доли кегля, а не путь от головы.
    assert math.hypot(landed["dx"], landed["dy"]) < 0.15 * o["marks"][0]["size"]


def test_a_mark_with_art_is_the_cut_out_sticker(tmp_path):
    """Знак с картинкой набора рисуется ею — в квадрате со стороной в кегль, с
    тенью, как `StickerImage`; нечитаемая картинка — прежний контур."""
    if not SL.available():
        pytest.skip("нет Skia")
    art = ROOT / "assets" / "stickers" / "question.png"
    o = _decor(asset=str(art))
    assert SL.decor_box(o, 0) == (70, 70)
    assert SL.decor_box(_decor(), 0) == (pytest.approx(50.0), 70)
    fonts = None  # картинке шрифты не нужны, контуру тоже
    sprite = SL.mark_sprite(fonts, o, 0, tmp_path)
    flat = SL.mark_sprite(fonts, _decor(), 0, tmp_path)
    assert sprite is not None and flat is not None
    # Картинка цветная (знак набора красный), контур — белый с серым оттиском.
    # Спрайты лежат в Y'CbCrA: у серого обе цветности стоят на 128.
    def chroma(s):
        px = s.pixels[s.pixels[..., 3] > 200].astype(float)
        return float(abs(px[:, 1:3] - 128).mean())

    assert chroma(sprite) > 12 and chroma(flat) < 4
    broken = SL.mark_sprite(fonts, _decor(asset=str(tmp_path / "нет.png")), 0, tmp_path)
    assert broken is not None and chroma(broken) < 4


# ------------------------------------------------------------------ плашка


def _chip(**kw) -> dict:
    return {"kind": "chip", "style": "pill", "start": 1.0, "end": 3.0, "in_frames": 9, "out_frames": 9,
            "anim": "pop", "rect": {"x": 300, "y": 600, "width": 240, "height": 90}, "words": ["три", "шага"],
            "font": "caption", "font_size": 50.0, "letter_spacing": 0.0, "word_spacing": 0.0,
            "line_height": 1.1, "padding_x": 30.0, "padding_y": 15.0, "radius": 45.0, "fill": "#E0B09C",
            "fill_opacity": 1.0, "color": "#111111", "emoji": None, "emoji_box": 0.0, "emoji_size": 0.0,
            "emoji_gap": 0.0, "border_width": 0, "border_color": "", **kw}


def test_chip_counter_matches_motion_mjs():
    o = _chip(words=["+120%"], count={"value": 120, "frames": 20, "first": 0, "last": 0})
    code = f"""
import * as m from {json.dumps(MOTION.as_uri())};
const o = {json.dumps(o)};
const out = [];
for (let f = 28; f <= 60; f++) out.push(m.countAt(o, f, 30));
console.log(JSON.stringify(out));
"""
    ref = _run_node(code, module=True)
    for f, want in zip(range(28, 61), ref):
        assert SL.count_at(o, f, 30) == want, f
    assert SL.counted_words(["+120%"], o, 105) == ["+105%"]
    assert SL.counted_words(["+120%"], o, None) == ["+120%"]


def test_chips_go_to_skia_unless_the_browser_draws_them_differently(monkeypatch):
    monkeypatch.setattr(SL, "available", lambda: True)
    items = [
        _chip(),                                   # 0 — обычная
        _chip(anim="wipe", start=4, end=5),        # 1 — маркер: слой scaleX
        _chip(font="accent", start=7, end=8),      # 2 — второй шрифт темы
        _chip(fill="rgba(0,0,0,.5)", start=10, end=11),  # 3 — цвет не #RRGGBB
        _chip(words=[" "], start=13, end=14),      # 4 — пусто
    ]
    plan = _plan([], items, duration=20.0)
    assert SL.ownership(plan)[1] == {0}


def test_chip_switch_hands_it_back_to_the_browser(monkeypatch):
    monkeypatch.setattr(SL, "available", lambda: True)
    monkeypatch.setenv("RENDER_SKIA_CHIP", "0")
    assert SL.ownership(_plan([], [_chip()], duration=6.0))[1] == frozenset()


def test_a_chip_frame_is_drawn_with_its_box_and_text(tmp_path):
    if not SL.available():
        pytest.skip("нет Skia")
    o = _chip()
    plan = _plan([], [o], duration=6.0)
    layer = SL.SkiaLayer(plan, tmp_path, fonts_dir=settings.fonts_dir, emoji_font=settings.emoji_font,
                         blocks=frozenset(), stickers=[(0, o)], total=180)
    tiles = layer.render(60)
    assert tiles
    x0, y0, t = tiles[0]
    # Коробка 240×90 плюс тень снизу: плитка накрывает прямоугольник плана.
    assert x0 <= 300 and y0 <= 600
    assert x0 + t.shape[2] >= 540 and y0 + t.shape[1] >= 690
    assert float(t[3].max()) > 0.99, "заливка плашки непрозрачна"


# ------------------------------------------------------------------ второй шрифт темы


def _spotlight() -> tuple[dict, PlanBlock]:
    """Блок Spotlight: мелкая строка, выделенное слово вторым шрифтом, мелкая строка."""
    from src.core import geometry as G
    from src.core.preset import load_preset

    preset = load_preset("spotlight").model_dump()
    fs = float(preset["font"]["size"])
    big = fs * preset["animation"]["accent_scale"] * preset["accent_font"]["scale"]
    rows = [[("Дай", "none", fs), ("мне", "none", fs)], [("ответ", "accent", big)],
            [("милашка", "none", fs)]]
    lines, idx = [], 0
    for row in rows:
        line = []
        for text, emphasis, size in row:
            line.append(PlanWord(text=text, start=0.5 + idx * 0.3, end=0.7 + idx * 0.3,
                                 emphasis=emphasis, emoji=None, word_idx=idx, size=size))
            idx += 1
        lines.append(line)
    block = PlanBlock(start=0.5, end=2.0, position="bottom", lines=lines)
    r = G.caption_rect(block, SL._ns(preset), (1080, 1920))
    block.rect = PlanRect(x=r.x, y=r.y, width=r.width, height=r.height)
    return preset, block


def test_a_two_font_block_is_drawn_by_skia_when_its_font_has_no_calt():
    """Быстрая сборка отдавала такие блоки libass, и строки Spotlight разъезжались
    на 60 px. Шрифт без контекстных замен Skia набирает как браузер; рукописный
    (Caveat, `calt`) остаётся браузеру."""
    from src.core.preset import load_preset

    preset, block = _spotlight()
    assert SL.owns_block(_plan([block], preset=preset), block)
    cursive = load_preset("cursive").model_dump()
    assert cursive["accent_font"]["file"] not in SL.SKIA_ACCENT_FONTS
    assert not SL.owns_block(_plan([block], preset=cursive), block)


def test_fonts_skia_draws_as_the_second_one_have_no_contextual_alternates():
    ttlib = pytest.importorskip("fontTools.ttLib")
    for name in SL.SKIA_ACCENT_FONTS:
        font = ttlib.TTFont(settings.fonts_dir / name)
        tags = {r.FeatureTag for r in font["GSUB"].table.FeatureList.FeatureRecord} if "GSUB" in font else set()
        assert "calt" not in tags, name


def test_a_two_font_block_fills_exactly_the_rect_python_measured():
    from src.core import geometry as G

    preset, block = _spotlight()
    lay = SL.layout_block(_plan([block], preset=preset), 0)
    by = {w.word.text: w for w in lay.words}
    lh = preset["caption"]["line_height"]
    fs = preset["font"]["size"]
    # Выделенное слово — самая широкая строка: ровно во всю ширину блока.
    assert by["ответ"].x == pytest.approx(block.rect.x, abs=0.6)
    assert by["ответ"].width == pytest.approx(block.rect.width, abs=0.6)
    # Строки стоят вплотную: низ последней — низ прямоугольника блока.
    assert by["Дай"].top == pytest.approx(block.rect.y, abs=0.6)
    assert by["милашка"].top + fs * lh == pytest.approx(block.rect.y + block.rect.height, abs=0.6)
    # Базовая линия слова — по метрикам ЕГО шрифта, а не шрифта строки.
    own = G.load_metrics(preset["accent_font"]["file"])
    half = (own.ascender + own.descender) / (2 * own.units_per_em)
    assert by["ответ"].baseline == pytest.approx(by["ответ"].size * (lh / 2 + half), abs=0.01)
    # Между базовой линией мелкой строки и верхом строчных букв слова — не дыра.
    gap = (by["ответ"].top + by["ответ"].baseline) - (by["Дай"].top + by["Дай"].baseline)
    assert gap < by["ответ"].size


@needs_skia
def test_skia_shapes_the_accent_word_with_the_second_font():
    from src.core import geometry as G

    preset, block = _spotlight()
    accent = preset["accent_font"]
    fonts = SL._Fonts(settings.fonts_dir / preset["font"]["file"], settings.emoji_font,
                      settings.fonts_dir / accent["file"])
    own = G.load_metrics(accent["file"])
    for text, size in (("ответ", 160.0), ("милашка", 160.0), ("ЛЮБОВЬ", 179.2)):
        p = fonts.paragraph(text, size, paint=SL.skia.Paint(), accent=True)
        want = G.measure_word(text, size, metrics=own, spacing_size=preset["font"]["size"])
        assert p.MaxIntrinsicWidth == pytest.approx(want, abs=0.5), text
    plain = fonts.paragraph("ответ", 160.0, paint=SL.skia.Paint())
    assert plain.MaxIntrinsicWidth != pytest.approx(want, abs=0.5)
