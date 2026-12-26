"""Generate and verify backend-issued render requests for original moving masks.

No real person, no provider/model calls, no credentials. The Python attach
boundary gets a deterministic synthetic runner; Remotion receives only the
production RenderPlan serialization and prepare_assets output. Four 3s clips
cover full depth, foreground, unavailable segmentation, and lost mask asset.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from src.core.behind import BehindDecision
from src.core.config import Settings
from src.core.editorial import EditorialScene
from src.core.preset import load_preset
from src.core.render_plan import RenderPlan
from src.core.track import FaceTrack, TrackPoint
from src.pipeline.editorial_depth import attach_editorial_depth
from src.pipeline.render import RenderRequest, _request_payload, prepare_assets

BASE = Path('.proof-assets/depth').resolve()
OUT = Path('.proof-output').resolve()
W, H, FPS, DURATION = 540, 960, 24, 3
NAMES = ('foreground', 'masked', 'missing', 'partial')
CHECK_FRAMES = (16, 30, 45)


def ffmpeg(*args):
    subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', *map(str,args)],check=True,timeout=90)


def produce_fixture(req, folder, frames):
    """Moving geometric portrait, with exact source and alpha geometry."""
    x,y,w,h=req['big']
    for index in range(FPS*DURATION):
        shift=round(3*np.sin(index*.21))
        left=round(x+w*.25)+shift; right=round(x+w*.75)+shift
        top=round(y+h*.72)
        # This is the same silhouette in both video and mask, deliberately
        # intersecting the lower headline line without touching its upper half.
        alpha=Image.new('L',(W,H)); m=ImageDraw.Draw(alpha)
        m.rounded_rectangle((left,top,right,top+194),radius=14,fill=255)
        m.rounded_rectangle((left+25,top+158,right-25,top+240),radius=12,fill=255)
        m.rounded_rectangle((left-55,top+215,right+55,H+100),radius=30,fill=255)
        back=Image.new('RGB',(W,H),'#E8DFD6');d=ImageDraw.Draw(back)
        d.rectangle((0,400,W,H),fill='#D4C7BC'); d.ellipse((-120,260,380,760),fill='#DED4CA')
        person=Image.new('RGB',(W,H),'#383746');d=ImageDraw.Draw(person)
        d.rounded_rectangle((left,top,right,top+194),radius=14,fill='#D89D75')
        d.rounded_rectangle((left,top,right,top+46),radius=14,fill='#4A3733')
        d.rounded_rectangle((left+25,top+158,right-25,top+240),radius=12,fill='#C48765')
        for eye in (left+34,right-34):d.ellipse((eye-4,top+75,eye+4,top+83),fill='#2D2730')
        d.arc((left+42,top+95,right-42,top+143),0,180,fill='#884B43',width=2)
        im=Image.composite(person,back,alpha);im.save(frames/f'{index:05}.png')
        if req['first']<=index<=req['last']:
            mask=Image.new('LA',(W//2,H//2),(255,255));inv=Image.fromarray(255-np.asarray(alpha));mask.putalpha(inv.resize(mask.size,Image.Resampling.BILINEAR));mask.save(folder/f'{index:05}.png')
    ffmpeg('-framerate',FPS,'-i',frames/'%05d.png','-c:v','libx264','-preset','veryfast','-crf','18','-pix_fmt','yuv420p',BASE/'source.mp4')


def generate():
    BASE.mkdir(parents=True,exist_ok=True);OUT.mkdir(exist_ok=True)
    for item in ('work-full','work-missing','assets-foreground','assets-masked','assets-missing','assets-partial','frames','partial-masks'):
        folder=BASE/item;folder.mkdir(exist_ok=False)
    cfg=Settings(_env_file=None,editorial_enabled=True,editorial_qa_enabled=False,visuals_enabled=True,matte_enabled=True)
    scene=EditorialScene(start=0,end=2.8,template='hero',headline='Новый проект',accent='rose',placement='top')
    plan=RenderPlan(version=1,fps=FPS,width=W,height=H,duration=DURATION,video=str(BASE/'source.mp4'),
                    preset=load_preset('editorial-pop').scaled(H).model_dump(mode='json'),editorial_scenes=[scene])
    track=FaceTrack(fps=FPS,points=[TrackPoint(f=i,cx=.5,cy=.24,h=.16,conf=.96) for i in range(FPS*DURATION)])
    report={}
    requests=[]
    def runner(req,timeout):
        assert 0<timeout<=45
        requests.append(req);produce_fixture(req,Path(req['out_dir']),BASE/'frames')
        return BehindDecision(dir=req['out_dir'],first=req['first'],last=req['last'],dy=0)
    def missing_runner(req,timeout):
        assert timeout<=45
        return BehindDecision(reason='synthetic: unavailable segmentation')
    masked=deepcopy(plan)
    assert attach_editorial_depth(masked,Path(plan.video),BASE/'work-full',cfg=cfg,track=track,runner=runner)
    assert len(requests)==1 and masked.editorial_depth is not None
    (BASE/'geometry.json').write_text(json.dumps(requests[0]))
    missing=deepcopy(plan)
    assert not attach_editorial_depth(missing,Path(plan.video),BASE/'work-missing',cfg=cfg,track=track,runner=missing_runner)
    partial=deepcopy(masked);partial_folder=BASE/'partial-masks'
    for item in Path(masked.editorial_depth.dir).glob('*.png'):
        if item.name!='00030.png':shutil.copy2(item,partial_folder/item.name)
    partial.editorial_depth.dir=str(partial_folder)
    for name,variant in zip(NAMES,(plan,masked,missing,partial)):
        assets=BASE/f'assets-{name}'
        staged=prepare_assets(deepcopy(variant),assets,cfg=cfg)
        packed=staged.to_dict();expected=name=='masked'
        assert packed['editorial_scenes'][0]['behind'] is expected
        assert variant.editorial_scenes[0].behind is False
        blocks=[b for b in packed['blocks'] if b.get('editorial_mask_only')]
        assert len(blocks)==int(expected)
        report[name]={'behind':expected,'mask_only_blocks':len(blocks),'frame_count':(blocks[0]['behind']['last']-blocks[0]['behind']['first']+1) if blocks else 0}
        req=RenderRequest(plan=staged,out=OUT/f'{name}.mp4',assets_dir=assets,job_key=f'depth-proof-{name}',concurrency=1,crf=20,x264_preset='veryfast')
        payload=_request_payload(req)
        (BASE/f'{name}.json').write_text(payload,encoding='utf-8')
        # Preserve renderer-input evidence, not source/mask paths or secrets.
        (OUT/f'{name}.json').write_text(json.dumps({'plan':json.loads(payload)['plan'], 'expected_depth':expected},ensure_ascii=False,indent=2),encoding='utf-8')
    (OUT/'plan-checks.json').write_text(json.dumps(report,indent=2))
    print(json.dumps(report,indent=2))


def frame(path,index):
    data=subprocess.check_output(['ffmpeg','-hide_banner','-loglevel','error','-i',str(path),'-vf',f'select=eq(n\\,{index})','-frames:v','1','-pix_fmt','rgb24','-f','rawvideo','-'],timeout=45)
    assert len(data)==W*H*3,(path,index,len(data));return np.frombuffer(data,dtype=np.uint8).reshape(H,W,3)


def verify():
    geometry=json.loads((BASE/'geometry.json').read_text());x,y,w,h=geometry['big']
    report={'synthetic':True,'rendered':{},'checks':[]}
    labels={'foreground':'FOREGROUND','masked':'FULL LOCAL MASK','missing':'MISSING / FOREGROUND','partial':'PARTIAL / FOREGROUND'}
    sheet=Image.new('RGB',(len(CHECK_FRAMES)*W//2,len(NAMES)*(H//2+30)),'#20212A');draw=ImageDraw.Draw(sheet)
    for j,name in enumerate(NAMES):
        path=OUT/f'{name}.mp4'; assert path.is_file() and path.stat().st_size>4096
        meta=json.loads(subprocess.check_output(['ffprobe','-v','error','-select_streams','v:0','-show_entries','stream=width,height,duration','-of','json',str(path)],text=True));v=meta['streams'][0]
        assert (v['width'],v['height'])==(W,H) and abs(float(v['duration'])-DURATION)<.1
        report['rendered'][name]={'bytes':path.stat().st_size,'duration':float(v['duration'])}
        draw.text((10,j*(H//2+30)+6),labels[name],fill='white')
        for i,index in enumerate(CHECK_FRAMES):
            im=Image.fromarray(frame(path,index));sheet.paste(im.resize((W//2,H//2)),(i*W//2,j*(H//2+30)+30))
    for index in CHECK_FRAMES:
        front=frame(OUT/'foreground.mp4',index).astype('int16')
        full=frame(OUT/'masked.mp4',index).astype('int16')
        source=frame(BASE/'source.mp4',index).astype('int16')
        missing=frame(OUT/'missing.mp4',index).astype('int16'); partial=frame(OUT/'partial.mp4',index).astype('int16')
        # Fallback paths are foreground, with identical props and source.
        missing_mae=float(np.abs(front-missing).mean());partial_mae=float(np.abs(front-partial).mean())
        assert missing_mae<1.0 and partial_mae<1.0,(index,missing_mae,partial_mae)
        # Full mask changes real output; it retains the subject pixels where
        # the lower title intersects the subject (avoid the anti-aliased edge).
        matte=Image.open(BASE/'work-full/editorial-hero-masks'/f'{index:05}.png').getchannel('A').resize((W,H)).filter(ImageFilter.MaxFilter(9))
        visible=np.asarray(matte);yy,xx=np.ogrid[:H,:W];roi=(yy>=int(y))&(yy<int(y+h))&(xx>=int(x))&(xx<int(x+w))
        inside=roi&(visible<16);outside=roi&(visible>240)
        assert inside.sum()>40 and outside.sum()>100
        hidden_mae=float(np.abs(full-source)[inside].mean()); outside_changed=float(np.mean(np.abs(full-source)[outside].mean(axis=1)>25))
        assert hidden_mae<18.0,(index,hidden_mae)
        assert outside_changed>.015,(index,outside_changed)
        assert np.abs(full-front).mean()>.15
        report['checks'].append({'frame':index,'fallback_missing_mae':missing_mae,'fallback_partial_mae':partial_mae,'preserved_subject_mae':hidden_mae,'visible_title_fraction':outside_changed})
    sheet.save(OUT/'depth-contact.jpg',quality=90)
    (OUT/'render-checks.json').write_text(json.dumps(report,indent=2))
    print(json.dumps(report,indent=2))


if __name__=='__main__':
    {'generate':generate,'verify':verify}[sys.argv[1]]()
