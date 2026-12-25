"""Editorial Pop is bound to output time, serializable, and scheduled frame-exactly."""

from dataclasses import replace

from src.core.config import Settings
from src.core.edl import Broll, BrollAnim, CaptionBlock, CaptionWord, Cut, EDL, Word
from src.core.edit import apply_edits
from src.core.editorial import EditorialScene, MAX_SCENES
from src.core.preset import Preset
from src.core.render_plan import PlanBlock, PlanWord, RenderPlan, build_plan
from src.pipeline import fastrender as fr


def scene(start=0.5, end=2.5, **kw):
    return EditorialScene(
        start=start, end=end, template="hero", headline="История ролика",
        **kw,
    )


def source(**kw):
    data = {
        "source_duration": 10.0,
        "words": [Word(idx=n, text=f"w{n}", start=n * 0.5, end=n * 0.5 + 0.4) for n in range(6)],
        "cuts": [
            Cut(src_in=0.0, src_out=4.0, reason="keep"),
            Cut(src_in=4.0, src_out=6.0, reason="drop_silence"),
            Cut(src_in=6.0, src_out=10.0, reason="keep"),
        ],
        "captions": [CaptionBlock(words=[CaptionWord(word_idx=n) for n in range(6)])],
        "preset": "editorial-pop",
    }
    data.update(kw)
    return EDL(**data)


def build(edl, *, cut=True, preset="editorial-pop", backend="remotion"):
    return build_plan(
        edl, "synthetic.mp4", apply_cuts=cut, fps=30, width=1080, height=1920,
        cfg=Settings(render_backend=backend), preset=Preset(name=preset),
    )


def plan_for(*scenes, **kw):
    return RenderPlan(
        version=1, fps=30, width=1080, height=1920, duration=12,
        video="synthetic.mp4", preset={"name": "editorial-pop"}, editorial_scenes=list(scenes), **kw,
    )


def test_edl_schema_default_and_legacy_unchanged():
    edl = source()
    assert not edl.editorial_scenes and edl.editorial_timeline is None
    data = edl.model_dump()
    del data["editorial_scenes"]
    del data["editorial_timeline"]
    assert EDL.model_validate(data).editorial_scenes == []


def test_edl_and_plan_roundtrip_keep_typed_editorial_scenes_and_output_seconds():
    edl = source()
    original = scene(3.0, 5.0, subtitle="Подзаголовок", items=["Пункт один"], placement="left")
    edl.set_editorial_scenes([original], apply_cuts=True)
    saved = EDL.model_validate_json(edl.model_dump_json())
    plan = build(saved)
    assert plan.duration == 8.0
    assert plan.editorial_scenes == [original]
    packed = plan.to_dict()
    assert packed["editorial_scenes"][0]["start"] == 3.0  # already output-time, not mapped again
    assert packed["editorial_scenes"][0]["behind"] is False
    assert RenderPlan.from_dict(packed).to_dict() == packed
    revised = original.model_copy(update={"placement": "right"})
    repaired = replace(plan, editorial_scenes=[revised])
    assert repaired.to_dict()["editorial_scenes"][0]["placement"] == "right"
    assert plan.editorial_scenes[0].placement == "left"


def test_roundtrip_output_end_precision_does_not_drop_scene():
    original = RenderPlan(
        version=1, fps=30, width=1080, height=1920, duration=3.12345,
        video="synthetic.mp4", preset={"name": "editorial-pop"},
        editorial_scenes=[scene(0.9, 3.12345)],
    )
    data = original.to_dict()
    assert data["editorial_scenes"][0]["end"] == data["duration"]
    assert RenderPlan.from_dict(data).to_dict() == data


def test_only_editorial_preset_with_a_bound_timeline_can_serialize_scenes():
    edl = source()
    edl.editorial_scenes = [scene()]
    assert "editorial_scenes" not in build(edl).to_dict()  # no verified timeline
    edl.set_editorial_scenes([scene()], apply_cuts=True)
    assert "editorial_scenes" not in build(edl, preset="glass").to_dict()
    assert "editorial_scenes" not in build(edl, backend="ass").to_dict()
    assert "editorial_scenes" not in build(edl, cut=False).to_dict()
    # Different edit, *same* output duration, so duration alone is not a guard.
    edl.cuts = [
        Cut(src_in=0, src_out=3, reason="keep"),
        Cut(src_in=3, src_out=5, reason="drop_silence"),
        Cut(src_in=5, src_out=10, reason="keep"),
    ]
    assert edl.out_duration == 8
    assert "editorial_scenes" not in build(edl).to_dict()


def test_editorial_suppresses_incidental_broll_without_mutating_edl():
    edl = source(broll=[
        Broll(word_idx=2, duration=1.5, query="synthetic", anchor="card", anim=BrollAnim.POP_IN),
    ])
    edl.set_editorial_scenes([scene()], apply_cuts=True)
    assert build(edl).broll == []
    assert len(edl.broll) == 1
    assert len(build(edl, preset="glass").broll) == 1


def test_plan_rejects_out_of_bounds_overlaps_invalid_schema_and_excess_scenes():
    safe = scene(0.5, 2.5)
    raw = plan_for(safe).to_dict()
    raw["editorial_scenes"] += [
        scene(1.0, 3.0).model_dump(),
        scene(3.0, 5.0).model_dump(),
        scene(6.0, 8.0).model_dump(),
        scene(8.0, 10.0).model_dump(),
        scene(11.0, 13.0).model_dump(),
        scene(5.1, 5.2).model_dump(),
        {**scene(8.0, 10.0).model_dump(), "behind": True},
        {**scene(9.0, 11.0).model_dump(), "headline": "<script>bad</script>"},
    ]
    decoded = RenderPlan.from_dict(raw)
    assert len(decoded.editorial_scenes) == MAX_SCENES
    assert [x.start for x in decoded.editorial_scenes] == [0.5, 3.0, 6.0]
    raw["preset"] = {"name": "other"}
    assert "editorial_scenes" not in RenderPlan.from_dict(raw).to_dict()


def test_trim_word_removal_and_custom_media_clear_scene_bindings():
    edl = source()
    edl.set_editorial_scenes([scene()], apply_cuts=True)
    for edits in [
        {"trim": [[0.1, 0.3]]},
        {"scenes": {"0": {"cut": [0]}}},
        {"scenes": {"0": {"media": {"op": "set", "keys": ["synthetic-photo"]}}}},
        {"scenes": {"0": {"text": "Новые слова"}}},
    ]:
        new, cut = apply_edits(edl, edits, apply_cuts=True)
        assert new.editorial_scenes == [] and new.editorial_timeline is None
        assert "editorial_scenes" not in build(new, cut=cut).to_dict()
        assert edl.editorial_scenes  # original not modified


def test_position_only_reedit_keeps_editorial_timing():
    edl = source()
    edl.set_editorial_scenes([scene()], apply_cuts=True)
    new, cut = apply_edits(edl, {"scenes": {"0": {"position": "top"}}}, apply_cuts=True)
    assert new.editorial_timeline == edl.editorial_timeline and new.editorial_scenes == edl.editorial_scenes
    assert build(new, cut=cut).editorial_scenes == edl.editorial_scenes


def test_browser_overlay_frames_are_half_open_and_never_deduplicated():
    plan = plan_for(scene(0.5, 2.5))
    work = fr.browser_work(plan, 360)
    assert work.overlay == tuple(range(15, 75))
    assert not work.reuse and not work.under and not work.stage
    assert fr.browser_work(plan, 360, dedup=False).overlay == work.overlay
    changing = fr._changing(plan, (), 360)
    assert set(range(15, 76)) <= changing
    assert 14 not in changing and 76 not in changing


def test_browser_takes_a_fresh_frame_after_scene_if_caption_continues():
    block = PlanBlock(start=0, end=4, position="bottom", lines=[[
        PlanWord(text="caption", start=0, end=4),
    ]])
    plan = plan_for(scene(0.5, 2.5), blocks=[block])
    work = fr.browser_work(plan, 360, all_captions=True)
    assert 74 in work.overlay and 75 in work.overlay
    assert 75 not in work.reuse  # no stale editorial pixel behind continuing caption


def test_browser_under_pass_contains_scene_frames_without_double_overlay():
    block = PlanBlock(start=1, end=3, position="bottom", panel=True, lines=[[
        PlanWord(text="caption", start=1, end=3),
    ]])
    plan = plan_for(scene(0.5, 2.5), blocks=[block])
    plan.preset["panel"] = {"enabled": True, "blur": 12}
    work = fr.browser_work(plan, 360)
    assert set(range(15, 75)) <= set(work.under) | set(work.overlay)
    assert not (set(work.overlay) & set(work.under))
