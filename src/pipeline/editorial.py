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


# Offline fallback deliberately extracts evidence rather than writing copy. Only
# transcript tokens are emitted. Closing/filler utterances get no headline.
_SENTENCE_END = (".", "?", "!", "。", "！", "？")
_CLAUSE_END = (",", ";", ":", "—", "–", "，", "；")
_SUBJECTS = frozenset("i we you he she they it this that our their я мы вы они он она это наш наша наши их".split())
_CONNECTORS = frozenset("and but so then а но и затем поэтому".split())
_STOP = frozenset("a an the of to in on at by for from as about into with and or but so then that this those these is are was were be been being have has had do does did i we you he she they it us our my me their your just really very also there here which what when where how who over under going get got can will would could should ну вот это как бы а и но в на с из к от до у о для что мы я вы он она они наш наша наши свой свои так же тоже там здесь очень было есть будет".split())
_FILLER = frozenset("basically actually literally anyway anyways okay ok um uh erm like right well thing stuff kind pitch exactly просто короче типа значит эээ мм ну вот собственно".split())
_NEGATION = frozenset("not no never none neither without cannot can't don't doesn't didn't won't isnt isn't aren’t aren't wasn't weren't couldn't wouldn't shouldn't no one nobody nothing не ни нет без нельзя никогда никто ничто невозможно".split())
_UNCERTAIN = frozenset("if unless maybe perhaps might could hypothetical example suppose assuming wish если допустим возможно может например предположим".split())
_NUMBER_WORDS = frozenset("one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred thousand million billion один одна два две три четыре пять шесть семь восемь девять десять сто тысяча миллион".split())
_QUALIFIERS = frozenset("over about around approximately nearly almost roughly exactly at least more than less under up to minimum maximum более около примерно почти от до минимум максимум свыше чем меньше больше".split())


def _token(word: _Word) -> str:
    return word.text.casefold().strip(".,!?;:—–()«»\"“”")


def _editorial_clauses(words: list[_Word], boundary_hints: dict[int,str] | None=None) -> list[list[_Word]]:
    """Trusted complete clauses from exact punctuation / coordinated subjects.

    Never bridge removed or low-confidence tokens. Commas alone do not imply
    a complete clause: only split before an explicit coordinated subject, or
    a new independent subject. Long clauses are retained for literal labels.
    """
    out: list[list[_Word]] = []
    phrase: list[_Word] = []
    hints=boundary_hints or {}
    known_start = bool(words and (words[0].idx == 0 or (words[0].idx==1 and hints.get(0) in {"the","a","an"})))
    for i, word in enumerate(words):
        if phrase and word.idx != phrase[-1].idx + 1:
            # Only an actually recognized but low-confidence COORDINATING
            # token may mark a boundary; never include that token in text or
            # bridge a gap. Exact numeric phrase must already be complete.
            hint=hints.get(phrase[-1].idx+1) if word.idx==phrase[-1].idx+2 else None
            connector=hint in {"and","but","or","и","а","но"}
            independent=_token(word) in _SUBJECTS or _token(word).split("'")[0] in _SUBJECTS
            if known_start and connector and (_number_label(phrase) is not None or independent) and len(phrase)>=3:
                out.append(phrase)
            phrase=[]
            known_start=bool(connector and independent)
        # A coordinating conjunction followed by an explicit subject is a
        # plausible new independent clause; not arbitrary word fragments.
        if (_token(word) in _CONNECTORS and i+1 < len(words)
                and words[i+1].idx == word.idx+1 and (_token(words[i+1]) in _SUBJECTS or _token(words[i+1]).split("'")[0] in _SUBJECTS)):
            if known_start and len(phrase)>=3:
                out.append(phrase)
            phrase = []
            known_start = True
        phrase.append(word)
        final = word.text.endswith(_SENTENCE_END)
        comma = word.text.endswith(_CLAUSE_END)
        independent = (i+1 < len(words) and words[i+1].idx == word.idx+1 and
                       (_token(words[i+1]) in _SUBJECTS or
                        (_token(words[i+1]) in _CONNECTORS and i+2 < len(words)
                         and words[i+2].idx == word.idx+2 and _token(words[i+2]) in _SUBJECTS)))
        if final or (comma and independent and len(phrase)>=3):
            if known_start and len(phrase)>=3:
                out.append(phrase)
            phrase=[]
            known_start=True
    # Wholly short punctuation-less utterance only, not a trailing fragment.
    if not out and known_start and 3<=len(phrase)<=9 and len(phrase)==len(words):
        out.append(phrase)
    return out


def _number_label(clause: list[_Word]) -> tuple[int,int] | None:
    """Exact quantity + noun/units, retaining contiguous numeric qualifiers.

    Display a literal label, not a trend or a new comparison. Conditional or
    negative clauses are excluded by the caller before any shortening.
    """
    text=[_token(w) for w in clause]
    for i, tok in enumerate(text):
        if not re.fullmatch(r"\d+(?:[.,]\d+)*(?:%|‰)?",tok) and tok not in _NUMBER_WORDS:
            continue
        j=i
        while j+1<len(text) and (re.fullmatch(r"\d{1,3}(?:[.,]\d+)?",text[j+1]) or text[j+1] in _NUMBER_WORDS):
            j+=1
        if j+1>=len(text) or text[j+1] in _STOP or text[j+1] in _FILLER or text[j+1] in _NUMBER_WORDS or not any(ch.isalpha() for ch in text[j+1]):
            continue  # never a number without explicit context
        end=j+1
        if end+1<len(text) and text[end+1] not in _STOP and text[end+1] not in _FILLER and text[end+1] not in _CONNECTORS and any(c.isalpha() for c in text[end+1]):
            # Limit to one noun unless it is an immediately adjacent name;
            # avoid taking the first word of the following clause.
            if clause[end+1].text[:1].isupper() and not clause[end].text.endswith(_SENTENCE_END+_CLAUSE_END):
                end+=1
        first=i
        while first>0 and i-first<3 and text[first-1] in _QUALIFIERS:
            first-=1
        return first,end
    return None


def _entity_list(clause: list[_Word]) -> tuple[int,int,list[_Span]] | None:
    """A complete, explicit sequence of 2–3 capitalized proper names.

    Only an evidenced connector (and/и) and immediately preceding context
    (in/from/to/в/из) qualifies. Never truncate a longer list or invent a title.
    """
    tok=[_token(w) for w in clause]
    for i in range(2,len(clause)-2):
        if tok[i-1] not in {"in","from","to","across","в","из","по"}:
            continue
        if not clause[i].text[:1].isupper():
            continue
        spans=[];end=i;joined=False
        # Only single-word names or groups of contiguous capitalized words
        # separated by commas / and. Adjacent proper names separated by ASR
        # whitespace may be distinct only when the explicit connector is present.
        j=i
        while j<len(clause):
            if tok[j] in {"and","и"}:
                joined=True;j+=1;continue
            raw=clause[j].text.strip(".,!?;:—–")
            if not raw or not raw[:1].isupper() or not all(c.isalpha() or c in "-'" for c in raw):
                break
            spans.append(_Span(start_word=clause[j].idx,end_word=clause[j].idx));end=j
            if len(spans)>3:break
            j+=1
        if not joined or len(spans) not in (2,3) or end!=len(clause)-1:
            continue  # complete terminal sequence only, never a partial list
        if tok[i-2] in _STOP or tok[i-2] in _FILLER:
            continue
        return i-2,i-1,spans
    return None


def _fallback_candidates(words: list[_Word], duration: float, boundary_hints: dict[int,str] | None=None) -> list[tuple[float,EditorialScene,frozenset[str]]]:
    by_idx={w.idx:w for w in words}
    ranked=[]
    for clause in _editorial_clauses(words,boundary_hints):
        tok=[_token(w) for w in clause]
        phrase=" ".join(tok)
        if (any(t in _FILLER for t in tok) and len([t for t in tok if t not in _STOP and t not in _FILLER])<=2
                or any(p in phrase for p in ("thank you", "my pitch", "that's it", "that is it", "that's all", "you know", "вот и всё", "спасибо за", "на этом все"))):
            continue
        meaningful=[t for t in tok if len(t)>1 and t not in _STOP and t not in _FILLER and any(c.isalnum() for c in t)]
        if len(set(meaningful))<2:
            continue
        risk=any(t in _NEGATION or t in _UNCERTAIN or t.endswith("n't") for t in tok)
        numeric=None if risk else _number_label(clause)
        entity_list=None if risk or numeric else _entity_list(clause)
        # Risky short claims stay intact; a conditional/negated long clause
        # is not reduced to a misleading standalone label.
        if risk:
            # Keep uncertainty and negation in the ordinary synchronized caption,
            # never turn them into a marketing-looking summary card.
            continue
        elif numeric is not None:
            a,b=numeric
        elif entity_list is not None:
            a,b,_=entity_list
        else:
            # Compact exact contiguous action/topic label. For longer clauses
            # choose the most substantive 3–5 word span, never extending across
            # a punctuation boundary or starting/ending in a function word.
            windows=[]
            for a in range(len(clause)):
                if tok[a] in _STOP or tok[a] in _FILLER:
                    continue
                for b in range(a+1,min(len(clause),a+5)):
                    if tok[b] in _STOP or tok[b] in _FILLER or tok[b] in {"increasing","looking","focusing","working","doing","making","getting","creating","improving","saying","trying"}:
                        continue
                    part=tok[a:b+1]
                    if any(w.text.endswith(_SENTENCE_END+_CLAUSE_END) for w in clause[a:b]):
                        continue
                    content=sum(t not in _STOP and t not in _FILLER and len(t)>1 for t in part)
                    if content<2 or any(numeric_item(t) or t in _NUMBER_WORDS for t in part):
                        continue  # quantity labels require the explicit rule above
                    # Do not suggest an incomplete proper-name list. It must
                    # have passed the explicit complete list recognizer above.
                    if any(w.text[:1].isupper() for w in clause[a:b+1][1:]) and any(t in {"and","и"} for t in tok):
                        continue
                    # Anchor to the front of a clause when equally meaningful;
                    # avoid orphaned closing fragments or an arbitrary long quote.
                    windows.append((content-.24*len(part)-.05*a, -a, a,b))
            if not windows:
                # Keep whole short meaningful clause (e.g. Russian 3-word clause).
                if len(clause)>6 or any(numeric_item(t) for t in tok):
                    continue
                a,b=0,len(clause)-1
            else:
                _,_,a,b=max(windows)
        headline=_Span(start_word=clause[a].idx,end_word=clause[b].idx)
        # Whole short clause when possible; long clause uses bounded local
        # evidence. Quantity cards put the literal context and value on separate
        # visual levels; the qualifier remains inseparable from the number.
        scope=clause if clause[-1].end-clause[0].start<=MAX_SCENE_SECONDS and len(clause)<=12 else clause[a:b+1]
        items=[]
        subtitle=None
        if numeric is not None:
            context=None
            if a>=2 and a<=11 and tok[:2] in (["this","year"],["last","year"],["the","campaign"],["campaign","itself"],["в","год"]):
                context=(0,1)
            elif a>=3:
                # Exact preceding meaningful predicate, with conjunctions
                # preserved (e.g. created OR improved, not created alone).
                for k in range(max(0,a-4),a-1):
                    part=tok[k:a]
                    if len(part)>=2 and part[0] not in _STOP|_FILLER and part[-1] not in _STOP|_FILLER and not any(numeric_item(t) or t in _NUMBER_WORDS for t in part):
                        context=(k,a-1);break
            if context is not None and clause[b].end-clause[context[0]].start<=MAX_SCENE_SECONDS:
                context_span=_Span(start_word=clause[context[0]].idx,end_word=clause[context[1]].idx)
                if any(t in {"years","year","months","month","лет","года","год","месяцев"} for t in tok[a:b+1]):
                    subtitle=context_span  # duration beat is a compact hero, not an impact-count card
                else:
                    items=[headline];headline=context_span
                scope=clause[context[0]:b+1]
        if entity_list is not None:
            if scope is not clause:
                continue  # all literal items must remain within the scene evidence
            items=entity_list[2]
        choice=_Choice(start_word=scope[0].idx,end_word=scope[-1].idx,headline=headline,
                       subtitle=subtitle,items=items,template="cards" if items else "hero",accent="rose",placement="top")
        try:
            scene=_scene(choice,by_idx,duration)
        except (KeyError,ValueError):
            continue
        if numeric is not None:
            score=7.5+min(len(meaningful),6)*.25
            # Impact counts carry more value than a speaker's personal tenure.
            if any(t in {"participants","articles","events","people","projects","members","students","users","clients","участников","статей","событий","людей","проектов"} for t in tok[a:b+1]):
                score+=2.0
            elif any(t in {"years","year","months","month","лет","года","год","месяцев"} for t in tok[a:b+1]):
                score+=.3 if "campaign" in tok or "кампания" in tok else -1.2
        elif entity_list is not None:
            score=7.0+len(items)*.5
        else:
            score=min(len(set(meaningful)),8)*.65+len([t for t in tok[a:b+1] if t not in _STOP])*.45
        # Prefer actual opening/mid-content over a closing title; no forced
        # number of scenes if good evidence does not exist.
        score+=1.1*(1-scene.start/max(duration,1))
        if scene.start>duration*.84:
            score-=1.5
        if score<2.1:
            continue
        ranked.append((score,scene,frozenset(t for t in tok[a:b+1] if t not in _STOP and t not in _FILLER)))
    return ranked


def _fallback(words: list[_Word], duration: float, boundary_hints: dict[int,str] | None=None) -> list[EditorialScene]:
    ranked=_fallback_candidates(words,duration,boundary_hints)
    chosen=[]
    # Avoid back-to-back graphics or repeated nouns, select at most 3 genuinely
    # distinct evidence labels. At least one substantive token differs.
    for _,scene,tokens in sorted(ranked,key=lambda x:(-x[0],x[1].start)):
        if any(not (scene.end+1.0<=other.start or other.end+1.0<=scene.start) or
               (tokens and previous and len(tokens&previous)/max(1,len(tokens|previous))>.45)
               for other,previous in chosen):
            continue
        chosen.append((scene,tokens))
        if len(chosen)>=MAX_SCENES:
            break
    return [scene.model_copy(update={"accent":("rose","plum","blue")[i]})
            for i,(scene,_) in enumerate(sorted(chosen,key=lambda pair:pair[0].start))]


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
    # Low-confidence words are NOT eligible evidence, but a retained
    # connector/determiner can inform safe clause boundaries without appearing
    # in the graphic. Removed cuts are not hints. Never reconstruct a number.
    timeline=edl.timeline() if apply_cuts else Timeline([],edl.source_duration)
    hints={w.idx:w.text.casefold().strip(".,!?;:") for w in edl.words
           if w.prob<.6 and timeline.word_window(w) is not None and
           w.text.casefold().strip(".,!?;:") in {"and","but","or","и","а","но","a","an","the"}}
    return _fallback(words,duration,hints)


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
