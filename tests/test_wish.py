"""Ролик по описанию: ответ модели → настройки (`core/wish.py`) и сам вызов.

Модель здесь — двойник: платных вызовов тесты не делают. Проверяется, что из её
ответа принимается только выполнимое, а всё остальное человеку названо.
"""

from __future__ import annotations

import pytest

from src.core.config import Settings
from src.core.options import ACCENTS, JobOptions
from src.core.preset import available
from src.core.wish import SWITCHES, Understood, settle, summary, wish_schema
from src.llm.client import LLMBadOutput, load_prompt, render
from src.pipeline.wish import understand

LIVE = list(SWITCHES)


def answer(**kw):
    raw = {"switches": {name: "keep" for name in SWITCHES}, "preset": "", "accent": "", "note": "", "unsupported": []}
    raw["switches"].update(kw.pop("switches", {}))
    raw.update(kw)
    return raw


def settled(raw, current=None, preset="spotlight", switches=LIVE):
    return settle(raw, current=current or JobOptions(), preset=preset, presets=available(), switches=switches)


def test_every_switch_of_the_model_is_a_real_option():
    fields = JobOptions.model_fields
    assert all(name in fields and fields[name].annotation is bool for name in SWITCHES)


def test_only_real_changes_are_taken():
    got = settled(answer(switches={"music": "on", "broll": "off", "captions": "on"}))
    # Субтитры и так включены — это не перемена.
    assert got.switches == {"music": True, "broll": False}
    options = got.options(JobOptions())
    assert options.music is True and options.broll is False and options.captions is True


def test_theme_and_colour_must_exist_and_differ():
    got = settled(answer(preset="glass", accent="amber"))
    assert got.preset == "glass" and got.accent == "amber"
    same = settled(answer(preset="spotlight", accent="theme"))
    assert same.preset is None and same.accent is None
    junk = settled(answer(preset="нет такой", accent="black"))
    assert junk.preset is None and junk.accent is None


def test_the_note_goes_to_the_director_through_the_options():
    got = settled(answer(note="  Начни с цены,\n акцент на гарантии  "))
    assert got.note == "Начни с цены, акцент на гарантии"
    assert got.options(JobOptions()).wish == got.note
    # Длинное пожелание обрезается, а не роняет задачу.
    assert len(JobOptions(wish="я " * 400).wish) <= 300


def test_a_switch_the_server_does_not_have_is_named_not_dropped():
    got = settled(answer(switches={"music": "on", "smooth": "off"}), switches=["cut", "captions"])
    assert got.switches == {} and got.dead == ["music"]
    # Выключить то, чего и так нет, — не отказ.
    assert got.refused("ru") == ["Фоновая музыка"]


def test_what_the_bot_cannot_do_is_passed_to_the_person():
    got = settled(answer(unsupported=["поменять голос", "поменять голос", "", "размыть фон"]))
    assert got.unsupported == ["поменять голос", "размыть фон"]
    assert not got.empty


@pytest.mark.parametrize("raw", [None, [], "да", {"switches": []}, {"switches": {"cut": 1}, "preset": 5, "unsupported": "x"}])
def test_garbage_from_the_model_changes_nothing(raw):
    assert settled(raw).empty


def test_the_summary_names_every_change_in_the_persons_language():
    got = settled(answer(switches={"music": "on", "cut": "off"}, preset="glass", accent="amber", note="Начни с цены"))
    assert summary(got, "ru") == [
        "стиль субтитров — «Крупные субтитры»", "цвет выделения — Янтарь",
        "паузы не вырезаю", "фоновая музыка", "режиссёру: Начни с цены",
    ]
    assert summary(got, "en")[2:4] == ["not cutting pauses", "background music"]
    assert summary(Understood(), "ru") == []


def test_every_switch_has_its_phrases():
    from src.core.i18n import TEXTS

    for name in SWITCHES:
        for key in (f"wish.sw.{name}", f"wish.{name}.on", f"wish.{name}.off"):
            assert set(TEXTS[key]) == {"ru", "en"}, key


def test_the_schema_lists_the_real_themes_and_colours():
    schema = wish_schema(available())
    assert schema["properties"]["preset"]["enum"] == ["", *available()]
    assert schema["properties"]["accent"]["enum"] == ["", *ACCENTS]
    assert schema["properties"]["switches"]["required"] == list(SWITCHES)


class FakeLLM:
    ready = True

    def __init__(self, data=None, error=None):
        self.data, self.error, self.calls = data, error, []

    async def complete(self, name, variables, schema, tier, **kw):
        self.calls.append((name, variables, schema, tier))
        if self.error:
            raise self.error
        from types import SimpleNamespace

        return SimpleNamespace(data=self.data, usage=SimpleNamespace(cost_usd=0.0))


def ask(llm, text="без музыки и картинок, текст жёлтый"):
    return understand(text, llm=llm, current=JobOptions(music=True), preset="spotlight",
                      presets=available(), switches=LIVE, cfg=Settings(_env_file=None))


async def test_the_model_is_asked_once_on_the_cheap_tier_and_its_prompt_renders():
    llm = FakeLLM(answer(switches={"music": "off", "broll": "off"}, accent="amber"))
    got = await ask(llm)
    assert got.switches == {"music": False, "broll": False} and got.accent == "amber"
    (name, variables, schema, tier), = llm.calls
    assert name == "understand_wish" and tier == "cheap"
    prompt = load_prompt(name)
    text = render(prompt.user, variables)
    assert "music: on" in text and "без музыки и картинок" in text and "amber: Янтарь" in text
    assert "spotlight: " in text


async def test_no_model_or_a_bad_answer_means_no_guess():
    assert await ask(None) is None
    assert await ask(FakeLLM(error=LLMBadOutput("не по схеме"))) is None
    blank = FakeLLM(answer())
    assert await ask(blank, text="   ") is None and blank.calls == []


async def test_a_long_description_is_cut_before_it_is_paid_for():
    llm = FakeLLM(answer())
    await ask(llm, text="очень " * 400)
    assert len(llm.calls[0][1]["text"]) <= 500


def test_the_director_prompt_takes_the_wish():
    assert "{{wish}}" in load_prompt("direct").user


# ------------------------------------------------------------------ подпись к видео в чате


def chat_user(**settings):
    from types import SimpleNamespace

    return SimpleNamespace(settings=settings, preset="spotlight")


async def test_a_caption_under_the_video_changes_only_this_reel(monkeypatch):
    from src.bot.handlers import video
    from src.pipeline import wish as mod

    seen = []

    async def fake(text, **kw):
        seen.append((text, kw["current"].music, kw["preset"]))
        return Understood(switches={"music": False}, preset="glass", note="Начни с цены", unsupported=["поменять голос"])

    monkeypatch.setattr(mod, "understand", fake)
    user = chat_user(music=True)
    options, preset, got = await video.caption_wish("без музыки, начни с цены", user)
    assert seen == [("без музыки, начни с цены", True, "spotlight")]
    assert options.music is False and options.wish == "Начни с цены" and preset == "glass"
    assert user.settings == {"music": True} and user.preset == "spotlight", "профиль не тронут"
    assert video.wish_reply(got, "ru") == (
        "Понял так: стиль субтитров — «Крупные субтитры», без музыки, режиссёру: Начни с цены.\n"
        "Этого пока не умею: поменять голос."
    )


async def test_no_caption_or_no_answer_leaves_the_usual_settings(monkeypatch):
    from src.bot.handlers import video
    from src.pipeline import wish as mod

    calls = []

    async def silent(text, **kw):
        calls.append(text)
        return None

    monkeypatch.setattr(mod, "understand", silent)
    for caption in (None, "", "   "):
        options, preset, got = await video.caption_wish(caption, chat_user(music=True))
        assert got is None and options.music is True and preset == "spotlight"
    assert calls == [], "без подписи модель не спрашиваем"
    options, _, got = await video.caption_wish("ярко", chat_user())
    assert got is None and options == JobOptions() and calls == ["ярко"]

    async def broken(text, **kw):
        raise RuntimeError("сеть")

    monkeypatch.setattr(mod, "understand", broken)
    assert (await video.caption_wish("ярко", chat_user()))[2] is None
