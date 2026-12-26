"""Editorial fallback quality: literal evidence, context, variety and face safety."""
import pytest
from src.core.config import Settings
from src.core.edl import Word,Cut
from src.core.editorial import EditorialScene
from src.core.render_plan import _editorial_clear_face
from src.core.track import FaceTrack,TrackPoint
from src.pipeline.director import direct
from src.pipeline.editorial import EditorialBudget,plan_editorial


def cfg():return Settings(_env_file=None,editorial_enabled=True,editorial_max_cost_usd=0)


async def scenes_of(text,low=()):
    words=[Word(idx=i,text=t,start=i*.53,end=i*.53+.42,prob=.40 if i in low else .98) for i,t in enumerate(text.split())]
    duration=words[-1].end+1
    edl=await direct(words,duration,llm=None,preset='editorial-pop',language='en',cfg=cfg())
    budget=EditorialBudget(0)
    scenes=await plan_editorial(edl,llm=None,cfg=cfg(),apply_cuts=False,budget=budget)
    assert budget.calls=={'planning':0,'qa':0}
    return words,scenes


@pytest.mark.asyncio
async def test_ranked_evidence_uses_literal_metrics_not_filler_and_distinct_beats():
    text='The campaign itself has existed for about five years. We are welcoming people into the community across the world. This year we welcomed over 4 ,000 participants and we created or improved nearly 22 ,000 articles. So that basically is my pitch.'
    words,scenes=await scenes_of(text)
    assert 2<=len(scenes)<=3
    assert any(s.template=='cards' and any('over 4 ,000 participants' in x for x in s.items) for s in scenes)
    assert any(s.template=='cards' and any('nearly 22 ,000 articles' in x for x in s.items) for s in scenes)
    assert all('pitch' not in s.headline and not s.behind for s in scenes)
    exact=' '.join(w.text for w in words)
    for s in scenes:
        for label in [s.headline,*s.items]+([s.subtitle] if s.subtitle else []):
            assert label in exact
    assert all(b.start>=a.end+.999 for a,b in zip(scenes,scenes[1:]))


@pytest.mark.asyncio
async def test_removed_connector_can_mark_boundary_but_removed_quantity_never_appears():
    text='This year we welcomed over 4 ,000 participants and we created or improved nearly 22 ,000 articles. Thank you.'
    tokens=text.split();low_connector=tokens.index('and');low_number=tokens.index('22')
    _,scenes=await scenes_of(text,low=(low_connector,))
    labels=[s.headline for s in scenes]+[x for s in scenes for x in s.items]
    assert 'over 4 ,000 participants' in labels
    assert any('nearly 22 ,000 articles' in l for l in labels)
    _,unsafe=await scenes_of(text,low=(low_connector,low_number))
    labels=[s.headline for s in unsafe]+[x for s in unsafe for x in s.items]
    assert not any('22' in l for l in labels)
    assert not any(',000 articles' in l for l in labels)


@pytest.mark.asyncio
async def test_no_filler_or_negation_is_promoted_to_marketing_claim():
    _,scenes=await scenes_of('So that basically is my pitch. We did not welcome over 4000 people. Thank you for coming.')
    assert not scenes


def test_foreground_band_does_not_obscure_tracked_face():
    s=EditorialScene(start=0,end=2,template='cards',headline='This year',items=['4000 participants'],placement='top')
    def track(cy):return FaceTrack(fps=24,points=[TrackPoint(f=i,cx=.5,cy=cy,h=.3,conf=.95) for i in range(48)])
    assert _editorial_clear_face([s],track(.5),24)==[s]
    assert _editorial_clear_face([s],track(.22),24)==[]
    assert _editorial_clear_face([s],None,24)==[s]
