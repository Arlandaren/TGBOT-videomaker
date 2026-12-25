"""Synthetic tests of bounded original editorial graphics; no real paid calls."""
from __future__ import annotations

import json
import subprocess

import pytest
from pydantic import ValidationError

from src.core.config import Settings
from src.core.edl import Cut, Word
from src.core.editorial import EditorialScene
from src.llm.client import LLMClient, Usage
from src.llm.providers import ProviderError, ProviderResult
from src.pipeline.editorial import EditorialBudget, plan_editorial, review_editorial, _sample_frames
from tests.conftest import FakeProvider
from tests.test_edl import base_edl


def cfg(**kw):
    return Settings(_env_file=None, **({
        "editorial_enabled": True, "editorial_qa_enabled": True,
        "editorial_max_seconds": 60, "editorial_max_cost_usd": .08,
        "llm_provider": "openai", "openai_api_key": "fake-not-real", "llm_max_retries": 3,
    } | kw))


def sheet(text="Наш подход проверен. Команда делает проекты. Итог готов сегодня."):
    words = [Word(idx=i, text=w, start=i*.85, end=i*.85+.7) for i,w in enumerate(text.split())]
    return base_edl(words=words, source_duration=words[-1].end+.6)


def answer(data):
    return ProviderResult(text=json.dumps(data, ensure_ascii=False), input_tokens=100,
                          output_tokens=40, billed_usd=.0001)


def fake(model_cfg, *script, images=True):
    p = FakeProvider(list(script), supports_images=images)
    return LLMClient(cfg=model_cfg, provider=p), p


def span(a, b):
    return {"start_word": a, "end_word": b}


def choice(a,b, *, h=None, subtitle=None, items=None, template="hero"):
    return {**span(a,b), "template": template,
            "headline": h or span(a,b), "subtitle": subtitle, "items": items or [],
            "accent": "rose", "placement": "top"}


@pytest.mark.parametrize("bad", ["<b>text</b>", "https://example.com", "www.test.com",
                                 "data {code}", "user@example.com", "fake\u200bmessage"])
def test_editorial_rejects_unsafe_text(bad):
    with pytest.raises(ValidationError):
        EditorialScene(start=0,end=2,template="hero",headline=bad)


@pytest.mark.asyncio
async def test_fallback_original_text_disabled_and_bounds():
    edl = sheet()
    budget = EditorialBudget()
    scenes = await plan_editorial(edl, llm=None, cfg=cfg(), apply_cuts=True, budget=budget)
    assert scenes and len(scenes) <= 3
    exact = " ".join(w.text for w in edl.words)
    assert all(s.headline in exact and not s.behind and 1.8 <= s.end-s.start <= 5.5
               and s.end <= edl.out_duration for s in scenes)
    assert all(b.start >= a.end+.349 for a,b in zip(scenes,scenes[1:]))
    assert await plan_editorial(edl, llm=None, cfg=cfg(editorial_enabled=False),
                                apply_cuts=True, budget=EditorialBudget()) == []
    no = sheet("ээ")
    assert await plan_editorial(no, llm=None,cfg=cfg(),apply_cuts=True,budget=EditorialBudget()) == []


@pytest.mark.asyncio
async def test_model_anchors_exact_text_and_removed_words_rejected():
    edl = sheet()
    edl.cuts = [Cut(src_in=0,src_out=2.5,reason="keep"),
                Cut(src_in=4.2,src_out=edl.source_duration,reason="keep")]
    settings = cfg()
    # First choice crosses deleted indices, second has retained evidence and
    # appears at the mapped rendered time, not model or source seconds.
    llm,p = fake(settings,answer({"scenes":[choice(2,5),choice(5,8,h=span(6,8))]}))
    budget = EditorialBudget()
    scenes = await plan_editorial(edl,llm=llm,cfg=settings,apply_cuts=True,budget=budget)
    assert len(p.calls) == 1 and budget.calls["planning"] == 1
    assert len(scenes) == 1
    assert scenes[0].headline == "Итог готов сегодня."
    assert scenes[0].start < edl.words[5].start
    assert len(llm.usages) == 1 and budget.actual_usd == pytest.approx(.0001)


@pytest.mark.asyncio
async def test_chart_cannot_invent_numbers_and_invalid_model_falls_back():
    settings=cfg()
    edl=sheet("Первый был 20. Второй был 40.")
    model = choice(0,5,h=span(0,2),items=[span(0,2),span(3,5)],template="chart")
    llm,p=fake(settings,answer({"scenes":[model]}))
    scenes=await plan_editorial(edl,llm=llm,cfg=settings,apply_cuts=True,budget=EditorialBudget())
    assert scenes[0].items == ["Первый был 20.","Второй был 40."]
    assert scenes[0].template == "chart"
    model["items"]=[span(0,1),span(3,4)]
    llm,p=fake(settings,answer({"scenes":[model]}))
    scenes=await plan_editorial(edl,llm=llm,cfg=settings,apply_cuts=True,budget=EditorialBudget())
    assert scenes[0].template == "cards"
    llm,p=fake(settings,answer({"scenes":[model | {"headline": "выдумка"}]}))
    scenes=await plan_editorial(edl,llm=llm,cfg=settings,apply_cuts=True,budget=EditorialBudget())
    assert all(s.headline != "выдумка" for s in scenes)


@pytest.mark.asyncio
async def test_paid_optional_call_is_one_attempt_even_retryable_failure():
    settings=cfg()
    llm,p=fake(settings,ProviderError("synthetic",retryable=True),answer({"scenes":[]}))
    budget=EditorialBudget()
    scenes=await plan_editorial(sheet(),llm=llm,cfg=settings,apply_cuts=True,budget=budget)
    assert scenes and len(p.calls)==1 and budget.calls["planning"]==1
    assert budget.reserved_usd > 0 and budget.status["planning"]=="one_call_failed"
    assert llm.cfg.llm_max_retries==3
    await plan_editorial(sheet(),llm=llm,cfg=settings,apply_cuts=True,budget=budget)
    assert len(p.calls)==1


@pytest.mark.asyncio
async def test_cost_guard_and_gateway_fail_closed():
    for settings,limit,status in (
        (cfg(llm_provider="fal"),.08,"unverified_provider_pricing"),
        (cfg(llm_tier_cheap="unknown-model"),.08,"unverified_model_pricing"),
        (cfg(),0.0,"budget_cap"),
        (cfg(openai_base_url="https://unknown.example"),.08,"unverified_provider_pricing"),
    ):
        llm,p=fake(settings,answer({"scenes":[]}))
        budget=EditorialBudget(max_cost_usd=limit)
        assert await plan_editorial(sheet(),llm=llm,cfg=settings,apply_cuts=True,budget=budget)
        assert not p.calls and budget.status["planning"]==status
    settings=cfg()
    llm,p=fake(settings,answer({"scenes":[]}))
    llm.usages.append(Usage(prompt="baseline",tier="smart",model="gpt-6.1-terra",
                            provider="openai",billed_usd=.071))
    budget=EditorialBudget()
    await plan_editorial(sheet(),llm=llm,cfg=settings,apply_cuts=True,budget=budget)
    assert not p.calls and budget.status["planning"]=="baseline_over_limit"


@pytest.mark.asyncio
async def test_visual_qa_real_synthetic_frame_one_bounded_repair(tmp_path):
    path=tmp_path/"synthetic.mp4"
    subprocess.run(["ffmpeg","-hide_banner","-loglevel","error","-f","lavfi",
                    "-i","color=c=blue:s=180x320:d=2.2:r=5","-c:v","libx264","-pix_fmt","yuv420p",
                    "-threads","1",str(path)],check=True)
    scenes=[EditorialScene(start=0,end=2,template="hero",headline="Example.")]
    frames=_sample_frames(path,scenes)
    assert len(frames)==1 and frames[0].startswith(b"\xff\xd8")
    settings=cfg()
    llm,p=fake(settings,answer({"repair":{"scene_index":0,"problem":"overflow",
                                       "action":"placement","placement":"bottom"}}))
    budget=EditorialBudget()
    repair=await review_editorial(path,scenes,llm=llm,cfg=settings,budget=budget)
    assert repair is not None and repair.action=="drop" and repair.placement is None
    assert len(p.calls)==1 and p.calls[0]["images"] and budget.calls["qa"]==1
    assert (await review_editorial(path,scenes,llm=llm,cfg=settings,budget=budget)) is None
    assert len(p.calls)==1
    assert budget.reserved_usd <= .08


@pytest.mark.asyncio
async def test_visual_qa_never_calls_unsupported_vision_or_invalid_scene(tmp_path,monkeypatch):
    scenes=[EditorialScene(start=0,end=2,template="hero",headline="Example.")]
    settings=cfg()
    llm,p=fake(settings,images=False)
    assert await review_editorial(tmp_path/"missing",scenes,llm=llm,cfg=settings,budget=EditorialBudget()) is None
    assert not p.calls
    # Controlled fake samples; invalid scene index should never trigger repair.
    monkeypatch.setattr("src.pipeline.editorial._sample_frames",lambda *_:[b"fake"])
    llm,p=fake(settings,answer({"repair":{"scene_index":2,"problem":"face_overlap",
                                       "action":"placement","placement":"bottom"}}))
    assert await review_editorial(tmp_path/"missing",scenes,llm=llm,cfg=settings,budget=EditorialBudget()) is None
    assert len(p.calls)==1
