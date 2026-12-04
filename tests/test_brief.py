"""Замысел режиссёра: тема и главные предметы ролика ведут акценты.

Режиссёр (`direct`) первым делом называет, о чём ролик; замысел ложится в лист
и текстом доезжает до графики и вставок — стикер и картинка ставятся на главный
предмет, а не на первое попавшееся существительное.
"""

from __future__ import annotations

from src.core.edl import EDL, Brief, Focus, Word
from src.llm import jsonshape
from src.llm.client import load_prompt, render
from src.llm.schemas import DIRECT_SCHEMA
from src.pipeline.director import brief_from_plan, edl_from_plan
from src.pipeline.visuals import brief_text, prompt_variables

TEXT = "Я купил машину за три миллиона и она сломалась".split()


def words() -> list[Word]:
    return [Word(idx=i, text=t, start=i * 0.4, end=i * 0.4 + 0.3) for i, t in enumerate(TEXT)]


def plan(**extra) -> dict:
    return {
        "hook_end_word": 2,
        "drop_words": [],
        "blocks": [
            {"words": [0, 1, 2], "register": "poster", "accent_word": 2, "accent": "accent",
             "position": "auto", "follow_face": False},
            {"words": [3, 4, 5], "register": "poster", "accent_word": 5, "accent": "accent",
             "position": "auto", "follow_face": False},
            {"words": [6, 7, 8], "register": "poster", "accent_word": 8, "accent": "shout",
             "position": "auto", "follow_face": False},
        ],
    } | extra


BRIEF = {"topic": "Купил машину за три миллиона, и она сломалась",
         "focus": [{"name": "машина", "words": [2]}, {"name": "цена", "words": [4, 5]}]}


def test_the_brief_travels_from_the_answer_into_the_sheet():
    assert not jsonshape.check(plan(brief=BRIEF), DIRECT_SCHEMA)
    edl = edl_from_plan(words(), 4.0, plan(brief=BRIEF))
    assert edl.brief == Brief(
        topic=BRIEF["topic"],
        focus=[Focus(name="машина", words=[2]), Focus(name="цена", words=[4, 5])],
    )
    # Лист с замыслом переживает сохранение: перерендер читает его из базы.
    assert EDL.model_validate_json(edl.model_dump_json()).brief == edl.brief


def test_an_answer_without_a_brief_is_still_a_sheet():
    assert not jsonshape.check(plan(), DIRECT_SCHEMA)
    assert edl_from_plan(words(), 4.0, plan()).brief is None
    # Лист, сохранённый до появления поля, читается как раньше.
    old = edl_from_plan(words(), 4.0, plan()).model_dump()
    old.pop("brief")
    assert EDL.model_validate(old).brief is None


def test_a_crooked_brief_is_trimmed_not_fatal():
    known = set(range(len(TEXT)))
    got = brief_from_plan(
        {"topic": "  о   машине " + "х" * 500,
         "focus": [{"name": "машина", "words": [2, 2, 99, True, "3"]}, {"name": " "}, "мусор",
                   {"name": "а", "words": []}, {"name": "б"}, {"name": "в"}]},
        known,
    )
    assert got is not None and len(got.topic) <= 200 and got.topic.startswith("о машине")
    assert got.focus[0] == Focus(name="машина", words=[2])
    assert [f.name for f in got.focus] == ["машина", "а", "б"]  # не больше трёх
    assert brief_from_plan("машина", known) is None
    assert brief_from_plan({"topic": "", "focus": []}, known) is None


def test_graphics_and_broll_are_told_the_brief():
    edl = edl_from_plan(words(), 4.0, plan(brief=BRIEF))
    text = brief_text(edl)
    assert "Купил машину" in text and "1. машина (слова: 2)" in text and "2. цена (слова: 4, 5)" in text
    variables = prompt_variables(edl)
    user = render(load_prompt("plan_visuals").user, variables)
    assert "1. машина (слова: 2)" in user

    bare = edl_from_plan(words(), 4.0, plan())
    assert brief_text(bare).startswith("нет")


def test_every_prompt_speaks_of_the_brief():
    for name in ("direct", "plan_visuals", "plan_broll"):
        prompt = load_prompt(name)
        assert "амысел" in prompt.system, name
    for name in ("plan_visuals", "plan_broll"):
        assert "{{brief}}" in load_prompt(name).user, name
