"""Real openly licensed speech through the actual Cliply local pipeline.

The workflow downloads only the CC BY-SA 4.0 Wikitongues speech recording.
No provider calls, no AI music, no customer footage or production services.
"""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from pathlib import Path

from src.core.config import Settings, settings
from src.core.edl import Word
from src.core.options import JobOptions
from src.pipeline.asr import transcribe
from src.pipeline.director import direct
from src.pipeline.editorial import EditorialBudget, plan_editorial
from src.pipeline.job import JobError, process_video
from src.pipeline.probe import probe

BASE=Path('.speech-proof-work').resolve()
OUT=Path('.proof-output').resolve()
SOURCE=BASE/'source.webm'
CREDIT='WIKITONGUES: Mckensie speaking English — Bogreudell / Wikitongues, July 2018. Original: https://commons.wikimedia.org/wiki/File:WIKITONGUES-_Mckensie_speaking_English.webm . License: Creative Commons Attribution-ShareAlike 4.0 International, https://creativecommons.org/licenses/by-sa/4.0/ . Changes: excerpt, portrait reframing, pause cuts, captions, editorial typography and local audio normalization. Adaptation licensed CC BY-SA 4.0. No music added.'


def ffmpeg(*args,timeout=150):
    subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y',*map(str,args)],check=True,timeout=timeout)


async def choose_window(words, duration, cfg):
    """Choose a 30–45s complete-sentence excerpt, using transcript evidence.

    Score each valid excerpt using the exact deterministic planner, not a
    manual invented headline. The full process_video still transcribes the
    selected input independently. If none fits, retain the longest safe
    complete-sentence excerpt and show explicitly if no scene is generated.
    """
    stops=[i for i,w in enumerate(words) if w.text.endswith(('.', '?', '!'))]
    starts=[0]+[i+1 for i in stops if i+1<len(words)]
    options=[]
    for i in starts:
        start=max(0.,words[i].start-.20)
        for j in stops:
            if j<i:continue
            end=min(duration,words[j].end+.18)
            if not 30<=end-start<=45:continue
            selected=[Word(idx=k,text=w.text,start=max(0.,w.start-start),end=min(end-start,w.end-start),prob=w.prob)
                      for k,w in enumerate(words[i:j+1])]
            try:
                edl=await direct(selected,end-start,llm=None,language='en',preset='editorial-pop',cfg=cfg)
                budget=EditorialBudget(max_cost_usd=0)
                scenes=await plan_editorial(edl,llm=None,cfg=cfg,apply_cuts=True,budget=budget)
                options.append((len(scenes),-start,end-start,start,end))
            except ValueError:
                continue
    if options:
        n,_,_,start,end=max(options)
        return start,end,n
    return 0.,min(duration,42.),0


async def main():
    OUT.mkdir(exist_ok=True)
    assert SOURCE.is_file()
    assert settings.asr_backend=='faster_whisper' and settings.whisper_device=='cpu'
    cfg=Settings(_env_file=None, editorial_enabled=True, editorial_qa_enabled=False,
                 editorial_max_cost_usd=0, asr_backend='faster_whisper',
                 whisper_model='small', whisper_language='en', whisper_device='cpu',whisper_compute_type='int8',
                 render_backend='remotion',render_mode='browser', render_width=540,render_height=960,render_fps=24,
                 render_concurrency=2,render_x264_preset='veryfast',render_crf=21,ffmpeg_threads=2,
                 crop_sample_fps=3.0,output_fps=0, voice_ai='off', broll_enabled=False,visuals_enabled=True,
                 matte_enabled=True, audio_post_enabled=True,asr_fix_by_audio=False,
                 vision_api_key='',anthropic_api_key='',openai_api_key='',openai_asr_api_key='')
    info=probe(SOURCE)
    assert info.has_audio and info.duration>=61
    analysis=await asyncio.to_thread(transcribe,SOURCE)
    assert analysis.backend=='faster_whisper' and analysis.language=='en', (analysis.backend,analysis.language)
    assert len(analysis.words)>=50, len(analysis.words)
    start,end,expected=await choose_window(analysis.words,info.duration,cfg)
    print(f'Open-license recorded speech: {len(analysis.words)} recognized words; excerpt {start:.3f} to {end:.3f}, preselection plan scenes={expected}',flush=True)
    clip=BASE/'excerpt.mp4'
    ffmpeg('-ss',f'{start:.3f}','-i',SOURCE,'-t',f'{end-start:.3f}','-map','0:v:0','-map','0:a:0',
           '-vf','fps=24','-c:v','libx264','-preset','veryfast','-crf','18','-pix_fmt','yuv420p','-c:a','aac','-b:a','128k',clip)
    opts=JobOptions(cut=True,sfx=False,broll=False,music=False,backdrop=False,studio=False,title=False,visuals=True,
                    tracking=True,smooth=False,transitions=False,progress=False,grade=True,camera=True)
    async def progress(stage,share):
        # Avoid a line per rendered frame.
        print(f'Cliply {stage} {round(share*100)}%',flush=True) if int(share*100)%10==0 or share==1 else None
    result=await process_video(clip,BASE/'job',preset='editorial-pop',cfg=cfg,llm=None,
                               options=opts,cut_pauses=True,vertical=True,keep_work=True,progress=progress)
    media=probe(result.output)
    assert media.has_audio and media.width==540 and media.height==960 and media.duration>=20
    assert result.asr.backend=='faster_whisper' and len(result.asr.words)>=25
    assert result.edl_from_llm is False and not result.llm_report
    assert result.editorial is not None and result.editorial['budget']['calls']=={'planning':0,'qa':0}
    plan=json.loads((BASE/'job'/'plan.json').read_text())
    # Full rendering path, including actual local ASR/director/plan and
    # optional matte eligibility. No external keys or model provider used.
    assert len(plan.get('editorial_scenes',[]))==result.editorial['scenes']
    output=OUT/'Cliply-Editorial-Open-Speech.mp4'
    ffmpeg('-i',result.output,'-c','copy','-metadata','title','Cliply Editorial Pop — Wikitongues open speech excerpt',
           '-metadata','artist','Bogreudell / Wikitongues','-metadata','comment',CREDIT,'-movflags','+faststart',output)
    final=probe(output);assert final.has_audio and abs(final.duration-media.duration)<.10
    # Audio is original speech processed locally; no music insertion or paid tool.
    loud=subprocess.run(['ffmpeg','-hide_banner','-nostats','-i',str(output),'-af','ebur128=peak=true','-vn','-f','null','-'],text=True,capture_output=True,timeout=45,check=True)
    loud_summary=loud.stderr.rsplit('Summary:',1)[-1].strip()
    (OUT/'attribution.txt').write_text(CREDIT+'\n',encoding='utf-8')
    report={'source_title':'WIKITONGUES: Mckensie speaking English','source_url':'https://commons.wikimedia.org/wiki/File:WIKITONGUES-_Mckensie_speaking_English.webm','license':'CC BY-SA 4.0','source_duration_s':info.duration,'excerpt_start_s':round(start,3),'excerpt_end_s':round(end,3),'input_duration_s':result.info.duration,'out_duration_s':final.duration,'width':final.width,'height':final.height,'fps':final.fps,'audio':final.has_audio,'asr_backend':result.asr.backend,'asr_model':result.asr.model,'language':result.asr.language,'words':len(result.asr.words),'caption_blocks':len(result.edl.captions),'cuts_dropped':sum(not c.kept for c in result.edl.cuts),'editorial':result.editorial,'plan_scenes':plan.get('editorial_scenes',[]),'local_mask_enabled':any(s.get('behind') for s in plan.get('editorial_scenes',[])),'director':'deterministic fallback','paid_provider_calls':0,'timings':result.timings,'audio_loudness':loud_summary,'output_bytes':output.stat().st_size}
    # Negative control: generated silent source (no song or performer). The
    # same process_video path must refuse instead of creating invented words.
    silent=BASE/'silent.mp4'
    ffmpeg('-f','lavfi','-i','color=c=white:s=320x568:r=24:d=6','-f','lavfi','-i','anullsrc=r=48000:cl=mono','-t','6','-c:v','libx264','-pix_fmt','yuv420p','-c:a','aac',silent)
    try:
        await process_video(silent,BASE/'silent-job',preset='editorial-pop',cfg=cfg,llm=None,options=opts)
    except JobError as exc:
        report['silence_control']=exc.code
        assert exc.code=='no_speech',exc.code
    else:
        report['silence_control']='unexpected_render'
        raise RuntimeError('Silence was not rejected')
    (OUT/'metrics.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    ffmpeg('-i',output,'-vf',f'fps=1/{max(1,final.duration/6):.2f},scale=270:480,tile=3x2','-frames:v','1',OUT/'contact.jpg')
    print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)

if __name__=='__main__':
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(name)s %(message)s')
    asyncio.run(main())
