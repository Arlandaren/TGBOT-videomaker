"""Three-way same-source, same-excerpt actual local ASR/editor/render comparison."""
from __future__ import annotations
import asyncio, json, logging, subprocess, sys
from pathlib import Path

CREDIT=('WIKITONGUES: Mckensie speaking English — Bogreudell / Wikitongues, July 2018. '
        'Original: https://commons.wikimedia.org/wiki/File:WIKITONGUES-_Mckensie_speaking_English.webm . '
        'License: https://creativecommons.org/licenses/by-sa/4.0/ (CC BY-SA 4.0). '
        'Changes: excerpt, portrait framing, pause cuts, subtitles, optional editorial graphics and local audio normalization. Adaptation CC BY-SA 4.0. No music added.')
START,DURATION=8.7,43.88

def ffmpeg(*args,timeout=180):
    subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y',*map(str,args)],check=True,timeout=timeout)

async def render(variant,source,out):
    from src.core.config import Settings,settings
    from src.core.options import JobOptions
    from src.pipeline.job import process_video
    from src.pipeline.probe import probe
    from src.core.preset import load_preset
    out.mkdir(parents=True,exist_ok=True)
    work=Path('.quality-work').resolve();work.mkdir(exist_ok=True)
    clip=work/'excerpt.mp4'
    ffmpeg('-ss',f'{START:.2f}','-i',source,'-t',f'{DURATION:.2f}','-map','0:v:0','-map','0:a:0','-vf','fps=24','-c:v','libx264','-preset','veryfast','-crf','18','-pix_fmt','yuv420p','-c:a','aac','-b:a','128k',clip)
    cfg=Settings(_env_file=None,editorial_enabled=(variant!='production'),editorial_qa_enabled=False,
                 editorial_max_cost_usd=0,asr_backend='faster_whisper',whisper_model='small',whisper_language='en',whisper_device='cpu',whisper_compute_type='int8',
                 render_backend='remotion',render_mode='browser',render_width=540,render_height=960,render_fps=24,render_concurrency=2,render_x264_preset='veryfast',render_crf=21,ffmpeg_threads=2,
                 crop_sample_fps=3.,output_fps=0,voice_ai='off',broll_enabled=False,visuals_enabled=True,matte_enabled=True,audio_post_enabled=True,asr_fix_by_audio=False,
                 fal_api_key='',anthropic_api_key='',openai_api_key='',openai_asr_api_key='')
    assert settings.asr_backend=='faster_whisper' and settings.whisper_device=='cpu'
    preset=cfg.default_preset if variant=='production' else 'editorial-pop'
    # All three compare the same no-provider settings, not production's paid
    # model/generation mode. Keep original recorded speech; no sfx/music.
    opts=JobOptions(cut=True,sfx=False,broll=False,music=False,backdrop=False,studio=False,title=False,visuals=True,tracking=True,smooth=False,transitions=False,progress=False,grade=True,camera=True)
    r=await process_video(clip,work/'job',preset=preset,cfg=cfg,llm=None,options=opts,cut_pauses=True,vertical=True,keep_work=True)
    media=probe(r.output)
    assert media.has_audio and (media.width,media.height)==(540,960) and media.duration>=20
    assert r.asr.backend=='faster_whisper' and not r.edl_from_llm and not r.llm_report
    plan=json.loads((work/'job'/'plan.json').read_text());scenes=plan.get('editorial_scenes') or []
    editorial=getattr(r,'editorial',None)
    if editorial:
        assert editorial['budget']['calls']=={'planning':0,'qa':0} and editorial['budget']['actual_usd']==0
    dst=out/f'{variant}.mp4'
    ffmpeg('-i',r.output,'-c','copy','-metadata',f'title=Cliply quality comparison: {variant}','-metadata','artist=Bogreudell / Wikitongues','-metadata',f'comment={CREDIT}','-movflags','+faststart',dst)
    media=probe(dst);assert media.has_audio
    loud=subprocess.run(['ffmpeg','-hide_banner','-nostats','-i',str(dst),'-af','ebur128=peak=true','-vn','-f','null','-'],text=True,capture_output=True,timeout=45,check=True)
    rev=subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()
    report={'variant':variant,'commit':rev,'preset':preset,'input_start':START,'input_duration':r.info.duration,'output_duration':media.duration,'width':media.width,'height':media.height,'fps':media.fps,
      'audio':media.has_audio,'asr':r.asr.backend,'model':r.asr.model,'language':r.asr.language,'words':len(r.asr.words),'captions':len(r.edl.captions),'dropped_cuts':sum(not c.kept for c in r.edl.cuts),'editorial':editorial,'scenes':scenes,'local_mask':any(s.get('behind') for s in scenes),'timings':r.timings,'paid_provider_calls':0,'audio_loudness':loud.stderr.rsplit('Summary:',1)[-1].strip(),'bytes':dst.stat().st_size}
    (out/'metrics.json').write_text(json.dumps(report,ensure_ascii=False,indent=2));(out/'attribution.txt').write_text(CREDIT+'\n')
    print(json.dumps(report,ensure_ascii=False,indent=2))


def compare(inputs,out):
    from PIL import Image,ImageDraw,ImageFont
    names=('production','editorial-v1','quality-v2')
    paths={name:inputs/f'editorial-quality-{name}' for name in names}
    metrics={name:json.loads((paths[name]/'metrics.json').read_text()) for name in names}
    for name in names:
        m=metrics[name];assert m['paid_provider_calls']==0 and m['audio'] and (m['width'],m['height'])==(540,960)
        assert abs(m['input_start']-START)<.01 and abs(m['input_duration']-DURATION)<.12
    scenes=metrics['quality-v2']['scenes']
    candidates=[round((s['start']+s['end'])/2,2) for s in scenes]
    selected=candidates+[round(metrics['quality-v2']['output_duration']*.37,2)]
    if not candidates:selected=[2.,12.,24.,35.]
    if len(selected)>4:selected=selected[:4]
    out.mkdir(exist_ok=True)
    sheet=Image.new('RGB',(270*3,480*len(selected)+42),'#191B23');d=ImageDraw.Draw(sheet)
    titles=('CURRENT PROD / NO PROVIDER','EDITORIAL V1 / NO PROVIDER','QUALITY V2 / NO PROVIDER')
    for col,t in enumerate(titles):d.text((col*270+5,12),t,fill='white')
    for row,t in enumerate(selected):
        for col,name in enumerate(names):
            time=min(t,max(0.,metrics[name]['output_duration']-.25));dst=out/f'{name}-{row}.jpg'
            ffmpeg('-ss',time,'-i',paths[name]/f'{name}.mp4','-frames:v','1','-vf','scale=270:480',dst)
            im=Image.open(dst).convert('RGB');sheet.paste(im,(col*270,42+row*480))
            d.text((col*270+6,48+row*480),f'{time:.2f}s',fill='#FFFFFF',stroke_width=1,stroke_fill='#171717')
            dst.unlink()
    sheet.save(out/'quality-comparison.jpg',quality=92)
    # Structural gate only; human inspection remains required for visual taste.
    meaningful=2<=len(scenes)<=3 and any(s['template']=='cards' and s.get('items') for s in scenes) and all(not any(x in s['headline'].casefold() for x in ('my pitch','basically','you know')) for s in scenes)
    comparison={'variants':metrics,'sample_times_s':selected,'same_source_excerpt':True,'paid_model_production_not_compared':True,'structural_quality_gate':meaningful,'human_visual_review_required':True}
    (out/'comparison.json').write_text(json.dumps(comparison,ensure_ascii=False,indent=2));(out/'attribution.txt').write_text(CREDIT+'\n')
    print(json.dumps(comparison,ensure_ascii=False,indent=2))

if __name__=='__main__':
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(name)s %(message)s')
    if sys.argv[1]=='compare':compare(Path(sys.argv[2]),Path(sys.argv[3]))
    else:asyncio.run(render(sys.argv[1],Path(sys.argv[2]).resolve(),Path(sys.argv[3]).resolve()))
