"""Быстрый рендер без браузера: то же движение кадра, что в Remotion, и рабочий ролик."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import numpy as np
import pytest

from src.core.config import settings
from src.core.geometry import Rect as PlanRect
from src.core.render_plan import PlanBlock, PlanWord, RenderPlan
from src.pipeline import fastrender as fr
from src.pipeline.subs_ass import build_ass, font_em_scale

MOTION = Path(__file__).resolve().parents[1] / "render" / "src" / "visuals" / "motion.mjs"


def _js_const(name: str) -> float:
    m = re.search(rf"export const {name} = ([0-9.]+);", MOTION.read_text(encoding="utf-8"))
    assert m, name
    return float(m.group(1))


@pytest.mark.parametrize(
    "name",
    ["MIN_ANIM_FRAMES", "CUT_PUNCH", "CUT_SLIDE_RATIO", "CUT_SHAKE_RATIO",
     "CUT_SHAKE_TURNS", "CUT_FLASH", "CUT_COVER"],
)
def test_cut_constants_match_the_browser(name):
    assert getattr(fr, name) == _js_const(name)


def _plan(**meta) -> RenderPlan:
    return RenderPlan(version=1, fps=30, width=1080, height=1920, duration=4.0,
                      video="in.mp4", preset={}, meta=meta)


def test_no_camera_no_cut_means_the_frame_stays():
    assert fr.motion_at(_plan(), 10).still


def test_a_punch_starts_strong_and_settles():
    plan = _plan(cuts=[{"at": 1.0, "frames": 10, "kind": "punch"}])
    first = fr.motion_at(plan, 30)
    assert first.scale == pytest.approx(1 + fr.CUT_PUNCH)
    # Масштаб от центра кадра: центр остаётся на месте.
    assert first.scale * 540 + first.tx == pytest.approx(540)
    assert first.scale * 960 + first.ty == pytest.approx(960)
    assert fr.motion_at(plan, 39).scale < first.scale
    assert fr.motion_at(plan, 40).still


def test_the_camera_scales_around_its_point():
    plan = _plan(camera=[{"start": 0.0, "end": 2.0, "scale_from": 1.0, "scale_to": 1.2,
                          "ox": 300.0, "oy": 700.0}])
    m = fr.motion_at(plan, 30)  # середина плана
    assert m.scale == pytest.approx(1.1)
    assert m.scale * 300 + m.tx == pytest.approx(300)
    assert m.scale * 700 + m.ty == pytest.approx(700)


def test_flash_is_a_white_layer_not_a_move():
    m = fr.motion_at(_plan(cuts=[{"at": 0.0, "frames": 8, "kind": "flash"}]), 0)
    assert m.still and m.flash == pytest.approx(fr.CUT_FLASH)


def test_frames_round_like_javascript():
    # 0.5 кадра: Math.round даёт вверх, round в Python — к чётному.
    plan = _plan(cuts=[{"at": 2.5 / 30, "frames": 8, "kind": "punch"}])
    assert fr.motion_at(plan, 3).scale > 1
    assert fr.motion_at(plan, 2).still


def test_graphics_and_titles_go_to_the_browser_on_their_frames_only():
    plan = _plan(visuals={"overlays": [{"kind": "sticker", "start": 1.0, "end": 2.0, "out_frames": 9}]})
    plan.blocks = [_block(None), _block(None)]
    plan.blocks[1].title_card = True
    work = fr.browser_work(plan, 120)
    assert work.blocks == (1,)
    assert not work.under
    # Стикер — с запасом на появление и уход, заголовок 0..1 с — тоже.
    assert 28 in work.overlay and 60 + fr.TAIL_FRAMES in work.overlay
    assert 0 in work.overlay and 100 not in work.overlay


BROLL_TSX = Path(__file__).resolve().parents[1] / "render" / "src" / "layers" / "Broll.tsx"


@pytest.mark.parametrize(
    "name", ["FADE_MS", "ENTER_MS", "CUTOUT_BACKDROP_MS", "BACKDROP_BLUR", "BACKDROP_BRIGHTNESS"]
)
def test_backdrop_constants_match_the_browser(name):
    m = re.search(rf"const {name} = ([0-9.]+);", BROLL_TSX.read_text(encoding="utf-8"))
    assert m, name
    assert getattr(fr, name) == float(m.group(1))


def test_the_soft_curve_matches_the_browser():
    m = re.search(r"const SOFT = Easing\.bezier\(([^)]*)\);", BROLL_TSX.read_text(encoding="utf-8"))
    assert m and tuple(float(x) for x in m.group(1).split(",")) == fr.SOFT
    # Значения `Easing.bezier(0.33, 0, 0.25, 1)` из Remotion (node, 02.12.2026).
    for x, want in [(0.1, 0.037063), (0.25, 0.28411), (0.5, 0.765375), (0.75, 0.954964), (0.9, 0.993631)]:
        assert fr._soft(x) == pytest.approx(want, abs=1e-5)


def _card(start=1.0, end=2.0, **kw):
    from src.core.render_plan import PlanBroll

    fields = dict(start=start, end=end, anim="card", anchor="card", asset="a.jpg", query="",
                  rect=PlanRect(x=140, y=500, width=800, height=1000))
    return PlanBroll(**(fields | kw))


def test_broll_is_a_transparent_layer_not_a_whole_frame():
    """Самой вставке видео под ней не нужно — браузер снимает её прозрачным
    слоем, и даже вставка на весь ролик быстрый путь не выключает."""
    plan = _plan()
    plan.broll = [_card(1.0, 1.5)]
    work = fr.browser_work(plan, 120)
    assert not work.under
    assert {28, 30, 45, 46} <= set(work.overlay) and 47 not in work.overlay
    plan.broll[0].end = 3.9
    assert fr.supports(plan)[0]
    plan.broll[0].asset = None  # без картинки рисовать нечего
    assert not fr.browser_work(plan, 120).frames


def test_only_cards_get_a_backdrop():
    plan = _plan()
    plan.broll = [
        _card(),
        _card(anchor="top_right"),
        _card(rect=PlanRect(x=0, y=0, width=1080, height=1920)),  # полный кадр
        _card(rect=None),
        _card(asset=None),
    ]
    assert fr.card_backdrops(plan) == [fr.CardBackdrop(first=30, last=60, enter=18, fade=8)]


def test_the_backdrop_under_a_cutout_comes_and_goes_in_a_fifth_of_a_second():
    """Под вырезкой без фона кадр уходит в размытие за 0.2 с и так же
    возвращается — как в образце конкурента; под фото в рамке — как раньше."""
    plan = _plan()
    plan.broll = [_card(1.0, 3.0, glass=True), _card(5.0, 7.0)]
    cutout, framed = fr.card_backdrops(plan)
    assert (cutout.enter, cutout.fade) == (6, 6)  # 200 мс при 30 fps
    assert (framed.enter, framed.fade) == (18, 8)
    assert cutout.opacity(30) == 0 and 0 < cutout.opacity(33) < 1
    assert cutout.opacity(36) == pytest.approx(1) and cutout.opacity(84) == pytest.approx(1)
    assert 0 < cutout.opacity(87) < 1 and cutout.opacity(90) == 0


def test_the_backdrop_fades_in_and_out_like_the_card():
    plan = _plan()
    plan.preset = {"animation": {"broll_in_ms": 400}}
    plan.broll = [_card(1.0, 2.0)]
    (card,) = fr.card_backdrops(plan)
    assert card.enter == 12
    assert card.opacity(29) == 0 and card.opacity(30) == 0
    assert 0 < card.opacity(33) < card.opacity(36) < 1
    assert card.opacity(45) == pytest.approx(1)
    assert 0 < card.opacity(57) < 1
    assert card.opacity(60) == 0 and card.opacity(61) == 0


def test_the_backdrop_darkens_and_blurs_the_video_under_the_card():
    plan = _plan()
    plan.width, plan.height = 360, 640
    plan.broll = [_card(0.0, 2.0, rect=PlanRect(x=40, y=100, width=280, height=400))]
    painter = fr._Painter(plan, 60)
    w, h = 360, 640
    y = np.full((h, w), 200, np.uint8)
    y[:, : w // 2] = 40  # резкая граница — после размытия она мягкая
    uv = np.full((h // 2, w // 2), 128, np.uint8)
    buf = np.concatenate([y.reshape(-1), uv.reshape(-1), uv.reshape(-1)])

    out = painter.paint(buf.copy(), 30)  # середина вставки: подложка целиком
    oy = out[: w * h].reshape(h, w).astype(float)
    ou = out[w * h : w * h * 5 // 4].reshape(h // 2, w // 2).astype(float)
    # Вдали от границы — только затемнение серого: 16 + (200 − 16)·0.55.
    assert oy[320, 350] == pytest.approx(16 + 184 * fr.BACKDROP_BRIGHTNESS, abs=1.5)
    assert ou[160, 170] == pytest.approx(128, abs=1)
    # У границы — плавный переход вместо ступеньки.
    row = oy[320, 150:210]
    assert np.all(np.diff(row) >= -0.5) and np.diff(row).max() < 10
    # Вне вставки кадр не тронут.
    assert np.array_equal(painter.paint(buf.copy(), 61), buf)


def test_the_backdrop_clips_like_the_browser():
    """Chromium переводит видео в RGB и обрезает темнее чёрного: тень камеры
    с Y' = 8 под подложкой — чёрный (16), а не ещё темнее."""
    plan = _plan()
    plan.width, plan.height = 360, 640
    plan.broll = [_card(0.0, 2.0, rect=PlanRect(x=40, y=100, width=280, height=400))]
    painter = fr._Painter(plan, 60)
    w, h = 360, 640
    buf = np.concatenate([np.full(w * h, 8, np.uint8), np.full(w * h // 2, 128, np.uint8)])
    oy = painter.paint(buf, 30)[: w * h]
    assert oy.min() >= 16


def test_an_opaque_layer_without_alpha_is_a_whole_frame(tmp_path):
    """Полноэкранную вставку Chromium пишет PNG без альфа-канала. Раньше такой
    слой считался пустым, и на кадрах вставки было голое видео."""
    import cv2

    plan = _plan()
    plan.width, plan.height = 360, 640
    painter = fr._Painter(plan, 60)
    path = tmp_path / "element-5.png"
    ok, png = cv2.imencode(".png", np.full((640, 360, 3), 255, np.uint8))
    path.write_bytes(png.tobytes())
    kind, (y, u, v) = painter.prepare("overlay", path)
    assert kind == "under" and y.min() >= 234 and abs(int(u.mean()) - 128) <= 1


def test_a_whole_browser_frame_already_has_the_backdrop():
    plan = _plan()
    plan.width, plan.height = 360, 640
    plan.broll = [_card(0.0, 2.0)]
    painter = fr._Painter(plan, 60)
    whole = tuple(np.full(s, 90, np.uint8) for s in ((640, 360), (320, 180), (320, 180)))
    out = painter.paint(np.zeros(360 * 640 * 3 // 2, np.uint8), 30, ("under", whole))
    assert set(np.unique(out)) == {90}


@pytest.mark.parametrize("blur,pill_blur,panel,pill,whole", [
    (0, 16, True, False, False),  # стекло без размытия — просто заливка
    (12, 16, True, False, True),
    (12, 16, False, False, False),
    # Плашка размывается СВОИМ числом (`caption.pill.blur`), а не панелью темы:
    # у почти всех тем панель без размытия, а плашка — с ним.
    (0, 16, False, True, True),
    (12, 0, False, True, False),
])
def test_only_frosted_glass_needs_whole_frames(blur, pill_blur, panel, pill, whole):
    from src.core.render_plan import PlanPill

    plan = _plan()
    plan.preset = {"panel": {"enabled": True, "blur": blur},
                   "caption": {"pill": {"blur": pill_blur}}}
    block = _block(PlanRect(x=100, y=1300, width=400, height=200))
    block.panel = panel
    if pill:
        block.pill = PlanPill(**{f: 0 for f in PlanPill.__slots__})
    plan.blocks = [block]
    work = fr.browser_work(plan, 120, all_captions=True)
    assert bool(work.under) is whole
    assert 10 in work.under or 10 in work.overlay or 10 in work.reuse


# ---------------------------------------------------------------- повтор кадров слоя


def _words_block(*spans, **kw) -> PlanBlock:
    words = [PlanWord(text=f"слово{i}", start=s, end=e, emphasis=kw.get("emphasis", "none"),
                      emoji=None, word_idx=i, size=76.0) for i, (s, e) in enumerate(spans)]
    return PlanBlock(start=spans[0][0], end=spans[-1][1], position="bottom", lines=[words],
                     rect=PlanRect(x=100, y=1300, width=400, height=200))


def _anim_plan(*blocks) -> RenderPlan:
    plan = _plan()
    plan.preset = {"animation": {"pop_ms": 160, "block_in_ms": 180, "block_out_ms": 140,
                                 "block_overlap_min_ms": 220, "block_gap_ms": 0, "word_in_ms": 0}}
    plan.blocks = list(blocks)
    return plan


def test_a_still_caption_is_shot_once_and_repeated():
    """Блок 0.5-3.5 с, два слова: между событиями слой неподвижен, и браузер его
    не снимает — кадры идут повтором последнего снятого."""
    plan = _anim_plan(_words_block((0.5, 1.0), (2.5, 3.5)))
    work = fr.browser_work(plan, 120, all_captions=True)
    full = fr.browser_work(plan, 120, all_captions=True, dedup=False)
    assert set(work.overlay) | set(work.reuse) == set(full.overlay)
    assert not set(work.overlay) & set(work.reuse)
    # Вход блока и начало каждого слова — снимаются.
    for f in (15, 16, 20, 75, 76, 80):
        assert f in work.overlay, f
    # Между словами слой стоит: 1.5-2.3 с — повтор.
    for f in range(45, 70):
        assert f in work.reuse, f
    # Повтор всегда берёт снятый кадр, и не из будущего.
    assert all(src in work.overlay and src < f for f, src in work.reuse.items())
    assert len(work.overlay) < len(full.overlay) // 2


def test_head_anchored_and_shouting_words_keep_every_frame():
    anchored = _words_block((0.5, 1.0), (2.5, 3.5))
    anchored.anchor_path = [[0.0, float(i)] for i in range(100)]
    reuse = fr.browser_work(_anim_plan(anchored), 120, all_captions=True).reuse
    # Вся жизнь блока (15 … 105 + хвост 8) снимается; после неё слой пуст.
    assert not any(15 <= f <= 114 for f in reuse)
    # Крик: пружина угла — две секунды подряд снимаются.
    shout = _words_block((0.5, 3.5), emphasis="shout")
    work = fr.browser_work(_anim_plan(shout), 120, all_captions=True)
    assert all(f in work.overlay for f in range(15, 75))


def test_broll_and_graphics_are_never_repeated():
    plan = _anim_plan(_words_block((0.5, 3.5)))
    plan.broll = [_card(1.0, 2.0)]
    plan.meta = {"visuals": {"overlays": [{"kind": "sticker", "start": 2.5, "end": 3.0, "out_frames": 9}]}}
    work = fr.browser_work(plan, 120, all_captions=True)
    assert not any(28 <= f <= 61 for f in work.reuse)  # вставка 1-2 с
    assert not any(73 <= f <= 108 for f in work.reuse)  # стикер с уходом


def test_a_repeated_frame_gets_the_layer_of_its_source(tmp_path, monkeypatch):
    """Сквозной прогон со «снятым браузером»: повторные кадры получают слой."""
    import cv2

    src = tmp_path / "in.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-nostdin", "-f", "lavfi", "-i", "color=c=black:s=360x640:r=30:d=2",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(src)],
        check=True, timeout=120,
    )
    from src.core.preset import load_preset

    block = _words_block((0.2, 1.8))
    block.title_card = True  # блок браузера и в режиме без hybrid
    plan = _anim_plan(block)
    plan.preset = load_preset("pulse").model_dump()
    plan.width, plan.height, plan.duration, plan.video = 360, 640, 2.0, str(src)
    work = fr.browser_work(plan, 60)
    assert work.reuse, "в ролике должны быть повторные кадры"

    layer = np.zeros((640, 360, 4), np.uint8)
    layer[100:200, 100:200] = 255  # белый квадрат
    png = tmp_path / "layer.png"
    png.write_bytes(cv2.imencode(".png", layer)[1].tobytes())
    shot: list[int] = []

    class Feed:
        def __init__(self, plan, work, work_dir, cfg, on_progress, skia_overlays=frozenset()):
            self.kind = {f: "overlay" for f in work.overlay}

        def wait(self, frame):
            shot.append(frame)
            return png

        def close(self):
            pass

        def check(self):
            pass

    monkeypatch.setattr(fr, "_BrowserFeed", Feed)
    out = tmp_path / "out.mp4"
    fr.render_fast(plan, out, work_dir=tmp_path, cfg=settings)
    assert not set(shot) & set(work.reuse)

    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-i", str(out), "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"],
        capture_output=True, check=True, timeout=60,
    ).stdout
    frames = np.frombuffer(raw, np.uint8).reshape(-1, 640, 360)
    for f in sorted(work.reuse)[:: max(1, len(work.reuse) // 8)]:
        assert frames[f][150, 150] > 200, f"повторный кадр {f} без слоя"
        assert frames[f][400, 300] < 40


def test_pills_of_every_theme_get_their_frosted_glass():
    """Все темы, как они лежат в репозитории: плашка со стеклом обязана уйти
    браузеру целым кадром, иначе её размытие пропадёт."""
    import glob
    import os

    from src.core.preset import load_preset
    from src.core.render_plan import PlanPill

    for path in glob.glob(str(Path(fr.__file__).parents[1] / "core" / "presets" / "*.json")):
        preset = load_preset(os.path.basename(path)[:-5]).model_dump()
        plan = _plan()
        plan.preset = preset
        block = _block(PlanRect(x=100, y=1300, width=400, height=200))
        block.pill = PlanPill(**{f: 0 for f in PlanPill.__slots__})
        pill_blur = ((preset.get("caption") or {}).get("pill") or {}).get("blur") or 0
        assert fr._frosted(plan, block) is (pill_blur > 0), path


def test_the_font_correction_matches_libass():
    """Montserrat: замерено, что libass рисует кегль 100 как браузер ~64."""
    scale = font_em_scale(settings.fonts_dir / "Montserrat-ExtraBold.ttf")
    assert scale == pytest.approx(1.562, abs=0.01)
    assert font_em_scale(None) == 1.0
    assert font_em_scale("нет-такого.ttf") == 1.0


def _block(rect: PlanRect | None) -> PlanBlock:
    word = PlanWord(text="Привет", start=0.0, end=1.0, emphasis="none", emoji=None,
                    word_idx=0, size=76.0)
    return PlanBlock(start=0.0, end=1.0, position="bottom", lines=[[word]], rect=rect)


def _ass_plan(rect: PlanRect | None) -> RenderPlan:
    from src.core.preset import load_preset

    return RenderPlan(version=1, fps=30, width=1080, height=1920, duration=1.0,
                      video="in.mp4", preset=load_preset("pulse").model_dump(),
                      blocks=[_block(rect)])


def test_by_default_the_ass_file_is_unchanged():
    ass = build_ass(_ass_plan(PlanRect(x=100, y=1300, width=400, height=200)))
    assert "\\pos(" not in ass and "\\an2" in ass


def test_the_fast_path_puts_the_block_into_its_rect_with_the_right_size():
    plan = _ass_plan(PlanRect(x=100, y=1300, width=400, height=200))
    ass = build_ass(plan, em_scale=1.5, place=True)
    assert "\\an5\\pos(300.0,1400.0)" in ass
    style = next(line for line in ass.splitlines() if line.startswith("Style:"))
    assert style.split(",")[2] == str(round(plan.preset["font"]["size"] * 1.5))
    # Без прямоугольника — прежнее выравнивание.
    assert "\\an2" in build_ass(_ass_plan(None), place=True)


def _probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-show_entries",
         "stream=codec_type,nb_read_frames,width,height:format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, check=True, timeout=120,
    )
    return json.loads(out.stdout)


def test_a_whole_reel_renders_with_motion_bar_and_sound(tmp_path):
    src = tmp_path / "in.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-nostdin",
         "-f", "lavfi", "-i", "testsrc2=s=360x640:r=30:d=2",
         "-f", "lavfi", "-i", "sine=f=440:d=2", "-c:v", "libx264", "-preset", "ultrafast",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(src)],
        check=True, timeout=120,
    )
    plan = _ass_plan(PlanRect(x=40, y=400, width=280, height=80))
    plan.width, plan.height, plan.duration, plan.video = 360, 640, 2.0, str(src)
    plan.meta = {
        "cuts": [{"at": 0.5, "frames": 10, "kind": "punch"}],
        "progress": {"color": "#FF0000", "height": 8},
    }
    out = tmp_path / "out.mp4"
    seen: list[float] = []
    fr.render_fast(plan, out, work_dir=tmp_path, cfg=settings, on_progress=seen.append)

    meta = _probe(out)
    kinds = {s["codec_type"]: s for s in meta["streams"]}
    assert set(kinds) == {"video", "audio"}
    assert int(kinds["video"]["nb_read_frames"]) == 60
    assert (kinds["video"]["width"], kinds["video"]["height"]) == (360, 640)
    assert seen and seen[-1] == pytest.approx(1.0)

    # Полоса к концу ролика — почти во всю ширину и красная.
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-sseof", "-0.1", "-i", str(out),
         "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        capture_output=True, check=True, timeout=60,
    ).stdout
    top = np.frombuffer(raw, dtype=np.uint8).reshape(640, 360, 3)[2, 10:340]
    assert top[:, 0].mean() > 180 and top[:, 1].mean() < 90


# ---------------------------------------------------------------- выбор пути


def _cfg(mode: str):
    return settings.model_copy(update={"render_mode": mode})


@pytest.mark.anyio
async def test_a_failed_fast_build_falls_back_to_the_browser(tmp_path, monkeypatch):
    from src.pipeline import render as R

    def boom(*a, **kw):
        raise fr.FastRenderError("ffmpeg упал")

    monkeypatch.setattr(fr, "render_fast", boom)
    out = tmp_path / "r.mp4"
    out.write_bytes(b"half")  # огрызок сбойной сборки не должен остаться
    assert await R._arender_fast(_plan(), out, tmp_path, _cfg("fast"), 22, None) is None
    assert not out.exists()


@pytest.mark.anyio
async def test_hybrid_asks_the_browser_for_every_caption(tmp_path, monkeypatch):
    from src.pipeline import render as R

    seen = {}

    def fake(plan, out, **kw):
        seen.update(kw)
        kw["on_progress"](0.5)
        return out

    monkeypatch.setattr(fr, "render_fast", fake)
    got: list[float] = []

    async def progress(done):
        got.append(done)

    out = tmp_path / "r.mp4"
    assert await R._arender_fast(_plan(), out, tmp_path, _cfg("hybrid"), 22, progress) == out
    assert seen["all_captions"] is True and seen["crf"] == 22
    import asyncio

    await asyncio.sleep(0.05)
    assert got == [0.5]


def test_browser_is_the_default_mode():
    from src.core.config import Settings

    assert Settings.model_fields["render_mode"].default == "browser"


def test_the_fast_deadline_matches_the_render_deadline():
    from src.pipeline.render import RENDER_TIMEOUT

    assert fr.FAST_TIMEOUT == RENDER_TIMEOUT


# ---------------------------------------------------------------- найдено ревью 28.11.2026


@pytest.mark.parametrize("field,value", [
    ("ink", {"text": "#111111"}),
    ("anchor_path", [[0.0, 0.5, 0.4]]),
    ("quiet", True),
])
def test_blocks_libass_cannot_draw_go_to_the_browser(field, value):
    """Свой цвет светлой сцены, привязка к голове и тихий регистр у левого края —
    libass нарисовал бы их белыми, неподвижными и по центру."""
    block = _block(PlanRect(x=100, y=1300, width=400, height=200))
    assert not fr._browser_block(block)
    setattr(block, field, value)
    assert fr._browser_block(block)


def test_a_cancelled_build_stops_at_once_and_leaves_no_encoder(tmp_path):
    """Отмена (выкладка перезапускает воркер) обрывает цикл кадров. Кодер при
    этом ждал бы вход ещё 10 минут и прятал настоящую ошибку за тайм-аутом."""
    import threading
    import time

    src = tmp_path / "in.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=360x640:r=30:d=2",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(src)],
        check=True, timeout=120,
    )
    plan = _ass_plan(PlanRect(x=40, y=400, width=280, height=80))
    plan.width, plan.height, plan.duration, plan.video = 360, 640, 2.0, str(src)
    cancel = threading.Event()
    cancel.set()
    started = time.monotonic()
    with pytest.raises(fr.FastRenderError, match="отменена"):
        fr.render_fast(plan, tmp_path / "out.mp4", work_dir=tmp_path, cfg=settings, cancel=cancel)
    assert time.monotonic() - started < 30


def test_a_held_last_frame_is_a_fresh_copy(tmp_path, monkeypatch):
    """Видео короче плана: последний кадр держится. `paint` красит буфер на
    месте, поэтому держать надо КОПИЮ — иначе слои удержанных кадров копятся."""
    src = tmp_path / "in.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=360x640:r=30:d=1",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(src)],
        check=True, timeout=120,
    )
    plan = _ass_plan(None)
    plan.width, plan.height, plan.duration, plan.video = 360, 640, 1.5, str(src)
    seen: list[int] = []
    real = fr._Painter.paint

    def paint(self, buf, frame, layer=None):
        # Что пришло на вход, и пометка на месте — как это делает настоящая отрисовка.
        seen.append(int(buf[0]))
        buf[0] = 255 if buf[0] != 255 else 0
        return real(self, buf, frame, layer)

    monkeypatch.setattr(fr._Painter, "paint", paint)
    fr.render_fast(plan, tmp_path / "out.mp4", work_dir=tmp_path, cfg=settings)
    held = seen[30:]
    assert len(held) > 2
    assert set(held) == {seen[29]}, "удержанный кадр приходит чистым, без отрисовки прошлого"


# ------------------------------------------------------------------ сцена: видео ставит Python


def _scene(**kw) -> dict:
    scene = {"layout": "card_top", "start": 1.0, "end": 3.0, "in_frames": 9, "out_frames": 9,
             "window": {"x": 54.0, "y": 96.0, "width": 252.0, "height": 210.0}, "radius": 24.0,
             "tilt": 0.0, "scale": 0.5, "tx": 0.0, "ty": 0.0, "chrome": "none", "bezel": 0.0,
             "bezel_color": "#000000", "bg": {"kind": "gradient", "color": "#101522", "color2": "#1B2540",
                                             "grid": 0.0, "line_color": "#000000", "asset": None},
             "heading": None, "items": []}
    scene.update(kw)
    return scene


def _scene_plan(*scenes) -> RenderPlan:
    plan = _plan(visuals={"overlays": [], "scenes": list(scenes)})
    plan.width, plan.height, plan.fps, plan.duration = 360, 640, 30, 4.0
    return plan


def test_a_scene_is_shot_once_at_rest_and_on_every_frame_of_its_moves():
    plan = _scene_plan(_scene())
    work = fr.browser_work(plan, 120)
    assert not work.under, "сцену без телефона браузер целым кадром не снимает"
    # Вход 30..39, покой, выход 81..90: вход и выход снимаются кадр в кадр,
    # покой — один кадр на всю сцену.
    for f in (31, 35, 38, 82, 86, 89):
        assert f in work.stage, f
    from src.core.overlays import stage_at

    scene = plan.meta["visuals"]["scenes"][0]
    still = [f for f in range(30, 91) if stage_at(scene, f, 30, 360, 640)["p"] == 1]
    rest = [f for f in still if f in work.stage]
    assert len(rest) == 1 and rest[0] == still[0]
    assert all(work.stage_reuse[f] == rest[0] for f in still[1:])
    assert 30 not in work.stage and 90 not in work.stage, "на краях сцены окно во весь кадр"


def test_the_heading_and_items_of_such_a_scene_go_as_a_transparent_layer():
    """Кадр сцены от браузера — один фон; заголовок и пункты без своего слоя
    пропали бы из ролика вовсе."""
    heading = {"kind": "chip", "start": 1.4, "end": 2.6, "in_frames": 6, "out_frames": 6}
    item = {"kind": "sticker", "start": 1.8, "end": 2.6, "in_frames": 6, "out_frames": 6}
    work = fr.browser_work(_scene_plan(_scene(heading=heading, items=[item])), 120)
    shot = set(work.overlay) | set(work.reuse)
    assert {43, 50, 60, 77} <= shot, "слой снят на всё время жизни заголовка"
    assert 36 not in shot and 100 not in shot
    # Телефон снимается целым кадром — его пунктам отдельный слой не нужен.
    phone = fr.browser_work(
        _scene_plan(_scene(chrome="phone", bezel=12.0, heading=heading, items=[item])), 120
    )
    assert not phone.overlay


def test_a_phone_scene_stays_a_whole_browser_frame():
    """У телефона остров с глазком лежит поверх экрана — слоем под видео его не сделать."""
    plan = _scene_plan(_scene(chrome="phone", bezel=12.0))
    work = fr.browser_work(plan, 120)
    assert 50 in work.under and not work.stage


def test_the_scene_switch_hands_scenes_back_to_whole_frames(monkeypatch):
    monkeypatch.setenv("RENDER_SKIA_SCENE", "0")
    work = fr.browser_work(_scene_plan(_scene()), 120)
    assert 50 in work.under and not work.stage


def test_video_goes_into_the_window_over_the_scene_backdrop():
    """Покой сцены: блок W×H, уменьшенный вдвое, от левого верхнего угла окна;
    вне окна — фон сцены от браузера, внутри — видео."""
    from src.pipeline import skia_layer

    if not skia_layer.available():
        pytest.skip("нет Skia")
    plan = _scene_plan(_scene())
    painter = fr._Painter(plan, 120)
    w, h = plan.width, plan.height
    video = np.concatenate([np.full(w * h, 200, np.uint8), np.full(w * h // 2, 128, np.uint8)])
    shell = (np.full((h, w), 40, np.uint8), np.full((h // 2, w // 2), 128, np.uint8),
             np.full((h // 2, w // 2), 128, np.uint8))
    out = painter.paint(video.copy(), 60, None, None, ("stage", shell))
    y = out[: w * h].reshape(h, w)
    assert y[96 + 105, 54 + 126] == 200, "середина окна — видео"
    assert y[20, 20] == 40 and y[500, 300] == 40, "вне окна — фон сцены"
    # Скругление: угол окна — фон, чуть внутрь по диагонали — уже видео.
    assert y[97, 55] < 120 and y[96 + 30, 54 + 30] == 200
