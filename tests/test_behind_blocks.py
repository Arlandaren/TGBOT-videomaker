"""Обычный блок субтитров за головой (тема Spotlight).

Образец владельца (ролик Brandly, 04.12.2026): местами блок стоит не внизу, а
на уровне головы, и большое слово уходит за неё. Блок выбирает и ставит
`matte.measure_blocks`, план переносит его на подобранное место
(`build_plan`), быстрый слой режет его маской человека (`skia_layer`).
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from src.core.behind import BehindDecision, block_boxes, span_frames
from src.core.config import Settings, settings
from src.core.edl import EDL, CaptionBlock, CaptionWord, Emphasis, Word
from src.core.preset import load_preset
from src.core.render_plan import PlanBehind, RenderPlan, build_plan
from src.core.track import FaceTrack, TrackPoint
from src.pipeline import matte
from src.pipeline import skia_layer as SL

FRAME = (1080, 1920)
TEXTS = [["всем", "привет"], ["это", "наша", "победа"], ["дальше", "больше"],
         ["победа", "это", "труд"]]
LOUD = {(1, 2), (3, 0)}  # (блок, слово): большое слово в конце блока и в начале


def cfg() -> Settings:
    return Settings(_env_file=None, bot_token="x", sub_tail=0.15, render_fps=30,
                    render_width=1080, render_height=1920)


def edl() -> EDL:
    words, blocks, idx = [], [], 0
    for bi, texts in enumerate(TEXTS):
        row = []
        for wi, text in enumerate(texts):
            start = 0.5 + bi * 2.0 + wi * 0.5
            words.append(Word(idx=idx, text=text, start=start, end=start + 0.45))
            row.append(CaptionWord(
                word_idx=idx,
                emphasis=Emphasis.ACCENT if (bi, wi) in LOUD else Emphasis.NONE))
            idx += 1
        blocks.append(CaptionBlock(position="bottom", words=row))
    return EDL(source_duration=9.0, words=words, cuts=[], preset="spotlight", captions=blocks)


def plan_with(decision: BehindDecision | None = None) -> RenderPlan:
    return build_plan(edl(), "v.mp4", apply_cuts=False, cfg=cfg(), behind=decision)


def face(frames: int = 270, conf: float = 0.9) -> FaceTrack:
    return FaceTrack(fps=30, points=[
        TrackPoint(f=f, cx=0.5, cy=0.4, h=0.2, conf=conf) for f in range(frames)])


# ------------------------------------------------------------------ коробки


def test_the_big_word_of_a_block_is_measured_on_its_own_line():
    plan = plan_with()
    scaled = load_preset("spotlight").scaled(FRAME[1])
    found = block_boxes(plan.blocks[1], scaled, FRAME)
    assert found is not None
    assert found.lines == 2 and found.big_line == 1
    big, small = found.boxes.big, found.boxes.small
    rect = plan.blocks[1].rect
    assert small is not None and small.y < big.y
    assert big.height > 2 * small.height
    assert rect.y <= small.y and big.y + big.height <= rect.y + rect.height
    assert rect.x <= big.x and big.x + big.width <= rect.x + rect.width + 1


def test_a_block_without_a_big_word_has_nothing_to_hide():
    plan = plan_with()
    scaled = load_preset("spotlight").scaled(FRAME[1])
    assert block_boxes(plan.blocks[0], scaled, FRAME) is None


# ------------------------------------------------------------------ план


def test_the_plan_lifts_the_measured_block_and_leaves_the_rest():
    plain = plan_with()
    first = int(plain.blocks[1].start * 30 + 0.5)
    lifted = plan_with(BehindDecision(reason="титра нет", blocks=[
        BehindDecision(dir="/work/matte/blocks/x", first=first, last=first + 60, dy=-700.0)]))
    block = lifted.blocks[1]
    assert block.behind == PlanBehind(dir="/work/matte/blocks/x", first=first, last=first + 60)
    assert block.rect.y == pytest.approx(plain.blocks[1].rect.y - 700)
    assert block.lines == plain.blocks[1].lines
    for i in (0, 2, 3):
        assert lifted.blocks[i].behind is None
        assert lifted.blocks[i].rect == plain.blocks[i].rect


def test_a_refused_or_foreign_decision_changes_nothing():
    plain = plan_with()
    off = plan_with(BehindDecision(blocks=[BehindDecision(first=75, last=120, reason="нет")]))
    stray = plan_with(BehindDecision(blocks=[
        BehindDecision(dir="/m", first=1, last=40, dy=-700.0)]))
    assert off.to_dict() == plain.to_dict() == stray.to_dict()


# ------------------------------------------------------------------ выбор блоков


def run(tmp_path: Path, track: FaceTrack | None, monkeypatch, answer=None):
    seen: list[dict] = []

    def runner(request: dict, _timeout: float) -> BehindDecision:
        seen.append(request)
        if answer is not None:
            return answer(request)
        return BehindDecision(dir=request["out_dir"], first=request["first"],
                              last=request["last"], dy=request["shifts"][0], cover=0.2)

    info = type("Info", (), {"width": 1080, "height": 1920, "fps": 30.0})()
    monkeypatch.setattr(matte, "probe", lambda _v: info)
    found = matte.measure_blocks(edl(), tmp_path / "v.mp4", tmp_path / "blocks", None, False,
                                 track, cfg(), runner)
    return found, seen


def test_only_a_block_ending_with_the_big_word_is_tried(tmp_path, monkeypatch):
    found, seen = run(tmp_path, face(), monkeypatch)
    plan = plan_with()
    scaled = load_preset("spotlight").scaled(FRAME[1])
    # Блок 3 начинается с большого слова: строка под ним легла бы на лицо.
    assert len(seen) == 1 and len(found) == 1
    first, last = span_frames(plan.blocks[1].start, plan.blocks[1].end, 30, scaled)
    assert (seen[0]["first"], seen[0]["last"]) == (first, last)
    # Цель — низ слова чуть ниже макушки: блок едет снизу вверх, к голове.
    boxes = block_boxes(plan.blocks[1], scaled, FRAME).boxes
    head_top = (0.4 - matte.HEAD_TOP * 0.2) * 1920
    bottoms = [boxes.big.y + boxes.big.height + dy for dy in seen[0]["shifts"]]
    assert all(dy < 0 for dy in seen[0]["shifts"])
    assert min(bottoms) < head_top + matte.BLOCK_SINK * boxes.big.height < max(bottoms)
    # Текст не выше безопасной зоны.
    assert all(boxes.small.y + dy >= scaled.geometry.safe_area_ratio * 1920
               for dy in seen[0]["shifts"])


def test_no_face_no_trick(tmp_path, monkeypatch):
    assert run(tmp_path, None, monkeypatch) == ([], [])
    assert run(tmp_path, face(conf=0.2), monkeypatch) == ([], [])
    assert run(tmp_path, face(frames=80), monkeypatch) == ([], [])  # лицо пропало посреди блока


def test_a_refused_block_stays_down_and_leaves_no_masks(tmp_path, monkeypatch):
    def refuse(request: dict) -> BehindDecision:
        Path(request["out_dir"]).mkdir(parents=True)
        return BehindDecision(first=request["first"], last=request["last"], reason="мимо")

    found, seen = run(tmp_path, face(), monkeypatch, refuse)
    assert found == [] and len(seen) == 1
    assert not Path(seen[0]["out_dir"]).exists()


def test_other_themes_are_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(matte, "BLOCK_THEMES", frozenset())
    assert run(tmp_path, face(), monkeypatch) == ([], [])


# ------------------------------------------------------------------ быстрый слой


def _masks(folder: Path, first: int, last: int, cut_x: int) -> None:
    from PIL import Image

    folder.mkdir(parents=True)
    alpha = np.full((960, 540), 255, dtype=np.uint8)
    alpha[:, cut_x // 2:] = 0  # справа от `cut_x` стоит «человек»
    for n in range(first, last + 1):
        mask = Image.new("LA", (540, 960), (255, 255))
        mask.putalpha(Image.fromarray(alpha))
        mask.save(folder / f"{n:05d}.png")


def test_skia_cuts_the_block_where_the_person_stands(tmp_path):
    if not SL.available():
        pytest.skip("нет Skia")
    plain = plan_with()
    first = int(plain.blocks[1].start * 30 + 0.5)
    last = first + 80
    _masks(tmp_path / "m", first, last, 540)
    plan = plan_with(BehindDecision(blocks=[
        BehindDecision(dir=str(tmp_path / "m"), first=first, last=last, dy=-700.0)]))
    assert SL.owns_block(plan, plan.blocks[1])

    def layer(p: RenderPlan) -> SL.SkiaLayer:
        return SL.SkiaLayer(p, tmp_path, fonts_dir=settings.fonts_dir,
                            emoji_font=settings.emoji_font, blocks=frozenset({1}), stickers=[],
                            total=270)

    frame = int(plan.blocks[1].end * 30) - 10  # все слова на месте, блок ещё не уходит
    moved = plan_with()
    moved.blocks[1].rect = plan.blocks[1].rect
    whole = layer(moved).render(frame)
    if not whole:
        pytest.skip("Skia без ICU (Windows): текст не рисуется")  # на Linux рисуется
    cut = layer(plan).render(frame)
    assert cut

    def halves(tiles) -> tuple[float, float]:
        left = right = 0.0
        for x0, _y0, t in tiles:
            edge = min(max(540 - x0, 0), t.shape[2])
            left += float(t[3][:, :edge].sum())
            right += float(t[3][:, edge:].sum())
        return left, right

    left, right = halves(whole)
    assert left > 0 and right > 0
    cut_left, cut_right = halves(cut)
    assert cut_left == pytest.approx(left, rel=0.02)
    assert cut_right < right * 0.02


# ------------------------------------------------------------------ опорные кадры


def test_masks_between_key_frames_are_blended():
    a, b = np.zeros((2, 2), np.float32), np.ones((2, 2), np.float32)
    full = matte._between(np.stack([a, b, a]), [0, 4, 6], 8)
    assert [round(float(m.mean()), 3) for m in full] == [0, 0.25, 0.5, 0.75, 1, 0.5, 0, 0]


def test_the_model_sees_only_key_frames_of_a_block(tmp_path):
    frames = np.zeros((13, 672, 384, 3), np.uint8)
    raw = tmp_path / "frames.rgb"
    frames.tofile(raw)
    seen: list[int] = []

    def estimator(batch: np.ndarray) -> np.ndarray:
        seen.append(len(batch))
        out = np.zeros((len(batch), 672, 384), np.float32)
        out[:, 200:400, 150:240] = 1.0  # «голова» в нижней трети слова
        return out

    decision = matte.run_request({
        "video": "нет", "raw": str(raw), "offset": 0, "first": 100, "last": 112, "step": 5,
        "blend": True, "frame": [1080, 1920], "big": [340.0, 480.0, 400.0, 130.0],
        "small": [400.0, 400.0, 280.0, 45.0], "letters": 6, "shifts": [0.0],
        "out_dir": str(tmp_path / "masks"),
    }, estimator=estimator)
    assert seen == [4]  # кадры 0, 5, 10 и последний
    if decision.on:
        assert sorted(p.name for p in (tmp_path / "masks").iterdir()) == [
            f"{n:05d}.png" for n in range(100, 113)]
