"""Шаблоны монтажа (`core/looks.py`): набор настроек, вид картинок, подача."""

from __future__ import annotations

import pytest

from src.core import looks
from src.core.config import Settings
from src.core.options import ACCENTS, JobOptions, job_settings
from src.core.preset import available, load_preset
from src.pipeline import visuals


def cfg(**kw) -> Settings:
    return Settings(_env_file=None, bot_token="x", **kw)


def test_there_are_a_handful_of_templates_and_they_do_not_look_alike():
    assert 3 <= len(looks.LOOKS) <= 5
    for field in ("preset", "accent", "picture", "note"):
        values = [getattr(look, field) for look in looks.LOOKS.values()]
        assert len(set(values)) == len(values), f"{field} повторяется: {values}"
    fonts = {load_preset(look.preset).font.family for look in looks.LOOKS.values()}
    assert len(fonts) >= 4, "шрифты субтитров обязаны различаться"


@pytest.mark.parametrize("key", list(looks.LOOKS))
def test_a_template_points_only_at_things_that_exist(key):
    look = looks.LOOKS[key]
    assert look.preset in available()
    assert look.accent in ACCENTS
    fields = JobOptions.model_fields
    for name, value in look.switches.items():
        assert name in fields and isinstance(value, bool), name
    assert set(look.title) == set(look.blurb) == {"ru", "en"}
    assert len(look.picture) <= 120, "вид картинок идёт в памятку промпта — она короткая"
    assert len(looks.brief(key, "x" * 300)) > 300


def test_the_job_keeps_only_a_known_template_key():
    assert JobOptions.model_validate({"look": "neon"}).look == "neon"
    assert JobOptions.model_validate({"look": "нет такого"}).look == ""
    assert JobOptions.model_validate({"look": 7}).look == ""
    assert JobOptions().look == ""


def test_the_template_sets_the_look_of_pictures_and_nothing_else_on_the_server():
    base = cfg()
    assert job_settings(base, JobOptions()) is base
    neon = job_settings(base, JobOptions(look="neon"))
    assert neon.image_look == looks.LOOKS["neon"].picture
    assert neon.visuals_enabled == base.visuals_enabled
    # «Минимал» картинок не рисует — и вида у них нет.
    assert job_settings(base, JobOptions(look="clean")).image_look == ""


def test_the_director_hears_the_template_and_the_person():
    assert looks.brief("", "начни с цены") == "начни с цены"
    both = looks.brief("expert", "начни с цены")
    assert both.startswith(looks.LOOKS["expert"].note) and both.endswith("начни с цены")

def test_manual_mode_still_gets_a_brief():
    # «Вручную»: ни шаблона, ни описания — режиссёр не остаётся без установки.
    assert looks.brief("") == looks.MANUAL_NOTE
    assert looks.brief("нет такого", "  ") == looks.MANUAL_NOTE
    # Слова человека и шаблон её заменяют, а не дополняют.
    assert looks.MANUAL_NOTE not in looks.brief("", "спокойно")
    assert looks.MANUAL_NOTE not in looks.brief("clean")


def test_the_backdrop_is_drawn_in_the_look_and_cached_apart():
    plain, neon = cfg(), cfg(image_look=looks.LOOKS["neon"].picture)
    subject = "modern barbershop interior"
    assert "neon" in visuals.backdrop_prompt(subject, neon)
    assert visuals.backdrop_prompt(subject, plain) == visuals.BACKDROP_IMAGE_PROMPT.format(
        subject=subject
    )
    assert visuals.backdrop_cache_path(subject, plain) != visuals.backdrop_cache_path(subject, neon)


def test_the_app_gets_cards_it_can_apply():
    cards = looks.views("ru", presets=available(), switches=["broll", "visuals", "music"])
    assert [c["key"] for c in cards] == list(looks.LOOKS)
    for card in cards:
        assert set(card["switches"]) <= {"broll", "visuals", "music"}
        assert card["title"] and card["blurb"] and len(card["swatch"]) == 2
    # Нет темы на сервере — нет и шаблона.
    assert looks.views("en", presets=["spotlight"], switches=[])[0]["title"] == "Dynamic"
    assert len(looks.views("en", presets=["spotlight"], switches=[])) == 1
