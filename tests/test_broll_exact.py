"""Названный предмет во вставке: «та самая модель», а не похожая.

Просьба владельца 09.12.2026: «если человек описывает машину, то на экране
появляется та самая модель машины, о которой говорит». Модель плана помечает
такую вставку `exact`, картинка заказывается своим промптом (без запрета
эмблемы) и в своём качестве, а сам план спрашивается у старшей модели GPT.

Ни один тест не ходит в сеть: провод подменён, ключ фальшивый.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest

from src.core.config import Settings
from src.core.edl import EDL, Broll, BrollAnim, Cut, Word
from src.llm.client import LLMBadOutput, LLMClient, load_prompt
from src.llm.openai_provider import OpenAIProvider
from src.llm.schemas import BROLL_SCHEMA
from src.pipeline import broll
from tests.test_visuals_wiring import chat, wired

pytestmark = pytest.mark.anyio


def cfg(**kw: Any) -> Settings:
    base = dict(
        bot_token="x", llm_provider="openai", openai_api_key="sk-test",
        image_provider="openai", work_dir="work",
    )
    return Settings(_env_file=None, **{**base, **kw})


def car(exact: bool = True, anchor: str = "card") -> Broll:
    return Broll(
        word_idx=3, duration=2.0, query="Geely Coolray", exact=exact, anim=BrollAnim.POP_IN,
        anchor=anchor, prompt="a 2023 Geely Coolray compact crossover in red, front three-quarter view",
    )


def talk(count: int = 12) -> EDL:
    words = [Word(idx=i, text=f"сл{i}", start=i * 2.0, end=i * 2.0 + 1.0) for i in range(count)]
    return EDL(
        source_duration=count * 2.0, words=words,
        cuts=[Cut(src_in=0.0, src_out=count * 2.0, reason="keep")], captions=[], preset="glass",
    )


# ------------------------------------------------------------------ лист и план


def test_the_mark_travels_from_the_answer_to_the_sheet():
    raw = {"word_idx": 3, "query": "Geely Coolray", "anim": "pop_in", "prompt": "a Geely Coolray"}
    named, plain, sloppy = broll.sanitize_items(talk(40), [
        {**raw, "exact": True},
        {**raw, "word_idx": 12, "exact": False},
        {**raw, "word_idx": 24, "exact": "yes"},  # не булево — значит, не названо
    ])
    assert named.exact is True and plain.exact is False and sloppy.exact is False


def test_a_sheet_saved_before_the_field_still_loads():
    old = car().model_dump()
    del old["exact"]
    assert Broll.model_validate(old).exact is False


def test_the_schema_and_the_prompt_ask_for_the_very_model():
    item = BROLL_SCHEMA["properties"]["items"]["items"]
    assert item["properties"]["exact"]["type"] == "boolean"
    assert "exact" in item["required"], "строгая схема OpenAI требует все поля"
    system = load_prompt("plan_broll").system
    assert "Названный предмет — тот самый" in system and "`exact: true`" in system
    assert "Geely Coolray" in system
    assert "Людей по имени так не рисуем" in system


# ------------------------------------------------------------------ заказ картинки


def test_a_named_thing_is_ordered_as_itself_and_keeps_its_badge():
    prompt = broll.build_image_prompt(car().prompt, None, exact=True)
    assert prompt.startswith("a 2023 Geely Coolray compact crossover")
    assert broll.EXACT_HINT in prompt and prompt.endswith(broll.EXACT_SUFFIX)
    for ban in ("no logo", "no brand name", "unbranded"):
        assert ban not in prompt, "запрет эмблемы делает из Coolray безымянный кроссовер"
    assert "no added text" in prompt and "blank number plates" in prompt


def test_an_ordinary_insert_is_ordered_exactly_as_before():
    prompt = broll.build_image_prompt("a vintage film camera", None)
    assert prompt.endswith(broll.NO_TEXT_SUFFIX) and broll.EXACT_HINT not in prompt


def test_the_fix_from_the_check_stays_in_a_named_retry():
    prompt = broll.build_image_prompt("a Geely Coolray", None, fix="show the whole car", exact=True)
    assert "show the whole car" in prompt and prompt.index(broll.EXACT_HINT) < prompt.index("show the")


def test_a_named_picture_gets_its_own_quality_and_its_own_place_in_the_cache():
    settings = cfg()
    assert broll.image_quality(car(), settings) == "high"
    assert broll.image_quality(car(exact=False), settings) == settings.openai_image_quality == "medium"
    assert broll.image_quality(car(), cfg(broll_exact_quality="")) == "medium"
    # Обычная вставка ключ не сдвигает: нарисованное раньше не оплачивается заново.
    assert broll._exact_tag(car(exact=False), settings) == ""
    assert broll._exact_tag(car(), settings) == "|exact:high"
    assert broll._exact_tag(car(), cfg(broll_exact_quality="")) == "|exact:medium"


def _noisy_cutout() -> bytes:
    """Вырезка весом больше килобайта: меньшую кеш считает битым файлом."""
    import io
    import random

    from PIL import Image

    rnd = random.Random(7)
    im = Image.new("RGBA", (200, 300), (0, 0, 0, 0))
    im.putdata([
        (rnd.randrange(256), rnd.randrange(256), rnd.randrange(256), 255)
        if 50 <= i % 200 < 150 and 50 <= i // 200 < 250 else (0, 0, 0, 0)
        for i in range(200 * 300)
    ])
    out = io.BytesIO()
    im.save(out, format="PNG")
    return out.getvalue()


def _image_wire(seen: list[dict]) -> httpx.AsyncClient:
    picture = base64.b64encode(_noisy_cutout()).decode()

    def wire(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"data": [{"b64_json": picture}]})

    return httpx.AsyncClient(transport=httpx.MockTransport(wire))


@pytest.mark.parametrize("exact", [True, False])
async def test_the_cutout_of_a_named_thing_is_asked_in_its_own_words(tmp_path, exact):
    seen: list[dict] = []
    async with _image_wire(seen) as client:
        got = await broll.fetch_glass(client, car(exact=exact), tmp_path, cfg())
    assert got is not None and len(seen) == 1
    body = seen[0]
    assert body["prompt"].startswith("a 2023 Geely Coolray compact crossover")
    assert body["background"] == "transparent"
    if exact:
        assert "exactly this real one" in body["prompt"] and "no logo" not in body["prompt"]
        assert body["quality"] == "high"
    else:
        assert "no logo" in body["prompt"] and body["quality"] == "medium"


async def test_named_and_ordinary_cutouts_do_not_share_a_cache_file(tmp_path):
    seen: list[dict] = []
    async with _image_wire(seen) as client:
        a = await broll.fetch_glass(client, car(exact=True), tmp_path, cfg())
        b = await broll.fetch_glass(client, car(exact=False), tmp_path, cfg())
        again = await broll.fetch_glass(client, car(exact=True), tmp_path, cfg())
    assert a.path != b.path and again.path == a.path
    assert len(seen) == 2, "вторая просьба той же картинки берётся из кеша"


async def test_a_named_card_photo_is_ordered_in_high_quality(tmp_path):
    """Не вырезка, а обычное фото (стекло выключено): тот же промпт и то же качество."""
    seen: list[dict] = []
    settings = cfg(broll_glass_cards=False, broll_verify=False)
    async with _image_wire(seen) as client:
        got = await broll.fetch_asset(client, car(), tmp_path, settings)
    assert got is not None
    assert seen[0]["quality"] == "high" and broll.EXACT_HINT in seen[0]["prompt"]


# ------------------------------------------------------------------ приёмка


class Checker:
    """Подставная приёмка: запоминает, что ей передали."""

    ready = True

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def complete(self, name, variables, schema, tier, **kw):
        self.calls.append({"name": name, **variables})

        class R:
            data = {"shows_subject": True, "has_text": False, "fix": None}

        return R()


async def test_the_check_is_told_that_the_thing_is_named():
    checker = Checker()
    await broll.check_image(checker, b"x", prompt="a Geely Coolray", subject="Geely Coolray", exact=True)
    await broll.check_image(checker, b"x", prompt="a camera", subject="camera")
    assert checker.calls[0]["exact"].startswith("да") and checker.calls[1]["exact"] == "нет"
    prompt = load_prompt("check_image")
    assert "{{exact}}" in prompt.user
    assert "заводская" in prompt.system and "эмблема" in prompt.system


# ------------------------------------------------------------------ кто планирует


def test_the_plan_goes_to_the_senior_gpt_only_when_the_job_is_on_openai():
    settings = cfg()
    job = LLMClient(api_key="sk-test", cfg=settings)
    senior, effort = broll.planner_llm(job, settings)
    assert senior is not job and effort == "medium"
    assert isinstance(senior._provider, OpenAIProvider) and senior._provider.thinking is True
    assert senior.cfg.model_for_tier("vision") == "gpt-6.2-sol"
    assert job.cfg.model_for_tier("vision") == "gpt-6.1-terra", "клиент задания не тронут"

    # Выключатель, чужой провайдер и подставной клиент — всё остаётся как было.
    assert broll.planner_llm(job, cfg(broll_model="")) == (job, None)
    assert broll.planner_llm(job, cfg(openai_api_key="")) == (job, None)
    on_fal = cfg(llm_provider="fal", fal_api_key="k")
    other = LLMClient(api_key="k", cfg=on_fal)
    assert broll.planner_llm(other, on_fal) == (other, None)
    stub = Checker()
    assert broll.planner_llm(stub, settings) == (stub, None)


def test_the_senior_model_can_be_told_not_to_think():
    settings = cfg(broll_effort="none")
    senior, effort = broll.planner_llm(LLMClient(api_key="sk-test", cfg=settings), settings)
    assert effort is None and senior._provider.thinking is False


def _plan_answer() -> dict:
    return {
        "burned_captions": False,
        "style": {"palette": "warm amber", "light": "soft key", "mood": "fine grain"},
        "items": [{
            "word_idx": 3, "duration": 2.0, "query": "Geely Coolray", "exact": True,
            "prompt": "a 2023 Geely Coolray compact crossover, front three-quarter view",
            "anim": "pop_in", "anchor": "fullscreen",
        }],
    }


async def test_the_request_names_the_senior_model_and_asks_it_to_think(tmp_path, monkeypatch):
    settings = cfg()
    job = LLMClient(api_key="sk-test", cfg=settings)
    senior, _ = broll.planner_llm(job, settings)
    seen = wired(senior, chat(_plan_answer()))
    monkeypatch.setattr(broll, "planner_llm", lambda llm, c: (senior, "medium"))
    monkeypatch.setattr(broll, "extract_frames", lambda *a, **kw: [])

    plan = await broll.plan_broll(talk(), tmp_path / "v.mp4", tmp_path, llm=job, cfg=settings)
    await senior.aclose()

    body = json.loads(seen[0].content)
    assert body["model"] == "gpt-6.2-sol" and body["reasoning_effort"] == "medium"
    assert [i.query for i in plan.items] == ["Geely Coolray"] and plan.items[0].exact is True
    assert [u.model for u in job.usages] == ["gpt-6.2-sol"], "расход виден в счёте задания"


async def test_when_the_senior_model_fails_the_usual_one_is_asked(tmp_path, monkeypatch):
    """Старшая модель — улучшение, а не условие: без неё вставки не пропадают."""

    class Broken:
        usages: list = []

        async def complete(self, *a, **kw):
            raise LLMBadOutput("plan_broll: форма ответа не по схеме")

    class Usual(Checker):
        usages: list = []

        async def complete(self, name, variables, schema, tier, **kw):
            assert "effort" not in kw

            class R:
                data = _plan_answer()

            return R()

    monkeypatch.setattr(broll, "planner_llm", lambda llm, c: (Broken(), "medium"))
    monkeypatch.setattr(broll, "extract_frames", lambda *a, **kw: [])
    plan = await broll.plan_broll(talk(), tmp_path / "v.mp4", tmp_path, llm=Usual(), cfg=cfg())
    assert [i.query for i in plan.items] == ["Geely Coolray"]
