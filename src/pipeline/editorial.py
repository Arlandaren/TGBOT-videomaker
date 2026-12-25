"""Transcript-grounded original editorial scenes and bounded, optional frame QA."""
from __future__ import annotations

import asyncio
import copy
import io
import json
import math
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field
from PIL import Image

from src.core.edl import EDL, Timeline
from src.core.editorial import (
    Accent, EditorialRepair, EditorialScene, MAX_HEADLINE, MAX_ITEM, MAX_SCENE_SECONDS,
    MAX_SCENES, MAX_SUBTITLE, MIN_SCENE_SECONDS, Placement, Template, numeric_item, plain_text,
)
from src.llm.client import LLMClient, load_prompt, render
from src.llm.providers import GeminiProvider, OpenAICompatProvider, PRICES
from src.llm.schemas import EDITORIAL_PLAN_SCHEMA, EDITORIAL_QA_SCHEMA

PLAN_PROMPT, QA_PROMPT = "plan_editorial", "review_editorial"
MAX_INPUT_BYTES = 6500
MAX_WORDS = 240
PLAN_OUTPUT = 650
QA_OUTPUT = 180
IMAGE_TOKEN_BOUND = 4096  # 360x640 JPEG maximum, intentionally pessimistic
MAX_JPEG_BYTES = 120_000
MAX_TOTAL_COST = .15
MAX_BASELINE_COST = .07
MAX_INCREMENTAL_COST = .08
SCENE_GAP = .35
_OFFICIAL = {
    "openai": "api.openai.com", "anthropic": "api.anthropic.com",
    "deepseek": "api.deepseek.com", "gemini": "generativelanguage.googleapis.com",
}
# This entry in the shared table is documented as an estimate, not a verified rate.
_UNVERIFIED_PRICE = {"gemini-3.5-flash"}


def _known_price(model: str):
    model = model.rsplit("/", 1)[-1]
    if model in PRICES and model not in _UNVERIFIED_PRICE:
        return PRICES[model]
    for key, price in PRICES.items():
        if key not in _UNVERIFIED_PRICE and re.fullmatch(re.escape(key) + r"-\d{4}-?\d{2}-?\d{2}", model):
            return price
    return None


def _vision_model(model: str) -> bool:
    # The supported known direct models are multimodal, except DeepSeek's
    # normal text models. Do not infer vision from a provider-wide flag.
    model = model.rsplit("/", 1)[-1]
    return model.startswith(("gpt-", "claude-", "gemini-")) or model.startswith("deepseek-v4-flash-vision-exp")


def _usage_cost(usage: Any) -> float | None:
    billed = getattr(usage, "billed_usd", None)
    if isinstance(billed, (int, float)) and math.isfinite(billed) and billed > 0:
        return float(billed)
    if _known_price(str(getattr(usage, "model", ""))) is None:
        return None
    # Without a billed cost, only a known direct provider has bounded pricing.
    if getattr(usage, "provider", "") not in _OFFICIAL:
        return None
    cost = getattr(usage, "cost_usd", None)
    return float(cost) if isinstance(cost, (float, int)) and math.isfinite(cost) and cost >= 0 else None


@dataclass
class EditorialBudget:
    max_cost_usd: float = MAX_INCREMENTAL_COST
    reserved_usd: float = 0.0
    actual_usd: float = 0.0
    calls: dict[str, int] = field(default_factory=lambda: {"planning": 0, "qa": 0})
    status: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.max_cost_usd = (max(0., min(MAX_INCREMENTAL_COST, self.max_cost_usd))
                             if math.isfinite(self.max_cost_usd) else 0.)

    def report(self) -> dict[str, Any]:
        return {
            "max_cost_usd": self.max_cost_usd, "reserved_usd": round(self.reserved_usd, 6),
            "actual_usd": round(self.actual_usd, 6), "calls": dict(self.calls), "status": dict(self.status),
        }

    def skip(self, stage: str, reason: str) -> None:
        self.status[stage] = reason

    def _reserve(self, stage: str, llm: LLMClient, cfg: Any, tier: str,
                 *, input_bound: int, output_bound: int) -> bool:
        if self.calls[stage]:
            return False
        if not getattr(llm, "ready", False):
            self.skip(stage, "model_unavailable")
            return False
        model_cfg = llm.cfg
        provider = model_cfg.llm_provider
        url = urlsplit(model_cfg.llm_base_url)
        if (provider not in _OFFICIAL or url.hostname != _OFFICIAL[provider]
                or url.scheme != "https" or url.username is not None or url.password is not None):
            self.skip(stage, "unverified_provider_pricing")
            return False
        model = model_cfg.model_for_tier(tier)
        if stage == "qa" and not _vision_model(model):
            self.skip(stage, "vision_model_unsupported")
            return False
        price = _known_price(model)
        if price is None:
            self.skip(stage, "unverified_model_pricing")
            return False
        baseline = 0.0
        for usage in llm.usages:
            if usage.prompt in (PLAN_PROMPT, QA_PROMPT):
                continue
            cost = _usage_cost(usage)
            if cost is None:
                self.skip(stage, "unverified_baseline_cost")
                return False
            baseline += cost
        if baseline > MAX_BASELINE_COST:
            self.skip(stage, "baseline_over_limit")
            return False
        # UTF-8 byte count bounds text tokens conservatively, plus structural/
        # image overhead. Cache writes can cost 1.25x; double that estimate
        # and use uncached rates, including reasoning in the output cap.
        rate_in, _, rate_out = price
        estimated = 2 * (1.25 * input_bound * rate_in + output_bound * rate_out) / 1_000_000
        used = max(self.reserved_usd, self.actual_usd)
        cap = min(self.max_cost_usd, float(getattr(cfg, "editorial_max_cost_usd", MAX_INCREMENTAL_COST)))
        if not math.isfinite(cap) or used + estimated > cap or baseline + used + estimated > MAX_TOTAL_COST:
            self.skip(stage, "budget_cap")
            return False
        self.reserved_usd = used + estimated
        self.calls[stage] = 1
        self.status[stage] = "reserved"
        return True


async def _once(llm: LLMClient, cfg: Any, budget: EditorialBudget, stage: str,
                prompt_name: str, variables: dict[str, Any], schema: dict[str, Any], tier: str,
                *, max_tokens: int, images: list[bytes] | None = None) -> dict[str, Any] | None:
    """One bounded independent client, recording usage on the existing job.

    No mutation of the shared client's retry config or provider, whose other
    tasks may be running concurrently. Also suppress provider-specific 400
    resends so the editorial stage has only one transport call.
    """
    try:
        prompt = load_prompt(prompt_name)
        text_bound = sum(len(v.encode("utf-8")) for v in (
            render(prompt.system, variables), render(prompt.user, variables), json.dumps(schema),
        )) + 1024 + IMAGE_TOKEN_BOUND * len(images or ())
        if not budget._reserve(stage, llm, cfg, tier, input_bound=text_bound, output_bound=max_tokens):
            return None
    except Exception:
        budget.skip(stage, "budget_validation_failed")
        return None
    old_count = len(llm.usages)
    provider = None
    try:
        original = llm._ensure_provider()
        if images and not original.supports_images:
            budget.skip(stage, "vision_unsupported")
            return None
        provider = copy.copy(original)
        # Isolate newly created transports and mutable adaptation caches.
        if hasattr(provider, "_http"):
            provider._http = None
        if hasattr(provider, "_client"):
            provider._client = None
        if hasattr(provider, "thinking"):
            provider.thinking = False
        if isinstance(provider, OpenAICompatProvider):
            async def post_once(body, *, model):
                return await provider._post(body)
            provider._send = post_once
        if isinstance(provider, GeminiProvider):
            provider._no_thinking_config = {llm.cfg.model_for_tier(tier)}
        one = LLMClient(
            cfg=llm.cfg.model_copy(update={"llm_max_retries": 0, "llm_thinking": False, "llm_timeout_s": 30.0}),
            provider=provider, usage_sink=llm._record,
        )
        result = await asyncio.wait_for(one.complete(
            prompt_name, variables, schema, tier, max_tokens=max_tokens, images=images,
        ), timeout=35)
        budget.status[stage] = "model_answer"
        return result.data
    except Exception:
        # Cost reserved even if timeout or malformed response; never retry.
        budget.skip(stage, "one_call_failed")
        return None
    finally:
        for usage in llm.usages[old_count:]:
            if usage.prompt == prompt_name:
                cost = _usage_cost(usage)
                if cost is None:
                    budget.actual_usd = max(budget.actual_usd, budget.max_cost_usd)
                else:
                    budget.actual_usd += cost
        if provider is not None:
            try:
                await provider.aclose()
            except Exception:
                pass


class _Span(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    start_word: int
    end_word: int


class _Choice(_Span):
    template: Template
    headline: _Span
    subtitle: _Span | None
    items: list[_Span] = Field(max_length=3)
    accent: Accent
    placement: Placement


class _Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scenes: list[_Choice] = Field(max_length=MAX_SCENES)


@dataclass(frozen=True)
class _Word:
    idx: int
    text: str
    start: float
    end: float


def _words(edl: EDL, apply_cuts: bool) -> tuple[list[_Word], float]:
    timeline = edl.timeline() if apply_cuts else Timeline([], edl.source_duration)
    result = []
    for word in sorted(edl.words, key=lambda w: w.idx)[:MAX_WORDS]:
        if not math.isfinite(word.start) or not math.isfinite(word.end) or word.end <= word.start:
            continue
        window = timeline.word_window(word)
        if window is None or word.prob < .6:
            continue
        try:
            clean = plain_text(word.text, limit=MAX_HEADLINE)
        except ValueError:
            continue
        a, b = window
        if not 0 <= a < b or a >= timeline.duration:
            continue
        result.append(_Word(word.idx, clean, a, min(b, timeline.duration)))
    return result, timeline.duration


def _span_text(span: _Span, by_idx: dict[int, _Word], *, within: _Span, limit: int) -> str:
    if not within.start_word <= span.start_word <= span.end_word <= within.end_word:
        raise ValueError("span outside editorial scope")
    if span.end_word - span.start_word > MAX_WORDS:
        raise ValueError("span too large")
    seq = [by_idx[i] for i in range(span.start_word, span.end_word+1)]
    # Don't strip a negation immediately before a chosen phrase.
    prior = by_idx.get(span.start_word-1)
    if prior and prior.text.casefold().strip(".,!?") in {"не", "нет", "ни", "not", "no", "never"}:
        raise ValueError("negation left outside chosen span")
    value = plain_text(" ".join(word.text for word in seq), limit=limit)
    if re.search(r"\d{7,}|\d(?:[\s()-]*\d){8,}", value):
        raise ValueError("contact-like numeric sequence")
    return value


def _scene(choice: _Choice, words: dict[int, _Word], duration: float) -> EditorialScene:
    if not 0 <= choice.start_word <= choice.end_word or choice.end_word-choice.start_word > MAX_WORDS:
        raise ValueError("bad anchors")
    seq = [words[i] for i in range(choice.start_word, choice.end_word+1)]
    a, b = seq[0].start, seq[-1].end
    if b <= a or b-a > MAX_SCENE_SECONDS:
        raise ValueError("unsafe scene length")
    start = max(0., a-.10)
    end = min(duration, max(b, start+MIN_SCENE_SECONDS+0.20), start+MAX_SCENE_SECONDS)
    if end-start < MIN_SCENE_SECONDS:
        raise ValueError("scene too short")
    headline = _span_text(choice.headline, words, within=choice, limit=MAX_HEADLINE)
    subtitle = _span_text(choice.subtitle, words, within=choice, limit=MAX_SUBTITLE) if choice.subtitle else None
    items = [_span_text(item, words, within=choice, limit=MAX_ITEM) for item in choice.items]
    template = choice.template
    if template == "chart" and (len(items) < 2 or not all(numeric_item(v) for v in items)):
        template = "cards" if items else "hero"
    if template == "compare" and len(items) < 2:
        template = "cards" if items else "hero"
    return EditorialScene(
        start=round(start, 3), end=round(end, 3), template=template, headline=headline,
        subtitle=subtitle, items=items, accent=choice.accent, placement=choice.placement, behind=False,
    )


def _accept(choices: list[_Choice], words: list[_Word], duration: float) -> list[EditorialScene]:
    out = []
    used_headlines: set[str] = set()
    by_idx = {word.idx: word for word in words}
    for choice in sorted(choices, key=lambda c: c.start_word)[:MAX_SCENES]:
        try:
            scene = _scene(choice, by_idx, duration)
        except (KeyError, ValueError):
            continue
        if out and scene.start < out[-1].end + SCENE_GAP:
            continue
        key = scene.headline.casefold()
        if key in used_headlines:
            continue
        used_headlines.add(key)
        out.append(scene)
    return out


def _fallback(words: list[_Word], duration: float) -> list[EditorialScene]:
    """Complete, verbatim short utterances only; no arbitrary fragment claims."""
    choices: list[_Choice] = []
    phrase: list[_Word] = []
    complete_start = bool(words and words[0].idx == 0)
    for word in words:
        if phrase and word.idx != phrase[-1].idx+1:
            phrase = []
            complete_start = False
        phrase.append(word)
        if not word.text.endswith((".", "?", "!", "。", "！", "？")):
            continue
        if complete_start and 3 <= len(phrase) <= 9:
            span = _Span(start_word=phrase[0].idx, end_word=word.idx)
            choices.append(_Choice(start_word=span.start_word, end_word=span.end_word,
                                   headline=span, subtitle=None, items=[], template="hero",
                                   accent="rose" if not choices else "plum", placement="top"))
        phrase = []
        complete_start = True
    # ASR may omit punctuation. Only a whole short utterance (not its prefix)
    # can safely be used in this case.
    if not choices and complete_start and 3 <= len(phrase) <= 9 and len(phrase) == len(words):
        span = _Span(start_word=phrase[0].idx, end_word=phrase[-1].idx)
        choices.append(_Choice(start_word=span.start_word, end_word=span.end_word,
                               headline=span, subtitle=None, items=[], template="hero",
                               accent="rose", placement="top"))
    return _accept(choices, words, duration)


async def plan_editorial(edl: EDL, *, llm: LLMClient | None, cfg: Any,
                         apply_cuts: bool, budget: EditorialBudget) -> list[EditorialScene]:
    if not getattr(cfg, "editorial_enabled", False):
        budget.skip("planning", "disabled")
        return []
    words, duration = _words(edl, apply_cuts)
    if duration < MIN_SCENE_SECONDS or duration > getattr(cfg, "editorial_max_seconds", 60) or len(words) < 3:
        budget.skip("planning", "ineligible_duration_or_no_evidence")
        return []
    # Hard text bound, preserving word indices. No model call for truncated
    # source beyond the initial bounded list; references outside are rejected.
    data = [[w.idx, w.text] for w in words]
    while data and len(json.dumps(data, ensure_ascii=False).encode("utf-8")) > MAX_INPUT_BYTES:
        data.pop()
    words = words[:len(data)]
    if not data:
        budget.skip("planning", "no_evidence")
        return []
    if llm is not None:
        response = await _once(llm, cfg, budget, "planning", PLAN_PROMPT,
                               {"words": data}, EDITORIAL_PLAN_SCHEMA, "cheap", max_tokens=PLAN_OUTPUT)
        if response is not None:
            try:
                choices = _Plan.model_validate(response).scenes
                scenes = _accept(choices, words, duration)
                if scenes or not choices:
                    budget.status["planning"] = "model_plan" if scenes else "model_no_scene"
                    return scenes
                budget.status["planning"] = "invalid_model_anchors"
            except ValueError:
                budget.status["planning"] = "invalid_model_plan"
    else:
        budget.skip("planning", "model_unavailable")
    return _fallback(words, duration)


def _sample_frames(path: Path, scenes: list[EditorialScene]) -> list[bytes]:
    """Tiny local frames only; no audio, no temp files, no link retrieval."""
    if not path.is_file():
        return []
    result = []
    for scene in scenes[:MAX_SCENES]:
        t = (scene.start + scene.end) / 2
        try:
            p = subprocess.run([
                "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
                "-threads", "1", "-filter_threads", "1", "-protocol_whitelist", "file,pipe",
                "-ss", f"{t:.3f}", "-i", str(path.resolve()), "-map", "0:v:0", "-frames:v", "1",
                "-an", "-vf", "scale=360:640:force_original_aspect_ratio=decrease",
                "-c:v", "mjpeg", "-q:v", "5", "-f", "image2pipe", "pipe:1",
            ], capture_output=True, timeout=12, check=True)
            if not 0 < len(p.stdout) <= MAX_JPEG_BYTES:
                return []
            with Image.open(io.BytesIO(p.stdout)) as image:
                if image.format != "JPEG" or image.width > 360 or image.height > 640:
                    return []
                image.verify()
            result.append(p.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            return []
    return result


async def review_editorial(video_path: str | Path, scenes: list[EditorialScene], *, llm: LLMClient | None,
                           cfg: Any, budget: EditorialBudget) -> EditorialRepair | None:
    if not getattr(cfg, "editorial_enabled", False) or not getattr(cfg, "editorial_qa_enabled", False):
        budget.skip("qa", "disabled")
        return None
    if not scenes or len(scenes) > MAX_SCENES or llm is None or not llm.ready:
        budget.skip("qa", "no_scenes_or_model")
        return None
    if budget.calls["qa"]:
        return None
    try:
        if not llm._ensure_provider().supports_images:
            budget.skip("qa", "vision_unsupported")
            return None
    except Exception:
        budget.skip("qa", "model_unavailable")
        return None
    frames = await asyncio.to_thread(_sample_frames, Path(video_path), scenes)
    if len(frames) != len(scenes):
        budget.skip("qa", "frame_sample_failed")
        return None
    response = await _once(
        llm, cfg, budget, "qa", QA_PROMPT,
        {"scenes": [{"scene_index": i, "placement": s.placement, "template": s.template}
                    for i, s in enumerate(scenes)]},
        EDITORIAL_QA_SCHEMA, "vision", max_tokens=QA_OUTPUT, images=frames,
    )
    if response is None:
        return None
    try:
        if set(response) != {"repair"}:
            raise ValueError("unknown QA fields")
        if response["repair"] is None:
            budget.status["qa"] = "no_repair"
            return None
        repair = EditorialRepair.model_validate(response["repair"])
        if repair.scene_index >= len(scenes):
            raise ValueError("scene index outside plan")
        if repair.action == "placement" and repair.placement == scenes[repair.scene_index].placement:
            raise ValueError("placement unchanged")
        # Moving clipped/unreadable text may preserve the defect. Drop it.
        if repair.problem in ("readability", "overflow"):
            repair = EditorialRepair(scene_index=repair.scene_index, problem=repair.problem, action="drop")
        budget.status["qa"] = "repair"
        return repair
    except ValueError:
        budget.status["qa"] = "invalid_repair"
        return None
