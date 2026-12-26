"""Backend-derived mask, all-frame verification, and readable fallback."""
from copy import deepcopy
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError

from src.core.behind import BehindDecision
from src.core.config import Settings
from src.core.editorial import EditorialScene
from src.core.render_plan import RenderPlan
from src.core.track import FaceTrack, TrackPoint
from src.pipeline.editorial_depth import attach_editorial_depth


def fixture(tmp_path):
    scene = EditorialScene(start=0, end=2, template='hero', headline='Новый проект')
    plan = RenderPlan(version=1, fps=15, width=360, height=640, duration=4,
                      video=str(tmp_path/'source.mp4'), preset={'name':'editorial-pop'},
                      editorial_scenes=[scene])
    Path(plan.video).write_bytes(b'fake-source')
    track = FaceTrack(fps=15, points=[TrackPoint(f=i, cx=.5, cy=.24, h=.16, conf=.95) for i in range(60)])
    cfg = Settings(_env_file=None, editorial_enabled=True, matte_enabled=True, visuals_enabled=True)
    return plan, track, cfg


def runner_factory(calls, mode):
    def run(req, timeout):
        calls.append(req)
        assert 0 < timeout <= 45
        assert 1 <= req['last'] - req['first'] + 1 <= 96
        assert req['shifts'] == [0]
        folder = Path(req['out_dir'])
        if mode == 'failure':
            raise TimeoutError('synthetic')
        x, y, w, h = req['big']
        width, height = req['frame']
        for i in range(req['first'], req['last']+1):
            if mode == 'partial' and i == 10:
                continue
            mask = Image.new('LA', (width//2, height//2), (255,255))
            alpha = mask.getchannel('A')
            # A moving silhouette occludes only a lower part of the second line.
            # Require stable, readable upper glyphs, genuine foreground/background.
            draw = ImageDraw.Draw(alpha)
            if mode == 'overlap':
                draw.rectangle((0, 0, width//2-1, height//2-8), fill=0)
            else:
                shift = i % 3 - 1
                draw.rectangle(((x+w*.25)/2+shift, (y+h*.72)/2,
                                (x+w*.75)/2+shift, height//2), fill=0)
            mask.putalpha(alpha)
            mask.save(folder/f'{i:05d}.png')
        if mode == 'corrupt':
            (folder/'00010.png').write_bytes(b'bad')
        return BehindDecision(dir=str(folder), first=req['first'], last=req['last'], dy=0)
    return run


def test_model_cannot_request_depth():
    with pytest.raises(ValidationError):
        EditorialScene(start=0, end=2, template='hero', headline='Новый проект', behind=True)


@pytest.mark.parametrize('mode,success', [('full',True),('partial',False),('corrupt',False),('overlap',False),('failure',False)])
def test_backend_plans_depth_only_after_all_frame_validation(tmp_path, mode, success):
    plan, track, cfg = fixture(tmp_path)
    calls=[]
    assert attach_editorial_depth(plan, Path(plan.video), tmp_path, cfg=cfg, track=track,
                                  runner=runner_factory(calls,mode)) is success
    assert len(calls)==1
    data=plan.to_dict()
    assert data['editorial_scenes'][0]['behind'] is success
    assert plan.editorial_scenes[0].behind is False  # EDL & model untouched
    if success:
        assert len(data['blocks'])==1 and data['blocks'][0]['editorial_mask_only'] is True
        assert data['blocks'][0]['behind']['first']==0 and data['blocks'][0]['behind']['last']==29
        assert len(list(Path(data['blocks'][0]['behind']['dir']).glob('*.png')))==30
        # No caption block is inserted in Python; persisted replay safely drops depth.
        assert not plan.blocks
        assert RenderPlan.from_dict(data).to_dict()['editorial_scenes'][0]['behind'] is False
    else:
        assert not data['blocks'] and plan.editorial_depth is None
    assert not attach_editorial_depth(plan, Path(plan.video), tmp_path, cfg=cfg, track=track,
                                      runner=runner_factory(calls,mode))
    assert len(calls)==1


def test_missing_mask_asset_falls_back_at_staging(tmp_path):
    from src.pipeline.render import prepare_assets
    plan, track, cfg = fixture(tmp_path)
    assert attach_editorial_depth(plan, Path(plan.video), tmp_path, cfg=cfg, track=track,
                                  runner=runner_factory([], 'full'))
    (Path(plan.editorial_depth.dir)/'00010.png').unlink()
    staged = prepare_assets(deepcopy(plan), tmp_path/'staged', cfg=cfg)
    assert staged.to_dict()['editorial_scenes'][0]['behind'] is False
    assert staged.to_dict()['blocks']==[]


@pytest.mark.parametrize('case', ['disabled','not_hero','normal','no_track','fps','group','transition','long'])
def test_non_candidate_never_segments(tmp_path,case):
    plan, track, cfg = fixture(tmp_path)
    if case=='disabled': cfg=cfg.model_copy(update={'editorial_enabled':False})
    if case=='not_hero': plan.editorial_scenes=[EditorialScene(start=0,end=2,template='cards',headline='Новый проект')]
    if case=='normal': plan.preset={'name':'pulse'}
    if case=='no_track': track=None
    if case=='fps': track.fps=24
    if case=='group': track.group=True
    if case=='transition': plan.meta['cuts']=[{'at':.5,'frames':5,'kind':'punch'}]
    if case=='long': plan.editorial_scenes=[EditorialScene(start=0,end=3.9,template='hero',headline='Новый проект')]
    calls=[]
    assert not attach_editorial_depth(plan, Path(plan.video), tmp_path,cfg=cfg,track=track,runner=runner_factory(calls,'full'))
    assert not calls


def test_partial_backend_span_does_not_enable_flag(tmp_path):
    from src.core.render_plan import PlanBehind
    plan, _, _ = fixture(tmp_path)
    plan.editorial_depth = PlanBehind(str(tmp_path),0,28)
    assert plan.to_dict()['editorial_scenes'][0]['behind'] is False
    assert plan.to_dict()['blocks'] == []
