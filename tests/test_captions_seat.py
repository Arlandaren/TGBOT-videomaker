"""Место блока субтитров у говорящего и вид темы по умолчанию (`core.seat`).

Образцы владельца 08.12.2026: блок стоит у груди говорящего со сдвигом к нему,
первый блок ролика — наверху у головы; мелкая строка обычным гротеском, большое
слово широким тяжёлым шрифтом со свечением. И жалоба 03.12.2026, которую
нельзя вернуть: «субтитры постоянно меняют положение».
"""

from __future__ import annotations

import json

import pytest

from src.core import seat
from src.core.config import Settings
from src.core.edl import EDL, CaptionBlock, CaptionWord, Cut, Emphasis, Word
from src.core.geometry import Rect, load_metrics, safe_margin_x
from src.core.options import FALLBACK_FONT, readable_font
from src.core.preset import load_preset
from src.core.render_plan import FACE_MIN_CONF, RenderPlan, build_plan
from src.core.track import FaceTrack, TrackPoint

FRAME = (1080, 1920)
W, H = FRAME


def cfg() -> Settings:
    return Settings(sub_tail=0.15, render_fps=30, render_width=W, render_height=H)


def track_of(*spans: tuple[float, float, float, float, float], conf: float = 0.9) -> FaceTrack:
    """Трек из кусков (с, по, cx, cy, h) в секундах и долях кадра."""
    points = []
    for start, end, cx, cy, h in spans:
        points += [
            TrackPoint(f=f, cx=cx, cy=cy, h=h, conf=conf)
            for f in range(round(start * 30), round(end * 30))
        ]
    return FaceTrack(fps=30, points=points)


def steady_edl(blocks: int = 4, *, preset: str = "spotlight") -> EDL:
    """Лист, как его пишет режиссёр: блоки внизу, в каждом три слова, одно выделено."""
    words = [
        Word(idx=i, text=f"слово{i}", start=i * 0.5, end=i * 0.5 + 0.4)
        for i in range(blocks * 3)
    ]
    captions = [
        CaptionBlock(
            words=[
                CaptionWord(word_idx=3 * b),
                CaptionWord(word_idx=3 * b + 1, emphasis=Emphasis.ACCENT),
                CaptionWord(word_idx=3 * b + 2),
            ],
            position="bottom",
            quiet=False,
        )
        for b in range(blocks)
    ]
    return EDL(
        source_duration=blocks * 1.5 + 0.5,
        words=words,
        cuts=[Cut(src_in=0.0, src_out=blocks * 1.5 + 0.5, reason="keep")],
        captions=captions,
        preset=preset,
    )


def plan_of(edl: EDL, track: FaceTrack | None, **kw) -> RenderPlan:
    return build_plan(
        edl, "v.mp4", apply_cuts=False, cfg=cfg(), preset=load_preset(edl.preset), track=track, **kw
    )


HOME = Rect(340.0, 1334.0, 400.0, 206.0)  # блок внизу по центру кадра


# ------------------------------------------------------------------ место: формулы


def test_the_seat_is_pulled_to_the_face_but_not_past_the_limit():
    near = seat.chest_seat(seat.Face(cx=0.6 * W, cy=0.45 * H, h=0.12 * H), FRAME)
    assert near.x == pytest.approx(0.6 * W)
    far = seat.chest_seat(seat.Face(cx=0.9 * W, cy=0.45 * H, h=0.12 * H), FRAME)
    assert far.x == pytest.approx((0.5 + seat.SEAT_MAX_SHIFT) * W)
    left = seat.chest_seat(seat.Face(cx=0.05 * W, cy=0.45 * H, h=0.12 * H), FRAME)
    assert left.x == pytest.approx((0.5 - seat.SEAT_MAX_SHIFT) * W)


def test_the_seat_is_at_chest_level_below_the_chin():
    face = seat.Face(cx=0.5 * W, cy=0.45 * H, h=0.12 * H)
    place = seat.chest_seat(face, FRAME)
    below = (place.y - face.chin) / face.h
    assert 1.2 <= below <= 1.6
    rect = seat.seat_rect(place, HOME, FRAME, safe_x=54.0)
    assert rect.center_y == pytest.approx(place.y, abs=1.0)
    assert rect.y >= face.chin + seat.SEAT_CHIN_GAP * face.h - 1.0
    assert rect.bottom <= HOME.bottom  # не ниже прежнего места внизу
    assert (rect.width, rect.height) == (HOME.width, HOME.height)


def test_a_close_up_keeps_the_block_at_its_home_height():
    """Крупный план: грудь уже под кадром — блок стоит по высоте там же, где стоял."""
    face = seat.Face(cx=0.62 * W, cy=0.42 * H, h=0.32 * H)
    rect = seat.seat_rect(seat.chest_seat(face, FRAME), HOME, FRAME, safe_x=54.0)
    assert rect.y == HOME.y
    assert rect.center_x == pytest.approx(0.62 * W, abs=1.0)


def test_a_wide_block_stays_inside_the_safe_zone():
    wide = Rect(90.0, 1334.0, 900.0, 206.0)
    place = seat.chest_seat(seat.Face(cx=0.85 * W, cy=0.45 * H, h=0.12 * H), FRAME)
    rect = seat.seat_rect(place, wide, FRAME, safe_x=54.0)
    assert rect.x >= 54.0 and rect.right <= W - 54.0
    wider = Rect(-10.0, 1334.0, 1100.0, 206.0)  # шире зоны — стоит по центру, как стоял
    assert seat.seat_rect(place, wider, FRAME, safe_x=54.0).x == wider.x


def test_the_shift_is_a_whole_number_of_pixels():
    """Дробная часть координат остаётся домашней: буквы растрируются как внизу."""
    home = Rect(340.37, 1334.62, 400.0, 206.0)
    place = seat.chest_seat(seat.Face(cx=0.613 * W, cy=0.4471 * H, h=0.1213 * H), FRAME)
    rect = seat.seat_rect(place, home, FRAME, safe_x=54.0)
    assert (rect.x - home.x) == pytest.approx(round(rect.x - home.x))
    assert (rect.y - home.y) == pytest.approx(round(rect.y - home.y))


def test_no_face_or_a_weak_track_gives_no_seat():
    assert seat.median_face(None, 0.0, 1.0, FRAME, min_conf=FACE_MIN_CONF) is None
    empty = FaceTrack(fps=30, points=[])
    assert seat.median_face(empty, 0.0, 1.0, FRAME, min_conf=FACE_MIN_CONF) is None
    unsure = track_of((0.0, 2.0, 0.6, 0.45, 0.12), conf=0.2)
    assert seat.median_face(unsure, 0.0, 1.0, FRAME, min_conf=FACE_MIN_CONF) is None
    # Лицо видно на трети кадров блока — этого мало.
    brief = track_of((0.0, 0.3, 0.6, 0.45, 0.12))
    assert seat.median_face(brief, 0.0, 1.0, FRAME, min_conf=FACE_MIN_CONF) is None
    seen = seat.median_face(track_of((0.0, 2.0, 0.6, 0.45, 0.12)), 0.0, 1.0, FRAME,
                            min_conf=FACE_MIN_CONF)
    assert seen is not None and seen.cx == pytest.approx(0.6 * W)


def test_the_face_of_a_block_is_a_median_not_a_mean():
    """Склейка в конце блока не сдвигает место: большая часть кадров — прежняя."""
    track = track_of((0.0, 0.8, 0.6, 0.45, 0.12), (0.8, 1.1, 0.3, 0.6, 0.2))
    face = seat.median_face(track, 0.0, 1.0, FRAME, min_conf=FACE_MIN_CONF)
    assert face is not None
    assert face.cx == pytest.approx(0.6 * W) and face.h == pytest.approx(0.12 * H)


def test_the_place_holds_until_the_speaker_moves_noticeably():
    was = seat.Seat(x=600.0, y=1300.0, ceiling=1050.0)
    nudge = seat.Seat(x=600.0 + 0.07 * W, y=1300.0 + 0.05 * H, ceiling=1100.0)
    assert seat.settle(was, nudge, FRAME) is was
    aside = seat.Seat(x=600.0 + 0.09 * W, y=1300.0, ceiling=1050.0)
    assert seat.settle(was, aside, FRAME) is aside
    lower = seat.Seat(x=600.0, y=1300.0 + 0.07 * H, ceiling=1150.0)
    assert seat.settle(was, lower, FRAME) is lower
    assert seat.settle(None, nudge, FRAME) is nudge


def test_the_hook_goes_up_beside_the_head_when_there_is_room():
    face = seat.Face(cx=0.55 * W, cy=0.45 * H, h=0.12 * H)
    place = seat.chest_seat(face, FRAME)
    rect = seat.hook_rect(face, place, HOME, FRAME, safe_x=54.0, top=96.0)
    assert rect is not None
    assert rect.y == pytest.approx(seat.HOOK_TOP * H, abs=1.0)
    assert rect.bottom <= face.head_top - seat.HOOK_HEAD_GAP * face.h + 1.0
    assert rect.center_x == pytest.approx(0.55 * W, abs=1.0)


def test_the_hook_moves_up_to_clear_the_head_or_refuses():
    # Голова выше: блок поднимается над `HOOK_TOP`, пока есть куда.
    face = seat.Face(cx=0.5 * W, cy=0.36 * H, h=0.12 * H)
    rect = seat.hook_rect(face, seat.chest_seat(face, FRAME), HOME, FRAME, safe_x=54.0, top=96.0)
    assert rect is not None and 96.0 <= rect.y < seat.HOOK_TOP * H
    assert rect.bottom <= face.head_top - seat.HOOK_HEAD_GAP * face.h + 1.0
    # Лицо в верхней трети кадра — наверху места нет.
    high = seat.Face(cx=0.5 * W, cy=0.3 * H, h=0.1 * H)
    assert seat.hook_rect(high, seat.chest_seat(high, FRAME), HOME, FRAME, 54.0, 96.0) is None
    # Крупный план: над макушкой блок не помещается.
    big = seat.Face(cx=0.5 * W, cy=0.4 * H, h=0.3 * H)
    assert seat.hook_rect(big, seat.chest_seat(big, FRAME), HOME, FRAME, 54.0, 96.0) is None


# ------------------------------------------------------------------ место: план


def test_blocks_stand_at_the_speakers_chest_and_lean_to_them():
    track = track_of((0.0, 10.0, 0.58, 0.45, 0.12))
    plan = plan_of(steady_edl(), track)
    plain = plan_of(steady_edl(), None)
    safe = safe_margin_x(load_preset("spotlight").scaled(H), W)
    for block, home in zip(plan.blocks[1:], plain.blocks[1:]):
        assert block.seated and block.position == "bottom"
        assert block.rect.center_x == pytest.approx(0.58 * W, abs=1.0)
        assert block.rect.x >= safe and block.rect.right <= W - safe
        chin = (0.45 + 0.06) * H
        assert 1.2 <= (block.rect.center_y - chin) / (0.12 * H) <= 1.6
        assert block.rect.bottom <= home.rect.bottom
        assert (block.rect.width, block.rect.height) == (home.rect.width, home.rect.height)
        assert block.anchor_path is None  # внутри блока место не меняется
        assert [[w.text for w in line] for line in block.lines] == [
            [w.text for w in line] for line in home.lines
        ]


def test_without_a_face_blocks_stay_at_the_bottom_centre():
    plain = plan_of(steady_edl(), None)
    for name, track in (
        ("пустой трек", FaceTrack(fps=30, points=[])),
        ("неуверенный трек", track_of((0.0, 10.0, 0.58, 0.45, 0.12), conf=0.2)),
    ):
        plan = plan_of(steady_edl(), track)
        assert [b.rect for b in plan.blocks] == [b.rect for b in plain.blocks], name
        assert not any(b.seated for b in plan.blocks), name
    for block in plain.blocks:
        assert block.rect.center_x == pytest.approx(W / 2)
        assert block.position == "bottom" and not block.seated


def test_other_themes_and_the_switch_leave_blocks_where_they_were(monkeypatch):
    track = track_of((0.0, 10.0, 0.58, 0.45, 0.12))
    glass = plan_of(steady_edl(preset="glass"), track)
    assert not any(b.seated for b in glass.blocks)
    assert [b.rect for b in glass.blocks] == [
        b.rect for b in plan_of(steady_edl(preset="glass"), None).blocks
    ]
    monkeypatch.setenv("CAPTION_SEAT", "0")
    off = plan_of(steady_edl(), track)
    assert not any(b.seated for b in off.blocks)


def test_a_small_move_of_the_speaker_does_not_move_the_next_block():
    """Жалоба 03.12.2026: «субтитры постоянно меняют положение»."""
    track = track_of(
        (0.0, 3.0, 0.54, 0.45, 0.12),
        (3.0, 4.5, 0.58, 0.47, 0.12),   # сдвиг на 4 % ширины и 2 % высоты
        (4.5, 10.0, 0.56, 0.44, 0.125),
    )
    blocks = plan_of(steady_edl(), track).blocks[1:]
    assert all(b.seated for b in blocks)
    assert len({round(b.rect.center_x, 3) for b in blocks}) == 1
    assert len({round(b.rect.center_y, 3) for b in blocks}) == 1


def test_a_noticeable_move_takes_the_next_block_along():
    track = track_of((0.0, 3.0, 0.42, 0.45, 0.12), (3.0, 10.0, 0.58, 0.45, 0.12))
    blocks = plan_of(steady_edl(), track).blocks
    assert blocks[1].rect.center_x == pytest.approx(0.42 * W, abs=1.0)
    assert blocks[3].rect.center_x == pytest.approx(0.58 * W, abs=1.0)
    assert all(b.anchor_path is None for b in blocks)  # переезд без движения


def test_a_blink_of_the_track_keeps_the_place_and_a_long_gap_returns_home():
    seen = track_of((0.0, 1.5, 0.58, 0.45, 0.12))
    plan = plan_of(steady_edl(6), seen)
    home = plan_of(steady_edl(6), None)
    assert plan.blocks[1].seated  # лица уже нет, но оно было только что
    assert plan.blocks[1].rect.center_x == pytest.approx(0.58 * W, abs=1.0)
    assert not plan.blocks[5].seated and plan.blocks[5].rect == home.blocks[5].rect


def test_the_first_block_stands_at_the_top_beside_the_head():
    track = track_of((0.0, 10.0, 0.56, 0.45, 0.12))
    first, second = plan_of(steady_edl(), track).blocks[:2]
    assert first.seated and first.position == "top"
    assert first.rect.y == pytest.approx(seat.HOOK_TOP * H, abs=1.0)
    assert first.rect.bottom < (0.45 - seat.HEAD_TOP * 0.12) * H
    assert first.rect.center_x == pytest.approx(0.56 * W, abs=1.0)
    assert second.seated and second.position == "bottom"  # наверху только первый


def test_the_first_block_goes_to_the_chest_when_the_head_is_high():
    track = track_of((0.0, 10.0, 0.58, 0.30, 0.12))
    first = plan_of(steady_edl(), track).blocks[0]
    assert first.seated and first.position == "bottom"
    assert first.rect.y > (0.30 + 0.06) * H


def test_a_block_never_lands_on_the_face():
    """Лицо за время блока опустилось туда, где блоку место по медиане, — блок
    остаётся внизу, а не ложится на рот."""
    from src.core.render_plan import FACE_GUARD_DOWN, FACE_GUARD_UP, FACE_WIDTH_RATIO

    track = track_of((0.0, 0.9, 0.5, 0.40, 0.1), (0.9, 1.6, 0.5, 0.66, 0.1), (1.6, 10.0, 0.5, 0.40, 0.1))
    plan = plan_of(steady_edl(), track)
    for block in plan.blocks:
        for f in range(round(block.start * 30), round(block.end * 30) + 1):
            p = track.at(f)
            if p is None:
                continue
            top, low = (p.cy - FACE_GUARD_UP * p.h) * H, (p.cy + FACE_GUARD_DOWN * p.h) * H
            half = FACE_WIDTH_RATIO * p.h * H / 2
            covered = (
                block.rect.y < low and block.rect.bottom > top
                and block.rect.x < p.cx * W + half and block.rect.right > p.cx * W - half
            )
            assert not covered or not block.seated, (block.start, f)


def test_glass_cards_and_explicit_places_are_not_moved():
    track = track_of((0.0, 10.0, 0.58, 0.45, 0.12))
    edl = steady_edl()
    edl.captions[1].panel = True
    edl.captions[2].position = "center"
    plan = plan_of(edl, track)
    home = plan_of(edl, None)
    assert not plan.blocks[1].seated and plan.blocks[1].rect == home.blocks[1].rect
    assert not plan.blocks[2].seated and plan.blocks[2].rect == home.blocks[2].rect
    assert plan.blocks[3].seated


# ------------------------------------------------------------------ старые листы и планы


def test_the_plan_carries_the_seat_and_old_plans_still_load():
    plan = plan_of(steady_edl(), track_of((0.0, 10.0, 0.58, 0.45, 0.12)))
    data = json.loads(json.dumps(plan.to_dict()))
    again = RenderPlan.from_dict(data)
    assert [b.seated for b in again.blocks] == [b.seated for b in plan.blocks]
    for kept, built in zip(again.blocks, plan.blocks):
        assert (kept.rect.x, kept.rect.y) == pytest.approx((built.rect.x, built.rect.y), abs=0.01)
    for block in data["blocks"]:
        block.pop("seated")
    for key in ("follow_speaker", "accent_glow"):
        data["preset"]["caption"].pop(key)
    old = RenderPlan.from_dict(data)
    assert not any(b.seated for b in old.blocks)


def test_an_old_saved_sheet_is_rebuilt_without_a_crash():
    """Лист, сохранённый до 08.12.2026: блоки внизу, новых полей нет, шрифт темы."""
    raw = json.loads(steady_edl().model_dump_json())
    for block in raw["captions"]:
        for key in ("quiet", "anchor_track", "panel", "item", "emoji", "size", "layout"):
            block.pop(key, None)
    edl = EDL(**raw)
    for track in (None, track_of((0.0, 10.0, 0.58, 0.45, 0.12)), track_of((2.0, 3.0, 0.2, 0.9, 0.5))):
        plan = plan_of(edl, track)
        assert len(plan.blocks) == 4
        assert all(b.rect is not None for b in plan.blocks)
        RenderPlan.from_dict(json.loads(json.dumps(plan.to_dict())))


# ------------------------------------------------------------------ вид темы


def test_the_small_line_is_a_regular_weight_and_the_big_word_is_wide_and_heavy():
    spot = load_preset("spotlight")
    assert spot.font.file == "GolosText-Regular.ttf" and spot.font.weight == 400
    assert spot.accent_font is not None
    assert spot.accent_font.file == "Unbounded-ExtraBold.ttf" and spot.accent_font.weight == 800
    assert spot.caption.follow_speaker and 0.3 <= spot.caption.accent_glow <= 0.8
    # Остальные темы не светятся и стоят где стояли.
    glass = load_preset("glass")
    assert not glass.caption.follow_speaker and glass.caption.accent_glow == 0.0


def test_sizes_are_those_of_the_sample():
    """Высота строчных мелкой строки — 1.6–1.8 % высоты кадра, большое слово
    крупнее неё в 2.2–2.5 раза; блок не растёт, размер один на весь ролик."""
    spot = load_preset("spotlight").scaled(H)
    small, big = load_metrics(spot.font.file), load_metrics(spot.accent_font.file)
    small_x = spot.font.size * small.x_height / small.units_per_em
    assert 0.016 <= small_x / H <= 0.018
    big_size = spot.font.size * spot.animation.accent_scale * spot.accent_font.scale
    assert 2.2 <= (big_size * big.x_height / big.units_per_em) / small_x <= 2.5
    assert spot.caption.fill_max_scale == 1.0


def test_the_big_word_keeps_its_case_and_its_own_line():
    edl = steady_edl(1)
    edl.words[1].text = "Тачку"
    block = plan_of(edl, None).blocks[0]
    assert [[w.text for w in line] for line in block.lines] == [["слово0"], ["Тачку"], ["слово2"]]


def test_a_long_big_word_is_fitted_into_the_line():
    edl = steady_edl(1)
    edl.words[1].text = "достопримечательность"
    spot = load_preset("spotlight").scaled(H)
    block = plan_of(edl, None).blocks[0]
    assert block.rect.width <= W - 2 * safe_margin_x(spot, W) + 0.5
    word = block.lines[1][0]
    assert word.size < spot.font.size * spot.animation.accent_scale


def test_tajik_letters_send_the_clip_to_the_fallback_font():
    """В Unbounded (и в Jost до него) нет ғ қ ҳ ҷ ӣ ӯ — ролик уходит на запасной
    шрифт целиком; русский остаётся в шрифте темы."""
    spot = load_preset("spotlight")
    big = load_metrics(spot.accent_font.file)
    assert not set("ғқҳҷӣӯ") & set(big.advances)
    assert readable_font(spot, "theme", ["ҳамаи", "қисми", "ӯ"]) == FALLBACK_FONT
    assert readable_font(spot, "theme", ["Привет", "мир", "ёж"]) == "theme"
    # Мелкая строка таджикские буквы несёт: дело только в большом слове.
    assert set("ғқҳҷӣӯ") <= set(load_metrics(spot.font.file).advances)


def test_a_yellow_like_the_sample_is_among_the_accents():
    from src.core.options import ACCENTS, apply_accent
    from src.core.preset import hex_to_rgb

    r, g, b = hex_to_rgb(ACCENTS["amber"][1])
    assert r > 240 and g > 200 and b < 90
    assert apply_accent(load_preset("spotlight"), "amber").colors.accent == ACCENTS["amber"][1]


# ------------------------------------------------------------------ Skia


def _skia_plan(track: FaceTrack | None) -> RenderPlan:
    return plan_of(steady_edl(), track)


def test_skia_draws_the_new_pair_of_fonts_itself():
    from src.pipeline import skia_layer as SL

    plan = _skia_plan(track_of((0.0, 10.0, 0.58, 0.45, 0.12)))
    assert plan.preset["accent_font"]["file"] in SL.SKIA_ACCENT_FONTS
    assert all(SL.owns_block(plan, b) for b in plan.blocks)


def test_skia_lays_a_seated_block_out_in_its_rect():
    from src.pipeline import skia_layer as SL

    if SL.skia is None:
        pytest.skip("нет skia-python")
    plan = _skia_plan(track_of((0.0, 10.0, 0.58, 0.45, 0.12)))
    for index, block in enumerate(plan.blocks):
        lay = SL.layout_block(plan, index)
        left = min(w.x for w in lay.words)
        right = max(w.x + w.width for w in lay.words)
        assert left >= block.rect.x - 0.5 and right <= block.rect.right + 0.5
        assert min(w.top for w in lay.words) >= block.rect.y - 0.5


def test_only_the_big_word_glows_and_in_its_own_colour():
    from src.pipeline import skia_layer as SL

    plan = _skia_plan(None)
    words = plan.blocks[0].words
    plain, loud = words[0], words[1]
    assert SL._glow(plan.preset, plain, 60.0, "#FDFAF2") == (0.0, 0.0)
    radius, alpha = SL._glow(plan.preset, loud, 126.0, "#FFD60A")
    assert radius == SL._js_round(126.0 * SL.GLOW_RADIUS) and alpha == plan.preset["caption"]["accent_glow"]
    dull = dict(plan.preset, caption=dict(plan.preset["caption"], accent_glow=0.0))
    assert SL._glow(dull, loud, 126.0, "#FFD60A") == (0.0, 0.0)


def test_the_glow_is_painted_around_the_big_word():
    from src.pipeline import skia_layer as SL

    if SL.skia is None:
        pytest.skip("нет skia-python")
    import numpy as np

    from src.core.config import settings

    plan = _skia_plan(None)
    dull = RenderPlan.from_dict(json.loads(json.dumps(plan.to_dict())))
    dull.preset["caption"]["accent_glow"] = 0.0
    fonts = SL._Fonts(
        settings.fonts_dir / plan.preset["font"]["file"],
        settings.fonts_dir / "нет-такого-эмодзи.ttf",
        settings.fonts_dir / plan.preset["accent_font"]["file"],
    )

    def ink(p: RenderPlan) -> tuple[int, float]:
        lay = SL.layout_block(p, 0)
        box = next(w for w in lay.words if w.word.emphasis == "accent")
        pixels = SL.word_sprite(fonts, lay.preset, box, "#FFD60A").pixels
        return pixels.shape[0], float(np.asarray(pixels[..., 3], dtype=np.float64).sum())

    (lit_h, lit), (flat_h, flat) = ink(plan), ink(dull)
    # Ореол шире тени и добавляет краски вокруг букв.
    assert lit_h >= flat_h and lit > flat * 1.02


# ------------------------------------------------------------------ браузер


def test_the_browser_puts_a_seated_block_into_its_rect_and_draws_the_glow():
    """Текстовая проверка: исполнить TSX вне композиции нечем, а оба рендерера
    обязаны ставить блок в одно место и светить одним радиусом."""
    from pathlib import Path

    from src.pipeline import skia_layer as SL

    root = Path(__file__).resolve().parents[1]
    tsx = (root / "render" / "src" / "layers" / "Captions.tsx").read_text(encoding="utf-8")
    types = (root / "render" / "src" / "types.ts").read_text(encoding="utf-8")
    assert "block.seated" in tsx and "seated?: boolean" in types
    assert 'alignItems: spot ? "flex-start"' in tsx
    assert f"const GLOW_RADIUS = {SL.GLOW_RADIUS};" in tsx
    assert "accent_glow?: number" in types and "follow_speaker?: boolean" in types


# ------------------------------------------------ стыки: сцена, вставка, двое в кадре


def _overlaps(a: Rect, b: Rect) -> bool:
    return a.x < b.x + b.width and a.x + a.width > b.x and a.y < b.y + b.height and a.y + a.height > b.y


def test_blocks_that_run_with_a_scene_stay_home():
    """Под сценой графики кадр перекроен: блок у груди лёг бы на её окно."""
    track = track_of((0.0, 10.0, 0.56, 0.30, 0.08))
    edl = steady_edl()
    home = plan_of(edl, None).blocks
    blocks = plan_of(edl, track, home_spans=[(1.6, 2.9)]).blocks
    assert not blocks[1].seated and blocks[1].rect == home[1].rect
    assert blocks[3].seated  # сцена кончилась — блок снова у говорящего
    assert all(b.seated for b in plan_of(edl, track).blocks)  # без сцены сидят все


def test_a_scene_window_keeps_its_size_and_its_blocks_under_it():
    """Сквозь `dressed_plan`: окно сцены то же, что при блоках внизу, и ни один
    блок, идущий вместе со сценой, на него не лёг."""
    from src.core.overlay_models import Scene, SceneItem, Visuals
    from src.core.overlays import dressed_plan

    words = [Word(idx=i, text=f"слово{i}", start=i * 0.5, end=i * 0.5 + 0.45) for i in range(24)]
    captions = [
        CaptionBlock(
            words=[
                CaptionWord(word_idx=k),
                CaptionWord(word_idx=k + 1, emphasis=Emphasis.ACCENT),
                CaptionWord(word_idx=k + 2),
            ],
            position="bottom",
            quiet=False,
        )
        for k in range(0, 24, 3)
    ]
    scene = Scene(
        layout="card_top", word_from=6, word_to=17, heading="Три шага",
        items=[SceneItem(kind="chip", word_idx=7, text="первый шаг"),
               SceneItem(kind="chip", word_idx=10, text="второй шаг")],
    )
    edl = EDL(
        source_duration=12.5, words=words, cuts=[Cut(src_in=0.0, src_out=12.5, reason="keep")],
        captions=captions, preset="spotlight", visuals=Visuals(scenes=[scene]),
    )

    def dressed(track: FaceTrack | None):
        plan = dressed_plan(
            build_plan, edl, "v.mp4", track=track, apply_cuts=False, cfg=cfg(),
            preset=load_preset("spotlight"), fps=30, width=W, height=H,
        )
        made = plan.meta["visuals"]["scenes"][0]
        return plan, made

    for face in ((0.56, 0.30, 0.08), (0.56, 0.45, 0.12)):
        plan, made = dressed(track_of((0.0, 14.0, *face)))
        _, plain = dressed(None)
        assert made["window"] == plain["window"], face
        assert made.get("heading") == plain.get("heading")
        window = Rect(**{k: made["window"][k] for k in ("x", "y", "width", "height")})
        for block in plan.blocks:
            if block.start < made["end"] and block.end > made["start"]:
                assert not block.seated and not _overlaps(block.rect, window), (face, block.start)
        assert any(b.seated for b in plan.blocks)  # вне сцены блоки у говорящего


def _cutout(tmp_path, size=(400, 400)) -> str:
    from PIL import Image, ImageDraw

    im = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(im).ellipse((0, 0, size[0] - 1, size[1] - 1), fill=(200, 30, 30, 255))
    path = tmp_path / "thing.png"
    im.save(path)
    return str(path)


def _with_picture(asset: str, *, word: int = 6, aspect: float = 1.0) -> EDL:
    from src.core.edl import Broll, BrollAnim

    edl = steady_edl(6)
    edl.broll = [Broll(word_idx=word, duration=2.0, query="thing", anim=BrollAnim.POP_IN,
                       anchor="card", asset=asset, asset_aspect=aspect)]
    return edl


@pytest.mark.parametrize("face", [(0.56, 0.30, 0.08), (0.56, 0.40, 0.07), (0.56, 0.45, 0.12)])
def test_a_block_under_a_cutout_stands_below_it_and_leaves_it_full_size(tmp_path, face):
    """Вставка-вырезка: говорящий размыт, блок стоит под предметом по центру,
    а предмет того же размера, что при блоках внизу."""
    from src.core.render_plan import INSERT_CAPTION_Y

    edl = _with_picture(_cutout(tmp_path))
    plan = plan_of(edl, track_of((0.0, 12.0, *face)))
    plain = plan_of(edl, None)
    pic, pic_plain = plan.broll[0], plain.broll[0]
    assert pic.glass and (pic.rect.width, pic.rect.height) == (pic_plain.rect.width, pic_plain.rect.height)
    under = [b for b in plan.blocks if b.start < pic.end and b.end > pic.start]
    inside = [b for b in under if b.start >= pic.start - 0.2 and b.end <= pic.end + 0.2]
    assert inside
    for block in under:
        assert not _overlaps(block.rect, pic.rect)
        assert block.rect.y > pic.rect.y + pic.rect.height - 1  # текст ПОД предметом
    for block in inside:
        assert block.rect.center_y == pytest.approx(INSERT_CAPTION_Y * H, abs=1.0)
        assert block.rect.center_x == pytest.approx(W / 2, abs=1.0)
    after = [b for b in plan.blocks if b.start >= pic.end]
    assert after and all(b.seated for b in after)  # после вставки блок снова у груди


def test_a_block_under_a_photo_card_stays_at_the_bottom(tmp_path):
    from PIL import Image

    photo = tmp_path / "photo.jpg"
    Image.new("RGB", (400, 300), (90, 120, 150)).save(photo)
    edl = _with_picture(str(photo), aspect=4 / 3)
    plan = plan_of(edl, track_of((0.0, 12.0, 0.56, 0.45, 0.12)))
    home = plan_of(edl, None)
    pic = plan.broll[0]
    assert not pic.glass and pic.rect == home.broll[0].rect
    for block, at_home in zip(plan.blocks, home.blocks):
        if block.start < pic.end and block.end > pic.start:
            assert not block.seated and block.rect == at_home.rect


def _people(track: FaceTrack, other: tuple[float, float, float], seconds: float = 10.0) -> FaceTrack:
    from src.core.track import PersonBox

    lead = track.points[0]
    boxes = []
    for i in range(round(seconds * 2)):
        boxes.append(PersonBox(t=i / 2, cx=lead.cx, cy=lead.cy, h=lead.h))
        boxes.append(PersonBox(t=i / 2, cx=other[0], cy=other[1], h=other[2]))
    return track.model_copy(update={"group": True, "people": boxes})


@pytest.mark.parametrize(
    "lead, other",
    [
        ((0.36, 0.30, 0.10), (0.70, 0.52, 0.10)),  # один стоит, второй сидит рядом
        ((0.40, 0.28, 0.11), (0.66, 0.50, 0.09)),  # взрослый и ребёнок
        ((0.30, 0.40, 0.10), (0.70, 0.41, 0.10)),  # двое на одной высоте
    ],
)
def test_with_two_people_a_block_never_lands_on_the_second_face(lead, other):
    from src.core.render_plan import FACE_GUARD_DOWN, FACE_GUARD_UP, FACE_WIDTH_RATIO

    track = _people(track_of((0.0, 10.0, *lead)), other)
    fh = other[2] * H
    half = FACE_WIDTH_RATIO * fh / 2
    face = Rect(other[0] * W - half, other[1] * H - FACE_GUARD_UP * fh, 2 * half,
                (FACE_GUARD_UP + FACE_GUARD_DOWN) * fh)
    blocks = plan_of(steady_edl(), track).blocks
    assert not any(_overlaps(b.rect, face) for b in blocks)
    # Без проб второго человека тот же блок лёг бы на него (кроме случая, где
    # люди на одной высоте и грудь первого ниже лица второго).
    blind = plan_of(steady_edl(), track.model_copy(update={"people": []})).blocks
    if other[1] > lead[1] + 0.15:
        assert any(_overlaps(b.rect, face) for b in blind)


def test_an_old_track_without_people_still_loads():
    raw = json.loads(track_of((0.0, 1.0, 0.5, 0.4, 0.1)).model_dump_json())
    raw.pop("people")
    raw.pop("group")
    old = FaceTrack.model_validate(raw)
    assert old.people == [] and not old.group
    assert plan_of(steady_edl(), old).blocks


# ------------------------------------------------------- место у говорящего по темам

SEATED_THEMES = (
    "spotlight boardwalk bold chisel cursive deco_line editorial feather heavyweight "
    "mariable marker modernist nouveau script silk slant"
).split()
HOME_THEMES = "glass invitation notebook press pulse widescreen".split()


def test_every_theme_is_either_seated_or_deliberately_left_at_the_bottom():
    """Новая тема обязана попасть в один из списков: молча остаться внизу нельзя
    (09.12.2026 владелец собрал ролик темой `cursive` и места у говорящего не
    увидел — оно было включено одной Spotlight)."""
    from pathlib import Path

    import src.core.preset as preset_mod

    names = {p.stem for p in (Path(preset_mod.__file__).parent / "presets").glob("*.json")}
    assert names == set(SEATED_THEMES) | set(HOME_THEMES)
    for name in SEATED_THEMES:
        assert load_preset(name).caption.follow_speaker, name
    for name in HOME_THEMES:
        assert not load_preset(name).caption.follow_speaker, name


@pytest.mark.parametrize("name", SEATED_THEMES)
def test_plain_text_themes_put_the_block_at_the_speaker(name):
    from src.core.render_plan import FACE_GUARD_DOWN, FACE_GUARD_UP, FACE_WIDTH_RATIO

    face = (0.58, 0.40, 0.10)
    track = track_of((0.0, 10.0, *face))
    blocks = plan_of(steady_edl(preset=name), track).blocks
    home = plan_of(steady_edl(preset=name), None).blocks
    assert blocks and len(blocks) == len(home)
    moved = [b for b, h in zip(blocks, home) if b.seated and b.rect != h.rect]
    if name == "bold":
        # Тема без `pinned`: блок сам выбирает сторону кадра, место у груди ему
        # не положено — поле включено на случай, если тему пришпилят.
        return
    assert len(moved) >= len(blocks) - 1, name
    fh = face[2] * H
    half = FACE_WIDTH_RATIO * fh / 2
    guard = Rect(face[0] * W - half, face[1] * H - FACE_GUARD_UP * fh, 2 * half,
                 (FACE_GUARD_UP + FACE_GUARD_DOWN) * fh)
    for block in blocks:
        assert 0 <= block.rect.x and block.rect.x + block.rect.width <= W, name
        assert 0 <= block.rect.y and block.rect.y + block.rect.height <= H, name
        assert not _overlaps(block.rect, guard), name


@pytest.mark.parametrize("name", HOME_THEMES)
def test_themes_with_a_plate_keep_the_block_at_the_bottom(name):
    track = track_of((0.0, 10.0, 0.58, 0.40, 0.10))
    assert [b.rect for b in plan_of(steady_edl(preset=name), track).blocks] == [
        b.rect for b in plan_of(steady_edl(preset=name), None).blocks
    ]
