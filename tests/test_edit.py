"""Редактор сцен: лист → сцены и правки → новый лист (`core/edit.py`).

Всё здесь — данные: ни базы, ни файлов. Сборку версии ролика из нового листа
проверяет прогон на сервере.
"""

from __future__ import annotations

import pytest

from src.core.edit import EditError, apply_edits, changed, scenes_of
from src.core.edl import Broll, BrollAnim, CaptionBlock, CaptionWord, Cut, Emphasis, Sfx
from tests.test_edl import base_edl, blocks, words


def edl9(**kw):
    """Девять слов по полсекунды, три сцены по три слова."""
    return base_edl(**kw)


def test_scenes_follow_the_caption_blocks():
    scenes = scenes_of(edl9(), apply_cuts=True)
    assert [s["i"] for s in scenes] == [0, 1, 2]
    assert scenes[0]["text"] == "w0 w1 w2"
    assert [w["idx"] for w in scenes[1]["words"]] == [3, 4, 5]
    assert scenes[0]["start"] == 0.0 and scenes[1]["start"] == pytest.approx(1.5)
    assert scenes[0]["position"] == "auto" and scenes[0]["size"] == "m" and scenes[0]["media"] is None


def test_a_scene_cut_away_by_the_edit_is_not_a_scene():
    """Вторая сцена целиком под вырезанным куском — в ролике её нет."""
    cuts = [Cut(src_in=0.0, src_out=1.45, reason="keep"), Cut(src_in=1.45, src_out=3.0, reason="drop_silence"),
            Cut(src_in=3.0, src_out=4.9, reason="keep")]
    edl = edl9(cuts=cuts)
    scenes = scenes_of(edl, apply_cuts=True)
    assert [s["i"] for s in scenes] == [0, 2]
    # Времена — уже на таймлайне результата: третья сцена идёт сразу за первой.
    assert scenes[1]["start"] == pytest.approx(1.45)
    # Ролик собран без нарезки — куски не применены, и сцена на месте.
    assert [s["i"] for s in scenes_of(edl, apply_cuts=False)] == [0, 1, 2]


def test_text_with_the_same_number_of_words_replaces_them_one_to_one():
    edl = edl9()
    new, cut_on = apply_edits(edl, {"scenes": {"1": {"text": "Эта тачка лям"}}}, apply_cuts=True)
    assert [new.words[i].text for i in (3, 4, 5)] == ["Эта", "тачка", "лям"]
    assert cut_on is True and changed(edl, new)
    # Исходный лист не тронут, времена слов те же.
    assert edl.words[3].text == "w3"
    assert [(w.start, w.end) for w in new.words] == [(w.start, w.end) for w in edl.words]


def test_extra_words_ride_in_the_last_word():
    new, _ = apply_edits(edl9(), {"scenes": {"0": {"text": "Нет брат вот Курей лям 300"}}}, apply_cuts=True)
    assert [new.words[i].text for i in (0, 1, 2)] == ["Нет", "брат", "вот Курей лям 300"]
    assert [cw.word_idx for cw in new.captions[0].words] == [0, 1, 2]


def test_fewer_words_span_the_whole_scene_and_keep_the_accent_slot():
    """Два слова на три места: первое и последнее, чтобы текст стоял всю сцену."""
    edl = edl9(captions=blocks([[0, 1, 2], [3, 4, 5], [6, 7, 8]], {2: Emphasis.ACCENT}))
    new, _ = apply_edits(edl, {"scenes": {"0": {"text": "Привет мир"}}}, apply_cuts=True)
    block = new.captions[0]
    assert [cw.word_idx for cw in block.words] == [0, 2]
    assert [new.words[0].text, new.words[2].text] == ["Привет", "мир"]
    assert block.words[1].emphasis == Emphasis.ACCENT
    # Слово 1 в кадре не показывается, но из ролика не вырезано.
    assert new.cuts == edl.cuts and new.words[1].text == "w1"


def test_empty_text_removes_the_scene_but_not_the_speech():
    edl = edl9()
    new, _ = apply_edits(edl, {"scenes": {"1": {"text": "   "}}}, apply_cuts=True)
    assert len(new.captions) == 2
    assert [cw.word_idx for b in new.captions for cw in b.words] == [0, 1, 2, 6, 7, 8]
    assert new.cuts == edl.cuts


def test_cutting_a_word_removes_it_from_the_frame_and_from_the_video():
    cuts = [Cut(src_in=0.0, src_out=4.9, reason="hook", framing="tight")]
    edl = edl9(cuts=cuts, sfx=[Sfx(at_word_idx=4, name="whoosh")])
    new, cut_on = apply_edits(edl, {"scenes": {"1": {"cut": [4]}}}, apply_cuts=True)
    assert cut_on
    assert [cw.word_idx for cw in new.captions[1].words] == [3, 5]
    kept = [(c.src_in, c.src_out) for c in new.kept_cuts]
    # Слово 4 звучит 2.0–2.4, следующее начинается в 2.5: пауза уходит вместе со словом.
    assert kept == [(0.0, 2.0), (2.5, 4.9)]
    assert new.kept_cuts[0].reason == "hook" and new.kept_cuts[1].reason == "keep"
    assert all(c.framing == "tight" for c in new.kept_cuts)
    assert new.sfx == [], "звук на вырезанном слове не играет"
    # Сцены нового листа: слово пропало, время сцены сжалось.
    scene = scenes_of(new, apply_cuts=True)[1]
    assert scene["text"] == "w3 w5"


def test_cutting_a_word_in_an_uncut_reel_cuts_only_that_word():
    """Ролик собран «без нарезки»: вырезанное слово включает нарезку, но паузы остаются."""
    cuts = [Cut(src_in=0.0, src_out=1.0, reason="keep"), Cut(src_in=1.0, src_out=1.5, reason="drop_silence"),
            Cut(src_in=1.5, src_out=4.9, reason="keep")]
    edl = edl9(cuts=cuts)
    new, cut_on = apply_edits(edl, {"scenes": {"2": {"cut": [7]}}}, apply_cuts=False)
    assert cut_on is True
    assert [(c.src_in, c.src_out) for c in new.kept_cuts] == [(0.0, 3.5), (4.0, 4.9)]


def test_neighbouring_cut_words_make_one_hole():
    edl = edl9(cuts=[Cut(src_in=0.0, src_out=4.9, reason="keep")])
    new, _ = apply_edits(edl, {"scenes": {"1": {"cut": [3, 4]}}}, apply_cuts=True)
    assert [(c.src_in, c.src_out) for c in new.kept_cuts] == [(0.0, 1.5), (2.5, 4.9)]


def test_cutting_everything_is_refused():
    edl = base_edl(words=words(2), groups=[[0, 1]], cuts=[Cut(src_in=0.0, src_out=0.9, reason="keep")],
                   source_duration=0.9)
    with pytest.raises(EditError) as err:
        apply_edits(edl, {"scenes": {"0": {"cut": [0, 1]}}}, apply_cuts=True)
    assert err.value.code == "edit_empty"


def test_only_the_scenes_own_words_can_be_cut():
    with pytest.raises(EditError):
        apply_edits(edl9(), {"scenes": {"0": {"cut": [5]}}}, apply_cuts=True)


def test_position_and_size_are_written_to_the_block():
    new, _ = apply_edits(edl9(), {"scenes": {"0": {"position": "top", "size": "l"}}}, apply_cuts=True)
    assert new.captions[0].position == "top" and new.captions[0].size == "l"
    assert new.captions[1].size == "m"
    with pytest.raises(EditError):
        apply_edits(edl9(), {"scenes": {"0": {"size": "huge"}}}, apply_cuts=True)


def test_a_quiet_block_moved_down_becomes_a_poster():
    """Тихий регистр бывает только наверху: блок, поставленный человеком ниже,
    играет плакатом — иначе рендерер получил бы блок, какого не умеет."""
    quiet = CaptionBlock(words=[CaptionWord(word_idx=i) for i in (0, 1, 2)], position="top", quiet=True)
    edl = edl9(captions=[quiet, *blocks([[3, 4, 5], [6, 7, 8]])])
    new, _ = apply_edits(edl, {"scenes": {"0": {"position": "bottom"}}}, apply_cuts=True)
    assert new.captions[0].position == "bottom" and new.captions[0].quiet is False


def test_a_long_quiet_block_stays_at_the_top():
    ws = words(11)
    long_quiet = CaptionBlock(words=[CaptionWord(word_idx=i) for i in range(8)], position="top", quiet=True)
    edl = base_edl(words=ws, captions=[long_quiet, *blocks([[8, 9, 10]])])
    assert scenes_of(edl, apply_cuts=True)[0]["movable"] is False
    new, _ = apply_edits(edl, {"scenes": {"0": {"position": "center"}}}, apply_cuts=True)
    assert new.captions[0].position == "top" and new.captions[0].quiet is True


def test_a_single_list_item_plays_as_a_poster():
    items = [CaptionBlock(words=[CaptionWord(word_idx=i)], item=True, emoji="✅") for i in (0, 1)]
    edl = base_edl(words=words(5), captions=[*items, *blocks([[2, 3, 4]])])
    new, _ = apply_edits(edl, {"scenes": {"1": {"text": ""}}}, apply_cuts=True)
    assert new.captions[0].item is False and new.captions[0].emoji is None


def test_an_own_picture_is_attached_to_the_scene_and_replaces_the_old_one():
    old = Broll(word_idx=4, duration=2.0, query="car", anim=BrollAnim.POP_IN, anchor="card", asset="/cache/car.png")
    edl = edl9(broll=[old])
    scene = scenes_of(edl, apply_cuts=True)[1]
    assert scene["media"] == {"word": "w4", "custom": False}

    new, _ = apply_edits(edl, {"scenes": {"1": {"media": {"op": "set", "key": "edit-media/42/a.jpg"}}}},
                         apply_cuts=True)
    assert len(new.broll) == 1
    pic = new.broll[0]
    assert pic.word_idx == 3 and pic.asset_key == "edit-media/42/a.jpg" and pic.asset is None
    assert 1.5 <= pic.duration <= 2.5
    assert scenes_of(new, apply_cuts=True)[1]["media"] == {"word": "w3", "custom": True}

    gone, _ = apply_edits(edl, {"scenes": {"1": {"media": {"op": "remove"}}}}, apply_cuts=True)
    assert gone.broll == []


def test_pictures_too_close_are_refused_with_a_clear_code():
    edits = {"scenes": {"0": {"media": {"op": "set", "key": "k1"}}, "1": {"media": {"op": "set", "key": "k2"}}}}
    with pytest.raises(EditError) as err:
        apply_edits(edl9(), edits, apply_cuts=True)
    assert err.value.code == "edit_media_close"


def test_a_picture_on_a_cut_word_goes_with_it():
    old = Broll(word_idx=4, duration=2.0, query="car", anim=BrollAnim.POP_IN, anchor="card")
    edl = edl9(broll=[old], cuts=[Cut(src_in=0.0, src_out=4.9, reason="keep")])
    new, _ = apply_edits(edl, {"scenes": {"1": {"cut": [4]}}}, apply_cuts=True)
    assert new.broll == []


def test_the_title_can_be_rewritten_or_removed():
    edl = edl9(title="Старый заголовок")
    new, _ = apply_edits(edl, {"title": "  Новый   заголовок "}, apply_cuts=True)
    assert new.title == "Новый заголовок"
    none, _ = apply_edits(edl, {"title": ""}, apply_cuts=True)
    assert none.title is None


def test_no_edits_change_nothing():
    edl = edl9()
    new, cut_on = apply_edits(edl, {"scenes": {}}, apply_cuts=False)
    assert not changed(edl, new) and cut_on is False


@pytest.mark.parametrize("bad", [{"scenes": {"9": {}}}, {"scenes": {"x": {}}}, {"scenes": []},
                                 {"scenes": {"0": {"text": "я" * 400}}}, {"scenes": {"0": {"position": "left"}}},
                                 {"scenes": {"0": {"media": {"op": "set"}}}}])
def test_garbage_is_refused(bad):
    with pytest.raises(EditError):
        apply_edits(edl9(), bad, apply_cuts=True)


def test_the_edited_list_still_builds_a_plan():
    """Новый лист обязан собираться в план рендера: вырезанное слово, своя
    картинка, размер и место — всё разом."""
    from src.core.render_plan import build_plan

    edl = edl9(cuts=[Cut(src_in=0.0, src_out=4.9, reason="keep")])
    edits = {"scenes": {"0": {"text": "Привет мир", "size": "l", "position": "top"},
                        "1": {"cut": [4]}, "2": {"media": {"op": "set", "key": "k"}, "size": "s"}}}
    new, cut_on = apply_edits(edl, edits, apply_cuts=True)
    plan = build_plan(new, "video.mp4", fps=30, width=1080, height=1920, apply_cuts=cut_on)
    assert len(plan.blocks) == 3 and len(plan.broll) == 1
    texts = [" ".join(w.text for w in b.words) for b in plan.blocks]
    assert "w4" not in " ".join(texts)

    def biggest(block):
        return max(w.size or 0 for w in block.words)

    base = build_plan(edl, "video.mp4", fps=30, width=1080, height=1920, apply_cuts=True)
    assert biggest(plan.blocks[2]) < biggest(base.blocks[2]), "маленький размер — мельче кегля темы"


def test_cutting_a_word_in_a_reel_without_any_cuts():
    """В листе нет ни одного реза (ролик без пауз): вырезанное слово режется из
    цельного исходника, а не объявляет ролик пустым."""
    edl = edl9()
    assert edl.cuts == []
    new, cut_on = apply_edits(edl, {"scenes": {"1": {"cut": [4]}}}, apply_cuts=True)
    assert cut_on and [(c.src_in, c.src_out) for c in new.kept_cuts] == [(0.0, 2.0), (2.5, edl.source_duration)]


# ------------------------------------------------------------ найдено ревью 28.11.2026


def test_changing_pictures_or_cuts_replans_the_sound_accents():
    """Звуковые акценты стоят на словах картинок и резов. Убрали картинку —
    её whoosh уходит; своя картинка — получит свой. Пустой список сведение
    расставит заново (`audio_post.plan_sfx`)."""
    old = Broll(word_idx=4, duration=2.0, query="car", anim=BrollAnim.POP_IN, anchor="card")
    edl = edl9(broll=[old], sfx=[Sfx(at_word_idx=4, name="whoosh")])
    gone, _ = apply_edits(edl, {"scenes": {"1": {"media": {"op": "remove"}}}}, apply_cuts=True)
    assert gone.sfx == []
    own, _ = apply_edits(edl, {"scenes": {"0": {"media": {"op": "set", "key": "k"}}}}, apply_cuts=True)
    assert own.sfx == []
    # Правка текста картинок и резов не трогает — расстановка остаётся.
    text, _ = apply_edits(edl, {"scenes": {"2": {"text": "новый текст"}}}, apply_cuts=True)
    assert text.sfx == edl.sfx


def test_cutting_words_before_the_split_moves_the_reveal_with_them():
    """«Два видео»: раскрытие стоит в секундах результата. Вырезали слово
    раньше него — раскрытие сдвигается на ту же длину, а не остаётся на месте."""
    edl = edl9(cuts=[Cut(src_in=0.0, src_out=4.9, reason="keep")], split_until=3.0)
    new, _ = apply_edits(edl, {"scenes": {"0": {"cut": [1]}}}, apply_cuts=True)
    # Слово 1 звучит 0.5–0.9, следующее с 1.0: дыра 0.5–1.0, полсекунды.
    assert new.split_until == pytest.approx(2.5)
    # Вырезанное ПОСЛЕ раскрытия его не двигает.
    later, _ = apply_edits(edl, {"scenes": {"2": {"cut": [7]}}}, apply_cuts=True)
    assert later.split_until == pytest.approx(3.0)


@pytest.mark.parametrize("cut", [[{}], ["1"], [True], [None]])
def test_cut_lists_must_hold_word_numbers(cut):
    with pytest.raises(EditError) as err:
        apply_edits(edl9(), {"scenes": {"0": {"cut": cut}}}, apply_cuts=True)
    assert err.value.code == "edit_bad"


# ------------------------------------------------------------------ скрытые сцены


def bare9(**kw):
    """Тот же ролик без своих субтитров: вшитые в исходник или галочка выключена."""
    return edl9(captions=[], source_captions=True, **kw)


def test_a_reel_without_captions_still_has_scenes_over_all_its_speech():
    """Редактор такого ролика был пуст: «нет сцен с текстом» (04.12.2026)."""
    scenes = scenes_of(bare9(), apply_cuts=True)
    assert [w["idx"] for s in scenes for w in s["words"]] == list(range(9))
    assert all(s["hidden"] for s in scenes)
    assert [s["i"] for s in scenes] == ["w0", "w4", "w8"]
    assert scenes[1]["start"] == pytest.approx(2.0)
    # У ролика с субтитрами скрытых сцен нет, а обычные так и помечены.
    assert [s["hidden"] for s in scenes_of(edl9(), apply_cuts=True)] == [False, False, False]


def test_a_pause_or_the_end_of_a_phrase_starts_a_new_hidden_scene():
    ws = words(6)
    ws[1].text = "конец."
    ws[3].end, ws[4].start = 1.6, 2.25  # пауза 0.65 с после слова 3
    scenes = scenes_of(bare9(words=ws), apply_cuts=True)
    assert [[w["idx"] for w in s["words"]] for s in scenes] == [[0, 1], [2, 3], [4, 5]]


def test_a_hidden_scene_can_show_its_speech_as_text():
    edl = bare9()
    new, _ = apply_edits(edl, {"scenes": {"w4": {"show": True, "position": "bottom", "size": "l"}}}, apply_cuts=True)
    assert [[cw.word_idx for cw in b.words] for b in new.captions] == [[4, 5, 6, 7]]
    assert new.captions[0].position == "bottom" and new.captions[0].size == "l"
    assert changed(edl, new)
    # Показанная сцена — обычная, остальная речь по-прежнему скрытая.
    assert [(s["i"], s["hidden"]) for s in scenes_of(new, apply_cuts=True)] == [("w0", True), (0, False), ("w8", True)]


def test_text_written_into_a_hidden_scene_goes_into_the_frame():
    new, _ = apply_edits(bare9(), {"scenes": {"w0": {"text": "Привет друзья"}, "w8": {"text": "Пока"}}}, apply_cuts=True)
    assert [[cw.word_idx for cw in b.words] for b in new.captions] == [[0, 3], [8]]
    assert [new.words[i].text for i in (0, 3, 8)] == ["Привет", "друзья", "Пока"]


def test_a_hidden_scene_left_alone_or_emptied_adds_no_text():
    edl = bare9()
    for change in ({"size": "l"}, {"text": ""}, {"show": False}):
        new, _ = apply_edits(edl, {"scenes": {"w0": change}}, apply_cuts=True)
        assert new.captions == []


def test_words_can_be_cut_from_a_hidden_scene_and_a_picture_put_on_it():
    edl = bare9(cuts=[Cut(src_in=0.0, src_out=4.9, reason="keep")])
    new, cut_on = apply_edits(
        edl, {"scenes": {"w0": {"cut": [1]}, "w4": {"media": {"op": "set", "key": "edit-media/1/a.jpg"}}}}, apply_cuts=True
    )
    assert cut_on and new.captions == []
    assert new.out_duration == pytest.approx(4.4)
    assert [(b.word_idx, b.asset_key) for b in new.broll] == [(4, "edit-media/1/a.jpg")]
    # Слова чужой сцены вырезать нельзя и здесь.
    with pytest.raises(EditError):
        apply_edits(edl, {"scenes": {"w0": {"cut": [5]}}}, apply_cuts=True)


def test_an_unknown_hidden_scene_is_refused():
    with pytest.raises(EditError) as err:
        apply_edits(bare9(), {"scenes": {"w1": {"show": True}}}, apply_cuts=True)
    assert err.value.code == "edit_bad"


def test_a_scene_whose_text_was_erased_comes_back_as_a_hidden_one():
    erased, _ = apply_edits(edl9(), {"scenes": {"1": {"text": ""}}}, apply_cuts=True)
    scenes = scenes_of(erased, apply_cuts=True)
    assert [(s["i"], s["hidden"]) for s in scenes] == [(0, False), ("w3", True), (1, False)]
    back, _ = apply_edits(erased, {"scenes": {"w3": {"show": True}}}, apply_cuts=True)
    assert [[cw.word_idx for cw in b.words] for b in back.captions] == [[0, 1, 2], [3, 4, 5], [6, 7, 8]]


def test_a_reel_with_shown_hidden_scenes_still_builds_a_plan():
    from src.core.edl import validate_edl

    new, _ = apply_edits(bare9(), {"scenes": {"w0": {"text": "Раз два"}, "w4": {"show": True}}}, apply_cuts=True)
    assert validate_edl(new) == []


# ------------------------------------------------------------ вырезать кусок по времени


def test_a_trimmed_span_is_cut_to_the_millisecond():
    """Владелец 10.12.2026: убирать кадры секундами и миллисекундами. Кусок
    между словами — без слов: субтитры на месте, ролик короче ровно на кусок."""
    edl = edl9(cuts=[Cut(src_in=0.0, src_out=4.9, reason="hook")])
    new, cut_on = apply_edits(edl, {"trim": [[0.905, 0.985]]}, apply_cuts=True)
    assert cut_on
    assert [(c.src_in, c.src_out) for c in new.kept_cuts] == [(0.0, 0.905), (0.985, 4.9)]
    assert new.out_duration == pytest.approx(4.9 - 0.08)
    assert [len(b.words) for b in new.captions] == [3, 3, 3]


def test_trim_times_are_read_on_the_reels_own_timeline():
    """Человек видит ролик после нарезки: его 1.5 с — это 2.0 с исходника."""
    cuts = [Cut(src_in=0.0, src_out=1.0, reason="keep"), Cut(src_in=1.0, src_out=1.5, reason="drop_silence"),
            Cut(src_in=1.5, src_out=4.9, reason="keep")]
    new, _ = apply_edits(edl9(cuts=cuts), {"trim": [{"start": 1.5, "end": 1.9}]}, apply_cuts=True)
    assert [(c.src_in, c.src_out) for c in new.kept_cuts] == [(0.0, 1.0), (1.5, 2.0), (2.4, 4.9)]


def test_a_word_mostly_inside_the_trim_leaves_the_frame_with_its_picture():
    pic = Broll(word_idx=4, duration=2.0, query="car", anim=BrollAnim.POP_IN, anchor="card")
    edl = edl9(cuts=[Cut(src_in=0.0, src_out=4.9, reason="keep")], broll=[pic])
    # Слово 4 звучит 2.0–2.4: кусок 1.95–2.35 накрывает его почти целиком.
    new, _ = apply_edits(edl, {"trim": [[1.95, 2.35]]}, apply_cuts=True)
    assert [cw.word_idx for cw in new.captions[1].words] == [3, 5]
    assert new.broll == []
    # Слово 3 (1.5–1.9) задето на 0 с — остаётся.
    assert 3 in [cw.word_idx for cw in new.captions[1].words]


def test_trimming_an_uncut_reel_cuts_only_the_span():
    cuts = [Cut(src_in=0.0, src_out=1.0, reason="keep"), Cut(src_in=1.0, src_out=1.5, reason="drop_silence"),
            Cut(src_in=1.5, src_out=4.9, reason="keep")]
    new, cut_on = apply_edits(edl9(cuts=cuts), {"trim": [[4.42, 4.5]]}, apply_cuts=False)
    assert cut_on is True
    assert [(c.src_in, c.src_out) for c in new.kept_cuts] == [(0.0, 4.42), (4.5, 4.9)]


def test_trims_and_cut_words_go_together_and_overlapping_trims_merge():
    edl = edl9(cuts=[Cut(src_in=0.0, src_out=4.9, reason="keep")])
    edits = {"scenes": {"2": {"cut": [8]}}, "trim": [[0.95, 0.99], [0.96, 1.0]]}
    new, _ = apply_edits(edl, edits, apply_cuts=True)
    assert [(c.src_in, c.src_out) for c in new.kept_cuts] == [(0.0, 0.95), (1.0, 4.0), (4.4, 4.9)]


def test_trimming_everything_is_refused():
    with pytest.raises(EditError) as err:
        apply_edits(edl9(cuts=[Cut(src_in=0.0, src_out=4.9, reason="keep")]), {"trim": [[0, 4.9]]}, apply_cuts=True)
    assert err.value.code == "edit_empty"


@pytest.mark.parametrize("trim", [[[1.0, 1.01]], [[2.0, 1.0]], "1-2", [[1, "2"]], [[True, 2]], [[1.0]],
                                  [[i, i + 0.05] for i in range(40)]])
def test_bad_trims_are_refused(trim):
    with pytest.raises(EditError):
        apply_edits(edl9(), {"trim": trim}, apply_cuts=True)


def test_a_trimmed_list_still_builds_a_plan():
    from src.core.render_plan import build_plan

    edl = edl9(cuts=[Cut(src_in=0.0, src_out=4.9, reason="keep")])
    new, cut_on = apply_edits(edl, {"trim": [[1.95, 2.35], [3.42, 3.48]]}, apply_cuts=True)
    plan = build_plan(new, "video.mp4", fps=30, width=1080, height=1920, apply_cuts=cut_on)
    assert "w4" not in " ".join(w.text for b in plan.blocks for w in b.words)


# ------------------------------------------------------------------ оформление и музыка
#
# Кирилл 11.12.2026: белый фон сцены «не убрать», музыка громкая и её не
# сделать тише после сборки.


def _with_layouts():
    from src.core.overlay_models import Scene, Visuals

    return edl9(visuals=Visuals(scenes=[
        Scene(layout="paper", word_from=0, word_to=2, heading="Лист"),
        Scene(layout="backdrop", word_from=4, word_to=6, backdrop="barbershop", asset="/x/bg.jpg"),
    ]))


def test_layouts_are_shown_on_the_reel_timeline():
    from src.core.edit import layouts_of

    got = layouts_of(_with_layouts(), apply_cuts=True)
    assert [(g["n"], g["layout"]) for g in got] == [(0, "paper"), (1, "backdrop")]
    assert got[0]["start"] == 0.0 and got[1]["start"] == pytest.approx(2.0)
    assert layouts_of(edl9(), apply_cuts=True) == []


def test_a_layout_can_be_removed_and_the_rest_stays():
    new, _ = apply_edits(_with_layouts(), {"drop_layouts": [0]}, apply_cuts=True)
    assert [sc.layout for sc in new.visuals.scenes] == ["backdrop"]
    assert changed(_with_layouts(), new)


@pytest.mark.parametrize("bad", [[5], [-1], ["0"], [True], "0"])
def test_a_layout_that_does_not_exist_is_refused(bad):
    with pytest.raises(EditError) as e:
        apply_edits(_with_layouts(), {"drop_layouts": bad}, apply_cuts=True)
    assert e.value.code == "edit_bad"


def _with_music(source="asset", gain=-20.0):
    from src.core.edl import Music

    return edl9(music=Music(source=source, track="calm.mp3" if source == "asset" else "reel", gain_db=gain))


def test_music_gets_quieter_or_louder_from_this_versions_level():
    from src.core.edit import MUSIC_STEP_LOUD, MUSIC_STEP_QUIET

    quiet, _ = apply_edits(_with_music(), {"music": "quiet"}, apply_cuts=True)
    assert quiet.music.gain_db == pytest.approx(-20.0 + MUSIC_STEP_QUIET)
    again, _ = apply_edits(quiet, {"music": "quiet"}, apply_cuts=True)
    assert again.music.gain_db == pytest.approx(-20.0 + 2 * MUSIC_STEP_QUIET)
    loud, _ = apply_edits(_with_music(source="reel", gain=0.0), {"music": "loud"}, apply_cuts=True)
    assert loud.music.gain_db == pytest.approx(MUSIC_STEP_LOUD)


def test_music_switched_off_stays_in_the_list_and_comes_back_at_its_default():
    from src.core.edit import music_of
    from src.core.edl import MUSIC_DEFAULT_DB, MUSIC_MUTE_DB

    off, _ = apply_edits(_with_music(source="reel", gain=-6.0), {"music": "off"}, apply_cuts=True)
    assert off.music is not None and off.music.gain_db == MUSIC_MUTE_DB
    assert music_of(off) == {"source": "reel", "off": True, "volume": 0}
    back, _ = apply_edits(off, {"music": "on"}, apply_cuts=True)
    assert back.music.gain_db == MUSIC_DEFAULT_DB["reel"]
    assert music_of(edl9()) is None


def test_music_edits_need_music():
    with pytest.raises(EditError):
        apply_edits(edl9(), {"music": "quiet"}, apply_cuts=True)
    with pytest.raises(EditError):
        apply_edits(_with_music(), {"music": "loudest"}, apply_cuts=True)


def test_muted_music_is_not_mixed_and_is_remembered(tmp_path):
    from src.core.edl import MUSIC_MUTE_DB, Music
    from src.core.preset import load_preset
    from src.pipeline.audio_post import resolve_music

    muted = _with_music(source="reel", gain=MUSIC_MUTE_DB)
    reel = tmp_path / "reel.m4a"
    reel.write_bytes(b"")
    assert resolve_music(muted, preset=load_preset("glass"), music_file=reel) is None
    louder = _with_music(source="reel", gain=4.0)
    import src.pipeline.audio_post as ap

    real = ap._audio_duration
    try:
        ap._audio_duration = lambda _p: 10.0
        got = resolve_music(louder, preset=load_preset("glass"), music_file=reel)
    finally:
        ap._audio_duration = real
    assert got is not None and got[1] == Music(source="reel", track="reel", gain_db=4.0, duck_db=got[1].duck_db)


# ------------------------------------------------------------------ исправленное слово расходится
#
# Кирилл 13.12.2026: «вместо C S добавил… здесь поменял, а там сверху не
# поменял» — плашка доски «Магазин CJ» осталась с ослышкой.


def _shop(**kw):
    from src.core.edl import Word
    from src.core.overlay_models import Overlay, Scene, SceneItem, Visuals

    texts = ["Магазин", "CJ", "третий", "этаж.", "Это", "CJ,", "это", "круто.", "Пока."]
    ws = [Word(idx=i, text=t, start=i * 0.5, end=i * 0.5 + 0.4) for i, t in enumerate(texts)]
    return edl9(words=ws, visuals=Visuals(
        overlays=[Overlay(kind="chip", word_idx=7, text="это круто")],
        scenes=[Scene(layout="card_top", word_from=0, word_to=3, heading="Где взяли CJ",
                      items=[SceneItem(kind="chip", word_idx=1, text="МАГАЗИН CJ"),
                             SceneItem(kind="chip", word_idx=3, text="Третий этаж")])],
    ), **kw)


def test_a_corrected_name_reaches_the_board_chips_and_the_other_scenes():
    new, _ = apply_edits(_shop(), {"scenes": {"0": {"text": "Магазин SJ третий"}}}, apply_cuts=True)
    scene = new.visuals.scenes[0]
    assert [i.text for i in scene.items] == ["МАГАЗИН SJ", "Третий этаж"]
    assert scene.heading == "Где взяли SJ"
    # То же название в другой сцене — тоже, со своим знаком после.
    assert new.words[5].text == "SJ,"


def test_a_rewritten_phrase_does_not_spread_ordinary_words():
    """«это → вот» в одной сцене — не повод менять «это» в плашках и в речи."""
    new, _ = apply_edits(_shop(), {"scenes": {"1": {"text": "Вот CJ, это"}}}, apply_cuts=True)
    assert new.visuals.overlays[0].text == "это круто"
    assert new.words[6].text == "это"


def test_a_fix_made_in_an_earlier_version_reaches_the_chips_on_the_next_build():
    """У Кирилла «SJ» уже исправлено в версии 3 — плашка исправится на следующей сборке."""
    origin = [w.model_copy() for w in _shop().words]
    fixed = _shop()
    fixed.words[1].text = "SJ"
    new, _ = apply_edits(fixed, {"scenes": {"2": {"size": "l"}}}, apply_cuts=True, origin=origin)
    assert new.visuals.scenes[0].items[0].text == "МАГАЗИН SJ"
    assert new.words[5].text == "SJ,"


def test_casing_follows_the_place_it_lands_in():
    from src.core.edit import _swap

    assert _swap("МАГАЗИН CJ", "cj", "Sj") == "МАГАЗИН SJ"
    assert _swap("магазин cj рядом", "CJ", "SJ") == "магазин SJ рядом"
    assert _swap("CJX и CJ", "CJ", "SJ") == "CJX и SJ"


def test_six_photo_series_has_ordered_contiguous_windows_and_roundtrips():
    from src.core.render_plan import build_plan

    keys = [f"photo{i}" for i in range(6)]
    new, cut_on = apply_edits(edl9(), {"scenes": {"1": {"media": {"op": "set", "keys": keys}}}}, apply_cuts=True)
    assert [b.photo_keys for b in new.broll] == [keys]
    assert scenes_of(new, apply_cuts=True)[1]["photo_keys"] == keys
    reconstructed = type(new).model_validate_json(new.model_dump_json())
    plan = build_plan(reconstructed, "video.mp4", fps=30, width=1080, height=1920, apply_cuts=cut_on)
    assert len(plan.broll) == 6
    first, last = plan.broll[0].start, plan.broll[-1].end
    assert all(b.series == (first, last) and b.start < b.end for b in plan.broll)
    assert all(a.end == b.start for a, b in zip(plan.broll, plan.broll[1:]))
    with pytest.raises(EditError):
        apply_edits(edl9(), {"scenes": {"1": {"media": {"op": "set", "keys": keys + ["extra"]}}}}, apply_cuts=True)


@pytest.mark.parametrize("source,base", [("asset", -14.0), ("reel", 0.0)])
def test_absolute_music_volume_persists_and_is_not_cumulative(source, base):
    from src.core.edl import EDL, music_gain_db, music_muted
    from src.core.edit import music_of

    original = _with_music(source=source, gain=base)
    assert music_of(original)["volume"] == 20
    quiet, _ = apply_edits(original, {"music_volume": 10}, apply_cuts=True)
    assert music_gain_db(quiet.music) == pytest.approx(base - 6.02, abs=.01)
    loud, _ = apply_edits(quiet, {"music_volume": 100}, apply_cuts=True)
    assert music_gain_db(loud.music) == pytest.approx(base + 13.98, abs=.01)
    repeated, _ = apply_edits(loud, {"music_volume": 100}, apply_cuts=True)
    assert music_gain_db(repeated.music) == music_gain_db(loud.music)
    muted, _ = apply_edits(loud, {"music_volume": 0}, apply_cuts=True)
    assert music_muted(muted.music)
    resumed, _ = apply_edits(EDL.model_validate(muted.model_dump()), {"music_volume": 20}, apply_cuts=True)
    assert not music_muted(resumed.music)
    assert music_gain_db(resumed.music) == base
    assert music_of(resumed)["volume"] == 20
    assert original.music.volume is None


@pytest.mark.parametrize("invalid", [-1, 101, True, "20", 20.5, None])
def test_music_volume_input_is_strict(invalid):
    with pytest.raises(EditError):
        apply_edits(_with_music(), {"music_volume": invalid}, apply_cuts=True)
