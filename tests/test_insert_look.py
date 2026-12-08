"""Вставка под ключевое слово — как в образцах конкурента (08.12.2026).

Говорят про машину — она появляется: кадр уходит в размытие, в верхней-средней
части всплывает вырезанный предмет без рамки, субтитр идёт ПОД ним. Здесь
закреплено то, что решает план: КОГДА вставка на экране относительно слова, ГДЕ
стоят предмет и субтитр, и чем вырезка отличается от фотографии в рамке.
Кадры (вход, парение, тень) — в `render/src/layers/Broll.tsx`; отсюда
проверяется только то, что его числа сходятся с числами плана.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from PIL import Image

from src.core import overlay_rules, overlays
from src.core.config import Settings
from src.core.edl import (
    BROLL_HOLD,
    BROLL_LEAD,
    BROLL_SPAN_MAX,
    EDL,
    AnchorTrack,
    Broll,
    BrollAnim,
    CaptionBlock,
    CaptionWord,
    Cut,
    Word,
    broll_window,
)
from src.core.geometry import broll_rect
from src.core.preset import load_preset
from src.core.render_plan import CUTOUT_CENTER, RenderPlan, build_plan
from src.pipeline.broll import FPS_RANGE, FULLSCREEN_SECONDS

BROLL_TSX = Path(__file__).resolve().parents[1] / "render" / "src" / "layers" / "Broll.tsx"
# Слово, под которое ставится картинка: звучит с 3.0 по 3.5 с.
KEY = 6


def cfg() -> Settings:
    return Settings(sub_tail=0.15, render_fps=30, render_width=1080, render_height=1920)


def cutout(tmp_path: Path) -> str:
    """Своя вырезка: красный овал 2:1 на прозрачном фоне."""
    from PIL import ImageDraw

    im = Image.new("RGBA", (400, 200), (0, 0, 0, 0))
    ImageDraw.Draw(im).ellipse((0, 0, 399, 199), fill=(200, 30, 30, 255))
    path = tmp_path / "car.png"
    im.save(path)
    return str(path)


def photo(tmp_path: Path) -> str:
    path = tmp_path / "car.jpg"
    Image.new("RGB", (400, 300), (200, 30, 30)).save(path)
    return str(path)


def edl_with(asset: str | None, aspect: float | None = 2.0, **item) -> EDL:
    words = [Word(idx=i, text=f"сл{i}", start=i * 0.5, end=i * 0.5 + 0.5) for i in range(16)]
    blocks = [
        CaptionBlock(words=[CaptionWord(word_idx=i) for i in range(k, k + 4)])
        for k in range(0, 16, 4)
    ]
    fields = dict(word_idx=KEY, duration=2.0, query="car", anim=BrollAnim.POP_IN, anchor="card",
                  asset=asset, asset_aspect=aspect)
    return EDL(
        source_duration=8.0,
        words=words,
        cuts=[Cut(src_in=0.0, src_out=8.0, reason="keep")],
        captions=blocks,
        broll=[Broll(**(fields | item))],
        preset="spotlight",
    )


# ------------------------------------------------------------------ время


def test_the_window_opens_before_the_word_and_lasts_the_duration():
    assert broll_window((3.0, 3.5), 2.0, 60.0) == pytest.approx((3.0 - BROLL_LEAD, 5.0 - BROLL_LEAD))


def test_the_window_never_starts_before_the_reel_or_ends_after_it():
    assert broll_window((0.1, 0.5), 1.5, 60.0) == pytest.approx((0.0, 1.5))
    assert broll_window((9.0, 9.5), 2.5, 10.0) == pytest.approx((9.0 - BROLL_LEAD, 10.0))


def test_a_long_word_holds_the_picture_until_it_is_fully_spoken():
    """Слово длиннее вставки: картинка стоит до его конца и ещё `BROLL_HOLD`."""
    start, end = broll_window((3.0, 5.0), 1.5, 60.0)
    assert end == pytest.approx(5.0 + BROLL_HOLD)
    # …но слово с кривыми метками не растягивает вставку без конца.
    start, end = broll_window((3.0, 30.0), 1.5, 60.0)
    assert end - start == pytest.approx(BROLL_SPAN_MAX)


def test_the_picture_stands_while_its_word_sounds(tmp_path):
    """Главное правило: когда звучит ключевое слово, предмет уже на экране."""
    plan = build_plan(edl_with(cutout(tmp_path)), "v.mp4", cfg=cfg())
    (item,) = plan.broll
    word_start, word_end = 3.0, 3.5
    assert item.start <= word_start - 0.1
    assert item.start == pytest.approx(word_start - BROLL_LEAD, abs=1e-3)
    assert item.end >= word_end + 0.2  # уход начинается после слова
    assert FULLSCREEN_SECONDS[0] <= item.end - item.start <= FULLSCREEN_SECONDS[1]


def test_the_cutout_has_arrived_by_the_time_the_word_starts():
    """Вход вырезки укладывается в `BROLL_LEAD` на любой частоте кадров, а на
    рабочих 30 fps предмет стоит целиком за 0.1 с до слова."""
    src = BROLL_TSX.read_text(encoding="utf-8")
    enter_ms = float(re.search(r"^const CUTOUT_IN_MS = ([\d.]+);", src, re.M).group(1))  # type: ignore[union-attr]

    def seconds(fps: int) -> float:  # `animFrames` из style.ts
        return max(8, round(enter_ms / 1000 * fps)) / fps

    assert all(seconds(fps) <= BROLL_LEAD for fps in FPS_RANGE)
    assert BROLL_LEAD - seconds(30) >= 0.1


def test_graphics_rules_see_the_same_window_as_the_plan(tmp_path):
    """Окно вставки у расстановки графики — то же, что у плана: иначе стикер
    встал бы на первые 0.4 с картинки."""
    edl = edl_with(cutout(tmp_path))
    plan = build_plan(edl, "v.mp4", cfg=cfg())
    (item,) = plan.broll
    window_of = overlays._word_windows(edl, edl.timeline())
    busy = overlays._blockers(edl, window_of, plan.duration, load_preset("spotlight"), cfg())
    assert [(round(a, 3), round(b, 3)) for a, b, kind in busy if kind == "broll"] == [
        (item.start, item.end)
    ]
    assert overlay_rules.broll_window is broll_window


# ------------------------------------------------------------------ место


def test_the_cutout_floats_in_the_upper_middle_and_the_caption_goes_under_it(tmp_path):
    plan = build_plan(edl_with(cutout(tmp_path)), "v.mp4", cfg=cfg())
    (item,) = plan.broll
    assert item.glass is True and item.rect is not None
    # По центру кадра, шириной 75-80 % кадра, центр — около 40 % высоты.
    assert item.rect.x + item.rect.width / 2 == pytest.approx(plan.width / 2)
    assert 0.75 <= item.rect.width / plan.width <= 0.8
    assert (item.rect.y + item.rect.height / 2) / plan.height == pytest.approx(CUTOUT_CENTER, abs=0.02)
    under = [b for b in plan.blocks if b.start < item.end and b.end > item.start]
    assert under
    for block in under:
        assert block.rect is not None
        assert block.rect.y >= item.rect.bottom  # субтитр ПОД предметом
        assert not block.rect.overlaps(item.rect)
        assert block.rect.x + block.rect.width / 2 == pytest.approx(plan.width / 2, abs=1)


def test_a_photo_keeps_the_framed_card_in_the_middle_of_its_band(tmp_path):
    """Картинка без прозрачности — прежняя карточка в рамке: не «стекло», и
    стоит посередине свободной полосы, а не у 40 %."""
    edl = edl_with(photo(tmp_path), aspect=4 / 3)
    plan = build_plan(edl, "v.mp4", cfg=cfg())
    (item,) = plan.broll
    assert item.glass is False and item.anchor == "card" and item.rect is not None
    zones = [b.rect for b in plan.blocks if b.start < item.end and b.end > item.start]
    same = broll_rect("card", load_preset("spotlight"), (plan.width, plan.height), aspect=4 / 3, zones=zones)
    assert item.rect.y == pytest.approx(same.y, abs=1) and item.rect.height == pytest.approx(same.height, abs=1)
    for zone in zones:
        assert not zone.overlaps(item.rect)


def test_the_wish_for_a_centre_never_leaves_the_free_band():
    """`center` двигает карточку ВНУТРИ свободной полосы: гарантия «картинка не
    пересекает субтитр» важнее желаемой высоты."""
    from src.core.geometry import Rect, broll_free_band

    preset = load_preset("spotlight")
    frame = (1080, 1920)
    for zone in (Rect(100, 700, 880, 200), Rect(100, 300, 880, 200), Rect(100, 1500, 880, 200)):
        top, bottom = broll_free_band(preset, frame, zones=[zone])
        rect = broll_rect("card", preset, frame, aspect=2.0, zones=[zone], center=0.40)
        assert rect.y >= top - 1e-6 and rect.bottom <= bottom + 1e-6
        assert not rect.overlaps(zone)


def test_a_block_under_the_card_does_not_follow_the_head(tmp_path):
    """Под вставкой говорящий размыт: блок стоит под предметом, а не ходит за
    головой — путь увёл бы его с места, от которого карточка считала полосу."""
    from src.core.track import FaceTrack, TrackPoint

    edl = edl_with(cutout(tmp_path))
    for block in edl.captions:
        block.anchor_track = AnchorTrack()
    track = FaceTrack(
        fps=30,
        points=[
            TrackPoint(f=i, cx=0.45 + 0.1 * (i % 60) / 60, cy=0.35, h=0.25, conf=0.9)
            for i in range(8 * 30 + 1)
        ],
    )
    plan = build_plan(edl, "v.mp4", cfg=cfg(), track=track)
    (item,) = plan.broll
    under = [b for b in plan.blocks if b.start < item.end and b.end > item.start]
    away = [b for b in plan.blocks if b.end <= item.start or b.start >= item.end]
    assert under and all(b.anchor_path is None for b in under)
    assert away and any(b.anchor_path for b in away)


# ------------------------------------------------------------------ вид


def test_the_cutout_has_no_frame_and_the_photo_keeps_one():
    """В `Broll.tsx` у вырезки нет ни рамки, ни заливки, ни обрезки по боксу —
    только тень по контуру; стеклянная рамка (04-08.12.2026) убрана."""
    src = BROLL_TSX.read_text(encoding="utf-8")
    assert "GLASS_FILL" not in src and "GLASS_EDGE" not in src and "GLASS_POP" not in src
    assert 'const cutout = isCard && item.glass === true;' in src
    assert 'overflow: cutout ? "visible" : "hidden"' in src
    assert "border: cutout ? undefined :" in src
    assert "drop-shadow(" in src
    numbers = {
        name: float(re.search(rf"^const {name} = ([\d.]+);", src, re.M).group(1))  # type: ignore[union-attr]
        for name in ("CUTOUT_BACKDROP_MS", "CUTOUT_IN_MS", "CUTOUT_FLOAT", "CARD_POP", "BACKDROP_BRIGHTNESS")
    }
    assert numbers["CUTOUT_BACKDROP_MS"] == 200 and numbers["CUTOUT_IN_MS"] == 250
    assert numbers["CARD_POP"] == 0.9  # вход: с 0.9 до 1
    assert 0.005 <= numbers["CUTOUT_FLOAT"] <= 0.01  # размах 1-2 % высоты кадра
    assert 0.35 <= numbers["BACKDROP_BRIGHTNESS"] <= 0.65


# ------------------------------------------------------------------ старые листы


def test_an_old_sheet_with_a_missing_picture_still_builds(tmp_path):
    """Лист, сохранённый до этой правки: вставка на секунду, файла картинки на
    диске уже нет, пропорция не записана. План обязан собраться — карточкой в
    рамке (прозрачность по отсутствующему файлу не узнать)."""
    data = edl_with(str(tmp_path / "нет.png"), aspect=None, duration=1.0).model_dump(mode="json")
    del data["broll"][0]["asset_aspect"], data["broll"][0]["kb_dir"]
    plan = build_plan(EDL(**data), "v.mp4", cfg=cfg())
    (item,) = plan.broll
    assert item.glass is False and item.rect is not None
    assert item.start == pytest.approx(3.0 - BROLL_LEAD, abs=1e-3)
    assert item.end - item.start >= 1.0
    again = RenderPlan.from_dict(plan.to_dict())
    assert (again.broll[0].start, again.broll[0].end) == (item.start, item.end)


def test_an_old_plan_without_new_fields_still_loads(tmp_path):
    plan = build_plan(edl_with(cutout(tmp_path)), "v.mp4", cfg=cfg())
    old = plan.to_dict()
    for key in ("glass", "aspect", "kb_dir"):
        old["broll"][0].pop(key, None)
    item = RenderPlan.from_dict(old).broll[0]
    assert item.glass is False and item.rect is not None
