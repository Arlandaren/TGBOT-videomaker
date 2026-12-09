"""Социальные моменты: кнопка соцсети, которая нажимается на призыве.

Просьба владельца 09.12.2026: «если человек говорит "под постом подписывайтесь",
должна произойти анимация, где рисуется пост как в инстаграме или тиктоке со
всеми кнопками и происходит анимация лайка — такие моменты нужно везде, но
разные». Здесь закреплено то, что обязано пережить любую следующую правку:

- правила листа: виджет обязателен, моментов немного и не подряд, пост один и
  забирает кадр целиком;
- план: у каждого виджета есть место, которое не закрывает лицо и субтитры, и
  нажатие приходится на то время, когда кнопку видно;
- пост строится вокруг лица (говорящий в его окне — живое видео), а когда ему
  негде встать, вместо него рисуется колонка кнопок;
- без модели призыв узнаётся по слову — и только настоящий призыв;
- кривые нажатия (`socialAt` из `motion.mjs`) — те самые, которыми рисуется кадр.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from src.core import overlays
from src.core.edl import EDL, CaptionBlock, CaptionWord, Cut, Word
from src.core.geometry import Rect
from src.core.overlay_models import (
    OVERLAY_LIFE,
    SOCIAL_MAX,
    SOCIAL_MIN_GAP,
    Overlay,
    Visuals,
)
from src.core.overlay_rules import sanitize_visuals, validate_visuals, window_of_edl
from src.core.overlays import sfx_events, social_tap, stage_visual_assets, ui_lang
from src.pipeline import fastrender, skia_layer
from src.pipeline import visuals as planner
from tests import test_overlays_core as T

REPO = Path(__file__).resolve().parents[1]
MOTION = REPO / "render" / "src" / "visuals" / "motion.mjs"
WIDGETS = ["post", "like", "follow", "comment", "share", "save", "bell"]
ROWS = ["follow", "comment", "share", "save", "bell"]


def social(word: int, widget: str | None = "follow", **kw: Any) -> Overlay:
    return Overlay(kind="social", word_idx=word, widget=widget, **kw)


def planned(sheet: Visuals, *, n: int = 80, **head: Any) -> list[dict[str, Any]]:
    """Социальные элементы плана по листу: ровная речь, голова на обычном месте."""
    face = dict(cy=0.4, h=0.2, sway=0.004)
    face.update(head)
    plan = T.dress(T.talk(n), sheet, track=T.head(n * T.STEP + 2, **face))
    return [o for o in T.visuals_of(plan)["overlays"] if o["kind"] == "social"]


def one(widget: str, **kw: Any) -> dict[str, Any]:
    (item,) = planned(Visuals(overlays=[social(20, widget, **kw)]))
    return item


def said(text: str, **extra: Any) -> EDL:
    """Лист из фразы: слово каждые полсекунды, блоки субтитров по три слова."""
    tokens = text.split()
    words = [
        Word(idx=i, text=t, start=round(i * 0.5, 3), end=round(i * 0.5 + 0.4, 3))
        for i, t in enumerate(tokens)
    ]
    total = round(len(tokens) * 0.5, 3)
    captions = [
        CaptionBlock(words=[CaptionWord(word_idx=j) for j in range(i, min(i + 3, len(tokens)))])
        for i in range(0, len(tokens), 3)
    ]
    return EDL(
        source_duration=total,
        words=words,
        cuts=[Cut(src_in=0.0, src_out=total, reason="keep")],
        captions=captions,
        preset="pulse",
        **extra,
    )


# ------------------------------------------------------------------ правила листа


def test_a_social_moment_needs_a_widget_and_only_a_comment_keeps_text():
    edl = T.talk(80)
    sheet = Visuals(
        overlays=[
            social(5, None),
            social(20, "follow", text="лишний текст"),
            social(50, "comment", text="  ХОЧУ   ГАЙД "),
        ]
    )
    assert any("widget" in issue for issue in validate_visuals(edl, sheet))
    got = sanitize_visuals(sheet, edl)
    assert [(o.widget, o.text) for o in got.overlays] == [("follow", None), ("comment", "ХОЧУ ГАЙД")]
    assert validate_visuals(edl, got) == []
    assert sanitize_visuals(got, edl) == got, "повторная чистка лист не меняет"


def test_a_number_typed_in_the_comment_has_to_be_spoken():
    """Правило честности — и для поля комментария: выдуманной цифры на экране нет."""
    edl = said("а теперь напишите в комментариях число 777 и я отвечу каждому лично прямо сегодня")
    kept = sanitize_visuals(Visuals(overlays=[social(4, "comment", text="777")]), edl)
    lost = sanitize_visuals(Visuals(overlays=[social(4, "comment", text="555")]), edl)
    assert [o.text for o in kept.overlays] == ["777"]
    assert lost.overlays == []


def test_social_moments_are_few_and_never_back_to_back():
    edl = T.talk(200)
    window_of = window_of_edl(edl)
    # Шесть призывов через каждые ~2.5 с: подряд не встают, больше потолка — тоже.
    words = [10 + 7 * i for i in range(6)]
    got = sanitize_visuals(Visuals(overlays=[social(w, "follow") for w in words]), edl)
    starts = [window_of(o.word_idx)[0] for o in got.overlays]
    assert 0 < len(starts) <= SOCIAL_MAX
    assert all(b - a >= SOCIAL_MIN_GAP - 1e-6 for a, b in zip(starts, starts[1:]))

    far = [10, 60, 110, 160]
    got = sanitize_visuals(Visuals(overlays=[social(w, "save") for w in far]), edl)
    assert len(got.overlays) == SOCIAL_MAX, "потолок на ролик"


def test_the_post_is_one_per_reel_and_nothing_else_shares_its_seconds():
    edl = T.talk(200)
    sheet = Visuals(
        overlays=[
            social(20, "post"),
            T.chip(22, "важно"),  # попадает на секунды поста
            Overlay(kind="sticker", word_idx=24, emoji="🔥"),
            social(90, "post"),  # второй пост
            T.chip(120, "потом"),
        ]
    )
    faults = validate_visuals(edl, sheet)
    assert any("пост" in fault for fault in faults)
    got = sanitize_visuals(sheet, edl)
    assert [(o.kind, o.widget, o.word_idx) for o in got.overlays] == [
        ("social", "post", 20),
        ("chip", None, 120),
    ]
    assert validate_visuals(edl, got) == []


# ------------------------------------------------------------------ план


@pytest.mark.parametrize("widget", WIDGETS)
def test_every_widget_gets_a_place_and_a_tap_the_viewer_can_see(widget: str):
    item = one(widget)
    look = item["social"]
    fps = 30
    life = round((item["end"] - item["start"]) * fps)
    assert OVERLAY_LIFE["social"][0] * fps - 1 <= life <= OVERLAY_LIFE["social"][1] * fps + 1
    # Палец нажимает, когда виджет уже вошёл, и ответ кнопки успевает прожить.
    assert item["in_frames"] + 0.25 * fps <= look["tap"] <= life - item["out_frames"] - 0.5 * fps
    assert look["widget"] == widget and look["unit"] > 0
    rect = T.rect_of(item)
    assert rect.x >= 0 and rect.y >= 0 and rect.right <= 1080 and rect.bottom <= 1920
    assert look["font"].endswith("GolosText-Bold.ttf")
    assert look["face"]["size"] > 0, "откуда снять аватар"


@pytest.mark.parametrize("widget", ROWS)
def test_a_row_keeps_off_the_face_and_the_captions(widget: str):
    sheet = Visuals(overlays=[social(20, widget)])
    plan = T.dress(T.talk(80), sheet, track=T.head(30, cy=0.4, h=0.2, sway=0.004))
    (item,) = T.visuals_of(plan)["overlays"]
    rect = T.rect_of(item)
    face = overlays.face_at(T.head(30, cy=0.4, h=0.2, sway=0.004), item["start"], item["end"], (1080, 1920))
    assert not rect.overlaps(face.box)
    for block in plan.blocks:
        if block.rect is not None and block.start < item["end"] and block.end > item["start"]:
            assert not rect.overlaps(block.rect), "строка легла на субтитр"
    look = item["social"]
    assert rect.height == look["unit"]
    assert look["font_size"] > 0
    if widget == "follow":
        assert 0 < look["button"] < rect.width
    else:
        assert 0 < look["field"] < rect.width


def test_labels_follow_the_script_of_the_speech():
    assert ui_lang(["Подпишись", "на", "канал"]) == "ru"
    assert ui_lang(["subscribe", "to", "my", "channel"]) == "en"
    assert ui_lang([]) == "ru"
    assert (one("follow")["social"]["label"], one("follow")["social"]["done"]) == (
        "Подписаться",
        "Вы подписаны",
    )
    english = T.talk(80)
    english.words = [w.model_copy(update={"text": "hello"}) for w in english.words]
    plan = T.dress(english, Visuals(overlays=[social(20, "save")]), track=T.head(30, cy=0.4, h=0.2))
    (item,) = T.visuals_of(plan)["overlays"]
    assert (item["social"]["label"], item["social"]["done"]) == ("Save", "Saved")


def test_the_comment_types_what_was_asked_and_fits_its_field():
    short = one("comment", text="ГАЙД")["social"]
    assert short["text"] == "ГАЙД"
    blank = one("comment")["social"]
    assert blank["text"] == overlays.SOCIAL_COMMENT
    long = one("comment", text="хочу подробный разбор рынка")
    look = long["social"]
    # Длинный текст сначала мельчает, потом режется — но поле не разрывает.
    assert look["font_size"] <= short["font_size"]
    assert overlays.ui_width(look["text"], look["font_size"]) <= look["field"]
    assert T.rect_of(long).right <= 1080
    # Комментарий печатается до нажатия, поэтому палец приходит позже, чем у кнопки.
    assert look["tap"] > one("follow")["social"]["tap"]


def test_the_post_is_built_around_the_face():
    item = one("post")
    look = item["social"]
    rect, hole = T.rect_of(item), Rect.from_dict(look["hole"])
    track = T.head(30, cy=0.4, h=0.2, sway=0.004)
    face = overlays.face_at(track, item["start"], item["end"], (1080, 1920))
    # Окно поста прозрачно: говорящий в нём — живое видео, и лицо обязано быть внутри.
    assert hole.x <= face.box.x and face.box.right <= hole.right
    assert hole.y <= face.box.y and face.box.bottom <= hole.bottom
    assert rect.y + look["head"] == hole.y and hole.bottom + look["foot"] == rect.bottom
    assert (rect.x, rect.width) == (hole.x, hole.width)
    assert item["anim"] == "fade", "пост стоит на месте: под окном живое видео"
    assert look["icon"] > 0 and look["lines"] in (0, 2)


def test_without_room_around_the_face_the_post_becomes_the_button_rail():
    # Лицо низко, почти у субтитра: подвалу поста под ним встать негде.
    (item,) = planned(Visuals(overlays=[social(20, "post")]), cy=0.47, h=0.2)
    assert item["social"]["widget"] == "like"
    assert "hole" not in item["social"]
    # Лица в кадре не нашлось — строить пост не вокруг чего.
    plan = T.dress(T.talk(80), Visuals(overlays=[social(20, "post")]))
    (blind,) = T.visuals_of(plan)["overlays"]
    assert blind["social"]["widget"] == "like"


def test_the_button_rail_stands_at_the_edge_like_in_a_feed():
    item = one("like")
    rect = T.rect_of(item)
    assert item["social"]["side"] == "right" and rect.right > 0.9 * 1080
    assert item["anim"] == "from_right"
    assert rect.height > 4 * rect.width, "четыре кнопки в столбик"
    # Голова у правого края — колонка уходит налево.
    (left,) = planned(Visuals(overlays=[social(20, "like")]), cx=0.86, cy=0.56, h=0.24)
    assert left["social"]["side"] == "left" and left["anim"] == "from_left"


def test_the_tap_clicks_exactly_when_the_button_is_pressed():
    edl = T.talk(80)
    sheet = Visuals(overlays=[social(20, "follow")])
    (item,) = planned(sheet)
    events = sfx_events(sheet, window_of_edl(edl), edl.timeline().duration)
    assert (item["start"], "swish") in events
    (tap,) = [at for at, name in events if name == overlays.SFX_SOCIAL_TAP]
    assert abs(tap - (item["start"] + item["social"]["tap"] / 30)) <= 1 / 30 + 1e-6
    assert social_tap(1.0, "follow") == 0.5, "короткая жизнь — нажатие посередине"


def test_staging_survives_a_missing_video_and_stages_the_font(tmp_path: Path):
    plan = T.dress(
        T.talk(80),
        Visuals(overlays=[social(20, "post"), social(50, "follow")]),
        track=T.head(30, cy=0.4, h=0.2, sway=0.004),
    )
    stage_visual_assets(plan, tmp_path, T.cfg())
    post, follow = T.visuals_of(plan)["overlays"]
    for item in (post, follow):
        assert item["social"]["font"] == "GolosText-Bold.ttf"
        assert (tmp_path / "GolosText-Bold.ttf").is_file()
        assert item["social"]["avatar"] is None, "видео нет — в кружке силуэт"
    assert post["social"]["backdrop"] is None, "видео нет — под постом ровное затемнение"
    # Повторный вызов ничего не портит.
    stage_visual_assets(plan, tmp_path, T.cfg())
    assert T.visuals_of(plan)["overlays"][0]["social"]["font"] == "GolosText-Bold.ttf"


def test_the_browser_draws_the_moment_on_every_frame_of_its_life():
    """Skia этот вид не рисует, а быстрая сборка снимает его браузером покадрово."""
    plan = T.dress(
        T.talk(80), Visuals(overlays=[social(20, "follow")]), track=T.head(30, cy=0.4, h=0.2)
    )
    (item,) = T.visuals_of(plan)["overlays"]
    assert not skia_layer.owns_overlay(item)
    total = round(plan.duration * plan.fps)
    plan.blocks = []
    work = fastrender.browser_work(plan, total, skia=(frozenset(), frozenset()))
    first, last = round(item["start"] * plan.fps), round(item["end"] * plan.fps)
    life = set(range(first + 1, last))
    assert life <= set(work.overlay), "виджет снимается прозрачным слоем поверх видео"
    assert not life & set(work.reuse), "нажатие — движение, кадр не переиспользуется"


# ------------------------------------------------------------------ лист без модели и от модели


def test_the_free_placer_hears_a_call_to_action():
    edl = said(
        "сегодня расскажу как я заработал первый миллион на маркетплейсах за один год "
        "и если было полезно подписывайтесь на канал чтобы не пропустить новые разборы "
        "а ещё обязательно напишите в комментариях свой вопрос я отвечу каждому лично "
        "в ближайшие дни постараюсь никого не забыть и разобрать самые частые темы "
        "и конечно поставьте лайк этому видео если хотите продолжение этой истории"
    )
    calls = planner.social_calls(edl.words)
    by_widget = {o.widget: edl.words[o.word_idx].text for o in calls}
    assert by_widget == {"follow": "подписывайтесь", "comment": "комментариях", "post": "лайк"}
    sheet = planner.fallback_visuals(edl)
    kept = [o.widget for o in sheet.overlays if o.kind == "social"]
    assert kept == ["follow", "comment", "post"]
    assert validate_visuals(edl, sheet) == []


def test_a_story_about_subscribers_is_not_a_call():
    edl = said(
        "у меня сто тысяч подписчиков я подписал договор и сохранил деньги "
        "а потом отправил посылку другу и мне понравилось"
    )
    assert planner.social_calls(edl.words) == []
    # Один виджет — один раз за ролик.
    twice = said("подпишись прямо сейчас и ещё раз подпишись если не подписался сохрани это видео")
    assert [o.widget for o in planner.social_calls(twice.words)] == ["follow", "save"]


def test_the_model_can_name_the_widget_and_only_a_known_one():
    props = planner.VISUALS_SCHEMA["properties"]["overlays"]["items"]["properties"]
    assert "social" in props["kind"]["enum"]
    assert set(WIDGETS) <= set(props["widget"]["enum"]) and None in props["widget"]["enum"]
    sheet = planner.visuals_from_answer(
        {
            "overlays": [
                {"kind": "social", "word_idx": 5, "widget": "comment", "text": " ГАЙД ", "slot": "chest"},
                {"kind": "social", "word_idx": 30, "widget": "follow", "text": "не нужен"},
                {"kind": "social", "word_idx": 60, "widget": "dislike"},
            ],
            "scenes": [],
        }
    )
    assert [(o.widget, o.text, o.slot) for o in sheet.overlays] == [
        ("comment", "ГАЙД", "auto"),
        ("follow", None, "auto"),
    ], "чужой виджет снят, место всегда выбирает программа"


def test_taste_keeps_the_call_when_stickers_crowd_the_reel():
    edl = T.talk(120)
    crowd = [Overlay(kind="sticker", word_idx=w, emoji="🔥") for w in range(4, 118, 3)]
    sheet = sanitize_visuals(Visuals(overlays=[*crowd, social(60, "follow")]), edl)
    got = planner.tasteful(sheet, edl)
    assert [o.widget for o in got.overlays if o.kind == "social"] == ["follow"]


# ------------------------------------------------------------------ кривые нажатия


def _social_states(overlay: dict[str, Any], fps: int) -> list[dict[str, Any]]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("нет node")
    script = (
        "const m = await import(process.argv[1]);"
        "const o = JSON.parse(process.argv[2]); const fps = Number(process.argv[3]);"
        "const f0 = Math.round(o.start * fps), f1 = Math.round(o.end * fps);"
        "const out = [];"
        "for (let f = f0; f <= f1; f++) out.push({f: f - f0, ...m.socialAt(o, f, fps)});"
        "console.log(JSON.stringify(out));"
    )
    done = subprocess.run(
        [node, "--input-type=module", "-e", script, MOTION.as_uri(), json.dumps(overlay), str(fps)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    if done.returncode != 0:
        pytest.fail(f"socialAt упал: {done.stderr.strip()[-1500:]}")
    return json.loads(done.stdout)


@pytest.mark.parametrize("fps", [24, 30, 60])
def test_the_press_is_one_gesture_with_no_way_back(fps: int):
    tap = round(1.2 * fps)
    overlay = {
        "start": 2.0,
        "end": 4.8,
        "in_frames": round(0.45 * fps),
        "out_frames": round(0.35 * fps),
        "social": {"tap": tap},
    }
    rows = _social_states(overlay, fps)
    by_frame = {row["f"]: row for row in rows}

    # До нажатия кнопка не нажата и ничего не летит; после — нажата насовсем.
    for row in rows:
        if row["f"] < tap:
            assert row["done"] == 0 and row["pop"] == 0 and row["burst"] == 0 and row["heart"] == 0
        assert 0 <= row["press"] <= 1 and 0 <= row["typed"] <= 1 and -1 <= row["ring"] <= 1
    done = [row["done"] for row in rows]
    assert done == sorted(done) and done[-1] == 1, "состояние кнопки не откатывается"
    # Палец давит сильнее всего ровно на кадре нажатия и отпускает.
    assert by_frame[tap]["press"] == 1
    assert max(rows, key=lambda r: r["press"])["f"] == tap
    assert rows[-1]["press"] == 0 and rows[0]["press"] == 0
    # Текст комментария допечатан до того, как палец пошёл вниз.
    assert by_frame[tap - round(0.12 * fps)]["typed"] == 1
    typed = [row["typed"] for row in rows]
    assert typed == sorted(typed) and typed[0] == 0
    # Всё, что запускает нажатие, успевает доиграть до ухода.
    last = rows[-1]
    assert last["burst"] == 1 and last["heart"] == 1 and last["fly"] == 1 and last["ring"] == 0
    assert not last["caret"], "после отправки курсора нет"
