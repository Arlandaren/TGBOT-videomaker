"""Запинки: куски, которые режиссёр назвал сбивчивыми, режутся с мерой."""

from __future__ import annotations

from src.core.config import Settings
from src.core.edl import Word, validate_edl
from src.llm.schemas import DIRECT_SCHEMA
from src.pipeline import director
from src.pipeline.director import edl_from_plan, stumble_cap, stumble_indices, words_table


def cfg(**kw) -> Settings:
    return Settings(_env_file=None, bot_token="x", **kw)


def talk(n: int = 40, step: float = 0.5) -> list[Word]:
    return [Word(idx=i, text=f"слово{i}", start=i * step, end=i * step + 0.4) for i in range(n)]


def plan(words, stumbles, size: int = 3) -> dict:
    cut = {i for s in stumbles for i in range(s["from"], s["to"] + 1)}
    kept = [w.idx for w in words if w.idx not in cut]
    blocks = [
        {"words": kept[k : k + size], "register": "poster", "accent_word": kept[k],
         "accent": "accent", "position": "auto", "follow_face": False}
        for k in range(0, len(kept), size)
    ]
    return {"hook_end_word": 2, "drop_words": [], "stumbles": stumbles, "blocks": blocks}


def test_a_named_stumble_leaves_the_reel_and_the_captions():
    words = talk()
    edl = edl_from_plan(words, 20.0, plan(words, [{"from": 10, "to": 12}]), cfg=cfg())
    assert validate_edl(edl) == []
    shown = {cw.word_idx for b in edl.captions for cw in b.words}
    assert shown == set(range(40)) - {10, 11, 12}
    kept = [c for c in edl.cuts if c.kept]
    for idx in (10, 11, 12):
        assert not any(c.src_in <= words[idx].mid <= c.src_out for c in kept)
    assert all(any(c.src_in <= w.mid <= c.src_out for c in kept) for w in words if w.idx in shown)


def test_a_refused_stumble_keeps_its_words_and_their_captions():
    words = talk()
    # Двенадцать слов — это мысль, а не запинка.
    edl = edl_from_plan(words, 20.0, plan(words, [{"from": 10, "to": 21}]), cfg=cfg())
    assert validate_edl(edl) == []
    assert {cw.word_idx for b in edl.captions for cw in b.words} == set(range(40))


def test_the_measure_of_stumbles():
    words = talk(120)  # 60 с речи
    take = lambda raw, **kw: stumble_indices(words, raw, 60.0, cfg=cfg(), **kw)  # noqa: E731
    assert take([{"from": 10, "to": 11}]) == {10, 11}
    assert take(None) == set() and take([{"from": 11, "to": 10}, {"from": 500, "to": 501}, 7]) == set()
    # Конец хука не режется.
    assert take([{"from": 10, "to": 11}], protect=[11]) == set()
    # Вплотную к предыдущему вырезу — рвано: второй отклонён.
    assert take([{"from": 10, "to": 11}, {"from": 13, "to": 14}]) == {10, 11}
    assert take([{"from": 10, "to": 11}, {"from": 16, "to": 17}]) == {10, 11, 16, 17}
    # Потолок числа: один вырез на шесть секунд ролика, не больше восьми.
    assert stumble_cap(60.0, cfg()) == 8 and stumble_cap(10.0, cfg()) == 2
    many = [{"from": i, "to": i} for i in range(5, 115, 6)]
    assert len(take(many)) == 8
    # Доля: не больше пятой части речи.
    short = talk(20)  # 10 с речи → 2 с на вырезы
    got = stumble_indices(short, [{"from": 4, "to": 9}, {"from": 14, "to": 15}], 10.0, cfg=cfg())
    assert got == {14, 15}
    # Выключатель сервера.
    assert stumble_indices(words, [{"from": 10, "to": 11}], 60.0, cfg=cfg(cut_stumbles=False)) == set()


def test_unclear_words_are_marked_only_for_the_director():
    words = talk(4)
    words[2] = words[2].model_copy(update={"prob": 0.2})
    assert "невнятно" not in words_table(words)
    marked = words_table(words, unclear=director.UNCLEAR_PROB).splitlines()
    assert "‹невнятно›" in marked[2] and "‹невнятно›" not in marked[1]


def test_the_schema_and_the_prompt_know_about_stumbles():
    from src.llm.client import load_prompt

    assert "stumbles" in DIRECT_SCHEMA["properties"]
    assert "stumbles" not in DIRECT_SCHEMA["required"]
    text = str(load_prompt("direct"))
    assert "{{max_stumbles}}" in text and "stumbles" in text
