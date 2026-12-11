"""Смена фона: сцена `backdrop` от ответа модели до плана рендера.

Образец владельца (04.12.2026): на словах «здесь будет очень крутой дизайн» за
говорящим вместо пустого помещения — готовый интерьер. Картинки здесь рисует
двойник: платных вызовов тесты не делают.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from src.core.config import Settings
from src.core.options import JobOptions, available_switches, job_settings
from src.core.overlay_models import Scene, Visuals
from src.pipeline import matte
from src.pipeline import visuals as planner
from tests.test_visuals_plan import story


def cfg_of(tmp_path, **kw):
    return Settings(_env_file=None, work_dir=tmp_path, openai_api_key="sk-test", **kw)


def behind(word_from=8, word_to=14, **kw):
    kw.setdefault("backdrop", "modern barbershop interior, dark green walls")
    return Scene(layout="backdrop", word_from=word_from, word_to=word_to, **kw)


def test_the_models_answer_keeps_the_description_and_drops_the_items():
    sheet = planner.visuals_from_answer({"overlays": [], "scenes": [
        {"layout": "backdrop", "word_from": 8, "word_to": 14, "heading": "Будущий интерьер",
         "backdrop": "  modern barbershop interior  ", "items": [{"kind": "chip", "word_idx": 9, "text": "100"}]},
        {"layout": "phone", "word_from": 20, "word_to": 28, "backdrop": "a beach", "items": []},
    ]})
    first, second = sheet.scenes
    assert first.backdrop == "modern barbershop interior" and first.items == [] and first.heading == "Будущий интерьер"
    assert second.backdrop is None, "описание фона есть только у смены фона"
    schema = planner.build_schema(())["properties"]["scenes"]["items"]["properties"]
    assert "backdrop" in schema["layout"]["enum"] and "backdrop" in schema


def test_a_backdrop_without_a_description_is_hollow():
    assert planner._hollow(behind(backdrop=None))
    assert not planner._hollow(behind())


def test_backdrops_are_counted_apart_from_ordinary_scenes():
    paper = Scene(layout="phone", word_from=1, word_to=5)
    scenes = [
        behind(8, 12), paper, behind(20, 24), Scene(layout="phone", word_from=30, word_to=34),
        behind(40, 44), Scene(layout="phone", word_from=48, word_to=52),
    ]
    kept = planner._few_scenes(scenes, 2)
    # Обычных сцен — `TASTE_SCENE_MAX` (с 08.12.2026 две), смен фона — сколько разрешено.
    assert [s.layout for s in kept] == ["backdrop", "phone", "backdrop", "phone"]
    assert [s.layout for s in planner._few_scenes(scenes, 0)] == ["phone", "phone"]


def test_the_cap_needs_a_key_matting_and_a_non_zero_setting(tmp_path):
    assert planner.backdrop_cap(cfg_of(tmp_path)) == 2
    assert planner.backdrop_cap(cfg_of(tmp_path, visuals_backdrops_max=0)) == 0
    assert planner.backdrop_cap(cfg_of(tmp_path, matte_enabled=False)) == 0
    assert planner.backdrop_cap(Settings(_env_file=None, work_dir=tmp_path, openai_api_key="")) == 0


def test_the_switch_of_one_reel_turns_the_trick_off(tmp_path):
    cfg = cfg_of(tmp_path)
    assert job_settings(cfg, JobOptions()).visuals_backdrops_max == 2
    off = job_settings(cfg, JobOptions(backdrop=False))
    assert off.visuals_backdrops_max == 0 and cfg.visuals_backdrops_max == 2
    assert planner.prompt_variables(story(), off)["max_backdrops"] == "0"
    assert planner.prompt_variables(story(), cfg)["max_backdrops"] != "0"
    assert "backdrop" in JobOptions().remembered()
    assert "backdrop" not in available_switches(cfg_of(tmp_path, visuals_backdrops_max=0))


def test_the_planner_prompt_takes_the_backdrop_cap(tmp_path):
    from src.llm.client import load_prompt, render

    prompt = load_prompt("plan_visuals")
    variables = planner.prompt_variables(story(), cfg_of(tmp_path))
    assert "Потолок смен фона" in render(prompt.user, variables)
    assert "backdrop" in render(prompt.system, variables)


@pytest.fixture
def painter(monkeypatch):
    """Двойник OpenAI Images: что просили нарисовать и что «нарисовано»."""
    import io

    from PIL import Image

    from src.llm import images_openai

    seen = SimpleNamespace(prompts=[], fail=False)

    async def generate(client, prompt, **kw):
        seen.prompts.append((prompt, kw.get("size")))
        if seen.fail:
            return None
        out = io.BytesIO()
        Image.new("RGB", (1024, 1536), (40, 90, 60)).save(out, "PNG")
        return out.getvalue()

    monkeypatch.setattr(images_openai, "generate_openai", generate)
    return seen


async def test_a_background_is_drawn_once_as_a_vertical_picture(tmp_path, painter):
    from PIL import Image

    cfg = cfg_of(tmp_path)
    sheet = Visuals(scenes=[behind()])
    got = await planner.draw_backdrops(sheet, cfg)
    asset = got.scenes[0].asset
    assert asset and Image.open(asset).size == (1080, 1920)
    prompt, size = painter.prompts[0]
    assert "modern barbershop interior" in prompt and "no people" in prompt and size == "1024x1536"
    # То же описание второй раз не оплачивается.
    again = await planner.draw_backdrops(sheet, cfg)
    assert again.scenes[0].asset == asset and len(painter.prompts) == 1


async def test_a_scene_left_without_a_picture_is_removed(tmp_path, painter):
    painter.fail = True
    phone = Scene(layout="phone", word_from=1, word_to=5)
    got = await planner.draw_backdrops(Visuals(scenes=[phone, behind()]), cfg_of(tmp_path))
    assert [s.layout for s in got.scenes] == ["phone"]
    # Приём выключен — за картинкой не ходим вовсе.
    painter.prompts.clear()
    off = await planner.draw_backdrops(Visuals(scenes=[behind()]), cfg_of(tmp_path, visuals_backdrops_max=0))
    assert off.scenes == [] and painter.prompts == []


async def test_no_more_pictures_than_the_cap(tmp_path, painter):
    scenes = [behind(8, 12, backdrop="a beach"), behind(20, 24, backdrop="an office"), behind(40, 44, backdrop="a kitchen")]
    got = await planner.draw_backdrops(Visuals(scenes=scenes), cfg_of(tmp_path, visuals_backdrops_max=1))
    assert [s.backdrop for s in got.scenes] == ["a beach"] and len(painter.prompts) == 1


def plan_with(scene: dict):
    return SimpleNamespace(fps=30, duration=20.0, width=1080, height=1920, meta={"visuals": {"scenes": [scene]}})


def scene_dict(tmp_path, *, picture=True):
    asset = tmp_path / "bg.jpg"
    if picture:
        asset.write_bytes(b"x" * 10)
    return {
        "layout": "backdrop", "start": 5.0, "end": 8.0, "chrome": "none", "tilt": 0.0, "radius": 0.0,
        "window": {"x": 0.0, "y": 0.0, "width": 1080.0, "height": 1920.0}, "scale": 1.0, "tx": 0.0, "ty": 0.0,
        "bg": {"kind": "still", "asset": str(asset)}, "heading": {"rect": {"x": 1, "y": 1, "width": 2, "height": 2}},
        "items": [],
    }


def test_the_speaker_is_cut_out_in_place_without_soft_edges(tmp_path, monkeypatch):
    monkeypatch.setattr(matte, "cutout_enabled", lambda: True)
    scene = scene_dict(tmp_path)
    before = dict(scene["window"])
    asked = []

    def runner(request, timeout):
        asked.append(request)
        return {"ok": True, "box": [0.3, 0.2, 0.7, 1.0], "share": 0.3}

    done = matte.cut_out_scenes(plan_with(scene), tmp_path / "v.mp4", tmp_path, cfg=cfg_of(tmp_path), runner=runner)
    assert done == 1 and (asked[0]["first"], asked[0]["last"]) == (150, 240)
    assert scene["cutout"]["feather"] is False
    # Человек не увеличен и не сдвинут: окно — по-прежнему весь кадр.
    assert scene["window"] == before and scene["scale"] == 1.0 and scene["heading"] is not None


def test_a_failed_cutout_or_a_lost_picture_leaves_a_plain_frame(tmp_path, monkeypatch):
    monkeypatch.setattr(matte, "cutout_enabled", lambda: True)
    failed = scene_dict(tmp_path)
    matte.cut_out_scenes(plan_with(failed), tmp_path / "v.mp4", tmp_path, cfg=cfg_of(tmp_path),
                         runner=lambda request, timeout: {"ok": False, "reason": "человека нет"})
    assert "cutout" not in failed and failed["heading"] is None

    lost = scene_dict(tmp_path / "нет", picture=False) if False else scene_dict(tmp_path, picture=True)
    Path(lost["bg"]["asset"]).unlink()
    calls = []
    matte.cut_out_scenes(plan_with(lost), tmp_path / "v.mp4", tmp_path, cfg=cfg_of(tmp_path),
                         runner=lambda request, timeout: calls.append(request) or {"ok": True})
    assert calls == [] and "cutout" not in lost and lost["heading"] is None


def test_two_people_in_the_frame_are_never_cut_apart(tmp_path, monkeypatch):
    """Контрольная сборка 09.12.2026: в кадре на двоих вырез оставил одного
    человека, а от второго — рубашку без головы."""
    from src.core.track import FaceTrack

    monkeypatch.setattr(matte, "cutout_enabled", lambda: True)
    track = FaceTrack(fps=30, group=True)
    (tmp_path / "track.json").write_text(track.model_dump_json(), encoding="utf-8")
    calls = []
    runner = lambda request, timeout: calls.append(request) or {"ok": True, "box": [0.3, 0.2, 0.7, 1.0], "share": 0.3}  # noqa: E731

    scene = scene_dict(tmp_path)
    paper = {**scene_dict(tmp_path), "layout": "paper"}
    plan = SimpleNamespace(fps=30, duration=20.0, width=1080, height=1920,
                           meta={"visuals": {"scenes": [scene, paper]}})
    done = matte.cut_out_scenes(plan, tmp_path / "v.mp4", tmp_path, cfg=cfg_of(tmp_path), runner=runner)
    assert done == 0 and calls == []
    # Смена фона — обычным кадром без подписи; лист — с окном и своим заголовком.
    assert "cutout" not in scene and scene["heading"] is None
    assert "cutout" not in paper and paper["heading"] is not None

    # Один человек в кадре — вырез работает, как раньше.
    (tmp_path / "track.json").write_text(FaceTrack(fps=30).model_dump_json(), encoding="utf-8")
    alone = scene_dict(tmp_path)
    assert matte.cut_out_scenes(plan_with(alone), tmp_path / "v.mp4", tmp_path, cfg=cfg_of(tmp_path), runner=runner) == 1
    assert "cutout" in alone


def test_a_backdrop_scene_becomes_a_full_frame_still_in_the_plan(tmp_path):
    from tests.test_overlays_core import dress, scene, talk, visuals_of

    picture = tmp_path / "room.jpg"
    picture.write_bytes(b"jpg")
    sheet = Visuals(
        scenes=[scene("backdrop", 9, 17, backdrop="светлая гостиная", asset=str(picture))]
    )
    plan = dress(talk(30), sheet)
    scenes = visuals_of(plan)["scenes"]
    assert len(scenes) == 1
    got = scenes[0]
    assert got["bg"]["kind"] == "still" and got["bg"]["asset"] == str(picture)
    window = got["window"]
    assert list(window.values())[:2] == [0, 0], window
    assert max(window.values()) >= 1920, window


from tests.test_cutout import clip  # noqa: E402,F401  (фикстура: серый ролик 540×960)


def test_the_painter_keeps_the_person_and_swaps_everything_else(clip, tmp_path):  # noqa: F811
    """Смена фона в быстрой сборке: человек — пиксели видео, остальное — картинка,
    и до самых краёв кадра (кромка окна не тает, как у листа)."""
    import cv2
    import numpy as np

    from src.pipeline import fastrender
    from tests import test_cutout as tc

    w, h = tc.FRAME
    picture = tmp_path / "room.jpg"
    picture.write_bytes(b"jpg")
    made = tc.scene(
        layout="backdrop", window={"x": 0, "y": 0, "width": w, "height": h},
        radius=0.0, tilt=0.0, scale=1.0, tx=0.0, ty=0.0,
        bg={"kind": "still", "asset": str(picture)}, heading=None,
    )
    plan = tc.plan_of(made)
    matte.cut_out_scenes(plan, clip, tmp_path, cfg=tc.cfg(), runner=tc.in_process(tc.left_half))
    assert made["cutout"]["feather"] is False
    assert made["window"] == {"x": 0, "y": 0, "width": w, "height": h}, "спикер стоит на месте"

    painter = fastrender._Painter.__new__(fastrender._Painter)
    painter.cv2, painter.plan, painter.w, painter.h = cv2, plan, w, h
    painter._windows, painter.work_dir = {}, None
    video = (np.full((h, w), 40, np.uint8), np.full((h // 2, w // 2), 128, np.uint8),
             np.full((h // 2, w // 2), 128, np.uint8))
    room = (np.full((h, w), 220, np.uint8), np.full((h // 2, w // 2), 128, np.uint8),
            np.full((h // 2, w // 2), 128, np.uint8))
    y, _, _ = painter._in_scene(*video, 30, room)  # покой сцены

    assert y[:, : w // 2 - 12].max() <= 45, "человек цел до краёв кадра"
    assert y[2, w - 3] >= 200 and y[h - 3, w - 3] >= 150, "в углах — новый фон"
    assert y[h // 2, w // 2 + 60 :].min() >= 150
    # До сцены и после неё кадр — обычное видео.
    for frame in (0, 59):
        y0, _, _ = painter._in_scene(*video, frame, room)
        assert int(y0.max()) == 40


def test_a_short_backdrop_is_stretched_and_not_dropped():
    """Прод 04.12.2026: фон на слова «будущий интерьер» длился 1.6 с и выпал."""
    from src.core.overlay_rules import SCENE_MIN, sanitize_visuals, window_of_edl
    from tests.test_overlays_core import scene, talk

    edl = talk(30)
    window = window_of_edl(edl)
    assert window(11)[1] - window(10)[0] < SCENE_MIN  # иначе тест пуст

    short = scene("backdrop", 10, 11, backdrop="modern barbershop interior")
    kept = sanitize_visuals(Visuals(scenes=[short]), edl).scenes
    assert len(kept) == 1
    got = kept[0]
    assert got.word_from == 10 and got.word_to > 11
    assert window(got.word_to)[1] - window(got.word_from)[0] >= SCENE_MIN
    # У конца ролика сцена растёт назад.
    tail = scene("backdrop", 26, 27, backdrop="modern barbershop interior")
    late = sanitize_visuals(Visuals(scenes=[tail]), edl).scenes
    assert not late or late[0].word_from < 26
    # Обычная короткая сцена по-прежнему выпадает.
    assert sanitize_visuals(Visuals(scenes=[scene("paper", 10, 11)]), edl).scenes == []
