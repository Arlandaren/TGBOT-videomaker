"""Прогон не имеет права занимать event loop воркера на минуты.

`process_video` — корутина, но внутри неё ffmpeg, Whisper и YuNet работают
синхронно. Пока такой этап идёт, loop стоит: не ставится пульс задачи
(`worker.tasks.heartbeat`), не доходит SIGTERM от выкладки — и systemd
добивает воркер SIGKILL'ом на середине ролика, оставляя задачу висеть
в RUNNING. Ровно та авария, которую потом разбирает сторож.

Проверка простая: тяжёлый этап обязан выполняться НЕ в том потоке, где
крутится loop. Внутри рабочего потока `asyncio.get_running_loop()` кидает
RuntimeError — это и есть признак.
"""

from __future__ import annotations

import asyncio
import shutil
import threading
import time
from pathlib import Path

import pytest

from src.core.config import Settings
from src.core.edl import EDL, CaptionBlock, CaptionWord, Cut, Word
from src.pipeline.probe import MediaInfo

HEAVY = [
    "transcribe",      # Whisper, минуты
    "voice_clip",      # ffmpeg, секунды
    "apply_cuts",      # ffmpeg, минуты
    "autocrop",        # YuNet + ffmpeg, минуты
    "probe",           # ffprobe по большому файлу
    "is_playable",     # он же
    "_measure_luma",   # ffmpeg, секунды
]


def on_the_loop() -> bool:
    """Правда, если вызов идёт в потоке с работающим loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def info_of() -> MediaInfo:
    return MediaInfo(
        path="—", duration=12.0, width=1080, height=1920, fps=30.0, has_audio=True,
        audio_channels=2, audio_rate=48000, rotation=0, video_codec="h264", bitrate=0,
    )


async def fake_rerender_audit(*, user_id, **kwargs):
    assert user_id == 42


def edl_of() -> EDL:
    words = [Word(idx=i, text=f"сл{i}", start=i * 0.5, end=i * 0.5 + 0.4) for i in range(8)]
    return EDL(
        preset="pulse",
        source_duration=12.0,
        words=words,
        cuts=[Cut(src_in=0.0, src_out=12.0, reason="keep", framing="tight")],
        captions=[
            CaptionBlock(words=[CaptionWord(word_idx=w.idx) for w in words[:4]]),
            CaptionBlock(words=[CaptionWord(word_idx=w.idx) for w in words[4:]]),
        ],
    )


@pytest.fixture
def harness(tmp_path, monkeypatch):
    """Подменяет все тяжёлые этапы двойниками, которые запоминают, где их
    вызвали. Двойник делает минимум работы — тест про поток, а не про монтаж."""
    edl = edl_of()
    seen: dict[str, bool] = {}
    src = tmp_path / "src.mp4"
    src.write_bytes(b"\0" * 1024)

    def note(name: str):
        def mark() -> None:
            seen[name] = on_the_loop()
        return mark

    def fake_transcribe(*a, **k):
        from src.pipeline.asr import ASRResult

        note("transcribe")()
        return ASRResult(words=list(edl.words), language="ru", backend="test", model="—")

    def fake_apply_cuts(e, s, d, **k):
        note("apply_cuts")()
        shutil.copy2(s, d)

    def fake_autocrop(s, d, **k):
        note("autocrop")()
        shutil.copy2(s, d)
        return d

    def fake_probe(*a, **k):
        note("probe")()
        return info_of()

    async def fake_direct(*a, **k):
        return edl

    async def fake_metadata(*a, **k):
        return None

    async def fake_clean(words, **k):
        # Подменён, чтобы тест не ходил в сеть: смысл проверки — поток, в
        # котором считается ГОЛОС для корректора, а не сам корректор.
        return list(words), 0

    async def fake_render(plan, out, **k):
        out.write_bytes(b"\0" * 64)

    monkeypatch.setattr("src.pipeline.job.transcribe", fake_transcribe)
    monkeypatch.setattr("src.pipeline.job.apply_cuts", fake_apply_cuts)
    monkeypatch.setattr("src.pipeline.job.autocrop", fake_autocrop)
    monkeypatch.setattr("src.pipeline.job.probe", fake_probe)
    monkeypatch.setattr(
        "src.pipeline.job.is_playable", lambda *a, **k: (note("is_playable")(), True)[1]
    )
    monkeypatch.setattr(
        "src.pipeline.job.measure_bg_luma", lambda *a, **k: note("_measure_luma")()
    )
    monkeypatch.setattr(
        "src.pipeline.job.voice_clip", lambda *a, **k: (note("voice_clip")(), None)[1]
    )
    monkeypatch.setattr("src.pipeline.job.direct", fake_direct)
    monkeypatch.setattr("src.pipeline.job.make_metadata", fake_metadata)
    monkeypatch.setattr("src.pipeline.job.clean_transcript", fake_clean)
    monkeypatch.setattr("src.pipeline.job.arender_remotion", fake_render)
    return src, tmp_path / "work", seen


async def test_no_heavy_stage_runs_on_the_event_loop(harness):
    """Каждый тяжёлый этап — в рабочем потоке. Иначе пульс задачи не ставится
    и воркер не слышит SIGTERM ровно те минуты, когда это важнее всего."""
    from src.llm.client import LLMClient
    from src.pipeline.job import process_video

    src, work, seen = harness
    cfg = Settings(_env_file=None, audio_post_enabled=False, asr_fix_by_audio=True)

    class ReadyLLM(LLMClient):
        @property
        def ready(self) -> bool:
            return True

    await process_video(src, work, preset="pulse", cfg=cfg, llm=ReadyLLM())

    missing = [name for name in HEAVY if name not in seen]
    assert not missing, f"этап не вызвался — тест ничего про него не проверил: {missing}"
    on_loop = [name for name, loop in seen.items() if loop]
    assert not on_loop, f"этап занимает event loop воркера: {on_loop}"


async def test_the_rerender_leaves_the_loop_alone_too(tmp_path, monkeypatch):
    """Перерендер — второй путь того же пула `cpu`, и ffmpeg в нём тот же.

    Пульса у него нет (задача остаётся DONE, сторожу тут нечего освобождать), но
    SIGTERM от выкладки он обязан слышать так же, как основной прогон."""
    from types import SimpleNamespace

    from src.worker import tasks

    edl = edl_of()
    seen: dict[str, bool] = {}

    def note(name: str, out=None):
        def fn(*a, **k):
            seen[name] = on_the_loop()
            return out
        return fn

    async def fake_get_job(job_id):
        return SimpleNamespace(id="job-1", user_id=42, edl=edl.model_dump(), options={"cut": True})

    async def fake_fetch(job, dst):
        Path(dst).write_bytes(b"\0" * 1024)
        return Path(dst)

    async def fake_upload(path, key, **k):
        return key

    def fake_autocrop(s, d, **k):
        seen["autocrop"] = on_the_loop()
        shutil.copy2(s, d)
        return d

    def fake_cuts(e, s, d, **k):
        seen["apply_cuts"] = on_the_loop()
        shutil.copy2(s, d)

    async def fake_render(plan, out, **k):
        Path(out).write_bytes(b"\0" * 64)

    monkeypatch.setattr(tasks, "settings", Settings(_env_file=None, work_dir=tmp_path))
    monkeypatch.setattr(tasks.repo, "get_job", fake_get_job)
    monkeypatch.setattr(tasks.audit, "record", fake_rerender_audit)
    monkeypatch.setattr(tasks, "fetch_source", fake_fetch)
    monkeypatch.setattr(tasks.storage, "upload", fake_upload)
    monkeypatch.setattr("src.pipeline.probe.probe", note("probe", info_of()))
    monkeypatch.setattr("src.pipeline.cut.apply_cuts", fake_cuts)
    monkeypatch.setattr("src.pipeline.crop.autocrop", fake_autocrop)
    monkeypatch.setattr("src.pipeline.render.arender_remotion", fake_render)

    class FakeRedis:
        async def set(self, *a, **k):
            return None

    await tasks.rerender_job({"redis": FakeRedis()}, "job-1", "pulse")

    on_loop = [name for name, loop in seen.items() if loop]
    assert set(seen) >= {"probe", "apply_cuts", "autocrop"}, f"этапы не вызвались: {seen}"
    assert not on_loop, f"перерендер занимает event loop воркера: {on_loop}"


async def test_the_loop_keeps_breathing_while_a_stage_grinds(harness, monkeypatch):
    """То же самое, но с другой стороны: пока этап работает, loop успевает
    сделать свои дела. Это и есть то, чего ждут пульс и SIGTERM."""
    from src.pipeline.job import process_video

    src, work, _ = harness
    cfg = Settings(_env_file=None, audio_post_enabled=False)
    grinding = threading.Event()

    def slow_autocrop(s, d, **k):
        grinding.set()
        time.sleep(0.3)  # так же, как это делает ffmpeg: синхронно и глухо
        shutil.copy2(s, d)
        return d

    monkeypatch.setattr("src.pipeline.job.autocrop", slow_autocrop)

    beats = 0

    async def beat() -> None:
        nonlocal beats
        while True:
            await asyncio.sleep(0.02)
            beats += 1

    ticker = asyncio.create_task(beat())
    try:
        await process_video(src, work, preset="pulse", cfg=cfg)
    finally:
        ticker.cancel()

    assert grinding.is_set(), "медленный этап не вызвался"
    assert beats >= 5, f"loop стоял, пока работал этап: ударов {beats}"


# ------------------------------------------------------------ два видео


def split_doubles(harness, monkeypatch, *, top_seconds: float = 3.0):
    """Верхнее видео в обвязке: свой probe по имени файла и подменённая сборка
    кадра, которая запоминает, с чем её позвали."""
    src, work, seen = harness
    top = src.with_name("top.mp4")
    top.write_bytes(b"\0" * 1024)
    calls: dict[str, dict] = {}

    def fake_probe(path, *a, **k):
        seen["probe"] = on_the_loop()
        return info_of()  # у верхнего контейнер «длиной в ролик» — врёт, как mp4 с длинным звуком

    def fake_top_seconds(path):
        seen["top_video_seconds"] = on_the_loop()
        return top_seconds

    def fake_stage(bottom, top_src, dst, **k):
        seen["stage_split"] = on_the_loop()
        calls["stage_split"] = k
        shutil.copy2(bottom, dst)
        return Path(dst)

    async def no_broll(*a, **k):
        calls["broll"] = {}
        return 0

    monkeypatch.setattr("src.pipeline.job.probe", fake_probe)
    monkeypatch.setattr("src.pipeline.job.top_video_seconds", fake_top_seconds, raising=False)
    monkeypatch.setattr("src.pipeline.job.stage_split", fake_stage)
    monkeypatch.setattr("src.pipeline.job.broll_mod.plan_and_fetch", no_broll)
    return src, top, work, seen, calls


class ReadyLLM:
    """Модель «готова», чтобы b-roll в обычном прогоне точно позвался."""

    ready = True
    usages: list = []

    def report(self):
        return {}


async def test_split_job_skips_broll_and_stages_two_videos(harness, monkeypatch):
    from src.pipeline.job import process_video

    src, top, work, seen, calls = split_doubles(harness, monkeypatch)
    cfg = Settings(_env_file=None, audio_post_enabled=False, asr_fix_by_audio=False, broll_enabled=True)

    result = await process_video(src, work, preset="pulse", cfg=cfg, llm=ReadyLLM(), top_src=top)

    assert "broll" not in calls, "в режиме «Два видео» позвали подбор картинок"
    assert "autocrop" not in seen, "кадр собран обычным кропом, а не из двух видео"
    until = calls["stage_split"]["until"]
    # Верх меряется по видеодорожке (3 с), а не по контейнеру (12 с): иначе
    # кадр считался бы поделённым весь ролик, и верх замер бы на 3-й секунде.
    # Сам момент — граница блока субтитров, последняя до конца верхнего. Число
    # не зашито: границы двигает удержание блоков (`render_plan.held_start`).
    from src.core.render_plan import block_windows

    bounds = {x for window in block_windows(result.edl, cfg=cfg) for x in window}
    assert result.edl.split_until == until == max(b for b in bounds if b <= 3.0)
    assert 1.0 <= until <= 3.0
    assert seen["stage_split"] is False, "сборка кадра занимает event loop"
    assert seen["top_video_seconds"] is False, "замер верхнего видео занимает event loop"


async def test_pictures_are_fetched_while_the_video_is_cut_and_cropped(harness, monkeypatch):
    """GPT и генерация картинок (минута-полторы) идут одновременно с нарезкой
    и кропом, а не перед ними. Подбор картинок здесь ждёт, пока кроп
    начнётся: при прежнем порядке «картинки, потом нарезка» задача повисла бы."""
    import threading

    from src.pipeline.job import process_video

    src, work, seen = harness
    cropping = threading.Event()
    order: list[str] = []

    async def slow_broll(edl, *a, **k):
        order.append("broll:start")
        assert await asyncio.to_thread(cropping.wait, 5), "кроп не начался, пока подбирались картинки"
        order.append("broll:end")
        return 0

    def fake_autocrop(s, d, **k):
        order.append("autocrop")
        cropping.set()
        shutil.copy2(s, d)
        return d

    def fake_audio(edl, *a, **k):
        order.append("audio")

    monkeypatch.setattr("src.pipeline.job.broll_mod.plan_and_fetch", slow_broll)
    monkeypatch.setattr("src.pipeline.job.autocrop", fake_autocrop)
    monkeypatch.setattr("src.pipeline.job.build_audio", fake_audio)
    cfg = Settings(_env_file=None, audio_post_enabled=True, asr_fix_by_audio=False, broll_enabled=True)

    await process_video(src, work, preset="pulse", cfg=cfg, llm=ReadyLLM())

    assert order.index("autocrop") < order.index("broll:end")
    # Звук ставит эффекты на вставки — он обязан увидеть их готовыми.
    assert order.index("broll:end") < order.index("audio")


async def test_a_failed_cut_stops_the_background_gpt_chain(harness, monkeypatch):
    from src.pipeline.job import JobError, process_video

    src, work, seen = harness
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def endless_broll(edl, *a, **k):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return 0

    def broken_cut(e, s, d, **k):
        raise RuntimeError("ffmpeg упал")

    monkeypatch.setattr("src.pipeline.job.broll_mod.plan_and_fetch", endless_broll)
    monkeypatch.setattr("src.pipeline.job.apply_cuts", broken_cut)
    cfg = Settings(_env_file=None, audio_post_enabled=False, asr_fix_by_audio=False, broll_enabled=True)

    with pytest.raises((RuntimeError, JobError)):
        await process_video(src, work, preset="pulse", cfg=cfg, llm=ReadyLLM())
    await asyncio.wait_for(cancelled.wait(), 2)
    assert started.is_set()


async def test_a_job_without_top_is_built_as_before(harness, monkeypatch):
    from src.pipeline.job import process_video

    src, top, work, seen, calls = split_doubles(harness, monkeypatch)
    cfg = Settings(_env_file=None, audio_post_enabled=False, asr_fix_by_audio=False, broll_enabled=True)

    result = await process_video(src, work, preset="pulse", cfg=cfg, llm=ReadyLLM())

    assert "stage_split" not in calls and "autocrop" in seen
    assert result.edl.split_until is None


async def test_a_top_too_short_to_split_gives_an_ordinary_reel(harness, monkeypatch):
    from src.pipeline.job import process_video

    src, top, work, seen, calls = split_doubles(harness, monkeypatch, top_seconds=0.6)
    cfg = Settings(_env_file=None, audio_post_enabled=False, asr_fix_by_audio=False)

    result = await process_video(src, work, preset="pulse", cfg=cfg, top_src=top)

    assert result.edl.split_until is None
    assert "stage_split" not in calls and "autocrop" in seen


async def test_rerender_of_a_split_job_reuses_the_saved_switch(tmp_path, monkeypatch):
    """Перерендер не пересчитывает момент раскрытия: он берёт его из листа."""
    from types import SimpleNamespace

    from src.worker import tasks

    edl = edl_of()
    edl.split_until = 2.0
    got: dict = {}

    async def fake_get_job(job_id):
        return SimpleNamespace(id="job-1", user_id=42, edl=edl.model_dump(), options={"cut": True},
                               top_source_key="sources/job-1/top.mp4")

    async def fake_fetch(job, dst):
        Path(dst).write_bytes(b"\0" * 1024)
        return Path(dst)

    async def fake_upload(path, key, **k):
        return key

    def fake_stage(bottom, top_src, dst, **k):
        got.update(k, top=Path(top_src).name)
        shutil.copy2(bottom, dst)
        return Path(dst)

    def fake_cuts(e, s, d, **k):
        shutil.copy2(s, d)

    async def fake_render(plan, out, **k):
        Path(out).write_bytes(b"\0" * 64)

    monkeypatch.setattr(tasks, "settings", Settings(_env_file=None, work_dir=tmp_path))
    monkeypatch.setattr(tasks.repo, "get_job", fake_get_job)
    monkeypatch.setattr(tasks.audit, "record", fake_rerender_audit)
    monkeypatch.setattr(tasks, "fetch_source", fake_fetch)
    monkeypatch.setattr(tasks, "fetch_top_source", fake_fetch)
    monkeypatch.setattr(tasks.storage, "upload", fake_upload)
    monkeypatch.setattr("src.pipeline.probe.probe", lambda *a, **k: info_of())
    monkeypatch.setattr("src.pipeline.cut.apply_cuts", fake_cuts)
    monkeypatch.setattr("src.pipeline.split.stage_split", fake_stage)
    monkeypatch.setattr("src.pipeline.render.arender_remotion", fake_render)

    class FakeRedis:
        async def set(self, *a, **k):
            return None

    await tasks.rerender_job({"redis": FakeRedis()}, "job-1", "pulse")
    assert got.get("until") == 2.0 and got.get("top") == "top.mp4"


class RecordingRedis:
    """Redis-двойник перерендера: помнит, что записали и что стёрли."""

    def __init__(self) -> None:
        self.written: dict[str, dict] = {}
        self.deleted: list[str] = []

    async def set(self, key, value, **k):
        import json

        self.written[key] = json.loads(value)

    async def delete(self, key):
        self.deleted.append(key)


async def test_a_failed_rerender_tells_the_chat_and_frees_the_user(tmp_path, monkeypatch):
    """Перерендер, который не получился, обязан сказать об этом.

    Наблюдатель в чате читает только ключ прогресса, а в базе перерендер не
    живёт. Раньше ключ писался лишь на успехе: при любой поломке пользователь
    три часа смотрел на «Пересобираю…». Заодно снимается замок «один перерендер
    на пользователя» — иначе отказ запирал бы кнопки тем на час.
    """
    from types import SimpleNamespace

    from src.worker import tasks

    async def fake_get_job(job_id):
        return SimpleNamespace(
            id="job-1", user_id=7, edl=edl_of().model_dump(), options={"cut": True}
        )

    async def lost(job, dst):
        raise tasks.JobError("Исходный файл потерялся. Пришлите видео ещё раз.", "source_lost")

    monkeypatch.setattr(tasks, "settings", Settings(_env_file=None, work_dir=tmp_path))
    monkeypatch.setattr(tasks.repo, "get_job", fake_get_job)
    monkeypatch.setattr(tasks, "fetch_source", lost)
    redis = RecordingRedis()

    with pytest.raises(tasks.JobError):
        await tasks.rerender_job({"redis": redis}, "job-1", "glass")

    said = redis.written.get(tasks.progress_key("job-1:glass"))
    assert said is not None, "об отказе никто не узнал"
    assert said["stage"] == "failed" and said["error_code"] == "source_lost"
    assert tasks.rerender_lock_key(7) in redis.deleted, "замок пользователя остался висеть"


async def test_the_rerender_rebuilds_the_sound_and_measures_its_own_frame(tmp_path, monkeypatch):
    """Смена темы — это новый ролик целиком, а не только новые субтитры.

    Перерендер пропускал два шага основного прогона. Звуковой пост: ролик
    выходил без подложки и звуковых акцентов, с громкостью нарезки. Замер
    яркости фона: в листе оставалось число прошлого прогона, снятое под другим
    кропом и другой темой, и правило контраста красило текст по нему.
    """
    from types import SimpleNamespace

    from src.worker import tasks

    edl = edl_of()
    for block in edl.captions:
        block.bg_luma = 0.9  # замер прошлого прогона
    seen: dict = {}

    async def fake_get_job(job_id):
        return SimpleNamespace(
            id="job-1", user_id=7, edl=edl.model_dump(), options={"cut": True, "sfx": False}
        )

    async def fake_fetch(job, dst):
        Path(dst).write_bytes(b"\0" * 1024)
        return Path(dst)

    async def fake_upload(path, key, **k):
        return key

    def fake_copy(s, d, **k):
        shutil.copy2(s, d)
        return d

    def fake_audio(e, video, out, **k):
        seen["audio"] = {"video": Path(video).name, "on_loop": on_the_loop(), **k}
        return SimpleNamespace(path=Path(out))

    def fake_luma(e, video, **k):
        seen["luma"] = {"video": Path(video).name, "on_loop": on_the_loop()}
        for block in e.captions:
            block.bg_luma = None

    async def fake_render(plan, out, **k):
        seen["plan"] = plan
        Path(out).write_bytes(b"\0" * 64)

    monkeypatch.setattr(tasks, "settings", Settings(_env_file=None, work_dir=tmp_path))
    monkeypatch.setattr(tasks.repo, "get_job", fake_get_job)
    monkeypatch.setattr(tasks, "fetch_source", fake_fetch)
    monkeypatch.setattr(tasks.storage, "upload", fake_upload)
    monkeypatch.setattr("src.pipeline.probe.probe", lambda *a, **k: info_of())
    monkeypatch.setattr("src.pipeline.cut.apply_cuts", lambda e, s, d, **k: fake_copy(s, d))
    monkeypatch.setattr("src.pipeline.crop.autocrop", fake_copy)
    monkeypatch.setattr("src.pipeline.audio_post.build_audio", fake_audio)
    monkeypatch.setattr("src.pipeline.job.measure_bg_luma", fake_luma)
    monkeypatch.setattr("src.pipeline.render.arender_remotion", fake_render)
    redis = RecordingRedis()

    await tasks.rerender_job({"redis": redis}, "job-1", "glass")

    assert seen["audio"]["video"] == "cut.mp4", "звук считается по нарезке, как в основном прогоне"
    assert seen["audio"]["sfx"] is False, "галочка «звуки» из опций задачи потерялась"
    assert seen["audio"]["apply_cuts"] is True
    assert seen["plan"].audio and seen["plan"].audio.endswith("audio.wav")
    assert seen["luma"]["video"] == "vertical.mp4", "фон меряется по кадру ЭТОГО перерендера"
    assert not seen["audio"]["on_loop"] and not seen["luma"]["on_loop"]
    progress = redis.written[tasks.progress_key("job-1:glass")]
    assert progress["stage"] == "done"
    assert progress["duration_seconds"] >= 0
    assert tasks.rerender_lock_key(7) in redis.deleted


async def test_the_worker_hands_the_top_video_to_the_pipeline(tmp_path, monkeypatch):
    """Задача с верхним исходником доходит до пайплайна с ним."""
    from types import SimpleNamespace

    from src.worker import tasks

    job = SimpleNamespace(id="job-1", user_id=42, preset="pulse", options=None, source_local_path=None,
                          source_key="sources/job-1/source.mp4", top_source_key="sources/job-1/top.mp4",
                          edl=None)
    got: dict = {}

    async def fake_get_job(job_id):
        return job

    async def took(job_id, *, resume=False):
        return True

    async def noop(*a, **k):
        return None

    async def fake_fetch(j, dst):
        return Path(dst)

    async def fake_process_video(src, work, **k):
        got.update(k)
        raise tasks.JobError("стоп", "too_short")

    class FakeRedis:
        async def set(self, *a, **k):
            return None

        async def delete(self, *a, **k):
            return None

    monkeypatch.setattr(tasks, "settings", Settings(_env_file=None, work_dir=tmp_path))
    monkeypatch.setattr(tasks.repo, "get_job", fake_get_job)
    monkeypatch.setattr(tasks.repo, "mark_running", took)
    monkeypatch.setattr(tasks.repo, "update_job", noop)
    monkeypatch.setattr(tasks.repo, "mark_failed", noop)
    monkeypatch.setattr(tasks.repo, "refund_job", noop)
    monkeypatch.setattr(tasks, "fetch_source", fake_fetch)
    monkeypatch.setattr(tasks, "fetch_top_source", fake_fetch)
    monkeypatch.setattr(tasks, "process_video", fake_process_video)

    with pytest.raises(tasks.JobError):
        await tasks.process_job({"redis": FakeRedis()}, "job-1")
    assert got.get("top_src") is not None and Path(got["top_src"]).name == "top.mp4"


async def test_a_split_sheet_is_rebuilt_from_both_videos(harness, monkeypatch):
    """Ручная пересборка листа с разделением собирает тот же кадр из двух видео."""
    from src.pipeline.job import process_from_edl

    src, top, work, seen, calls = split_doubles(harness, monkeypatch)
    edl = edl_of()
    edl.split_until = 2.0
    cfg = Settings(_env_file=None, audio_post_enabled=False)

    await process_from_edl(src, work, edl, cfg=cfg, top_src=top)
    assert calls["stage_split"]["until"] == 2.0 and "autocrop" not in seen


async def test_a_split_sheet_without_the_top_video_is_refused(harness, monkeypatch):
    """Без верхнего видео субтитры встали бы на шов поверх обычного кадра."""
    from src.pipeline.job import JobError, process_from_edl

    src, top, work, seen, calls = split_doubles(harness, monkeypatch)
    edl = edl_of()
    edl.split_until = 2.0
    with pytest.raises(JobError) as err:
        await process_from_edl(src, work, edl, cfg=Settings(_env_file=None, audio_post_enabled=False))
    assert err.value.code == "source_lost"


# ------------------------------------------------------------ музыка из рилса


def _music_harness(tmp_path, monkeypatch, *, music_key, top_key=None, broken=False):
    """`process_job` до входа в пайплайн: что именно ему отдали."""
    from types import SimpleNamespace

    from src.worker import tasks

    job = SimpleNamespace(id="job-1", user_id=42, preset="pulse", options=None, source_local_path=None,
                          source_key="sources/job-1/source.mp4", top_source_key=top_key,
                          music_key=music_key, edl=None)
    got: dict = {}

    async def fake_get_job(job_id):
        return job

    async def took(job_id, *, resume=False):
        return True

    async def noop(*a, **k):
        return None

    async def fake_fetch(j, dst):
        Path(dst).write_bytes(b"video")
        return Path(dst)

    class FakeStorage:
        async def download(self, key, dst):
            if broken:
                raise FileNotFoundError(key)
            Path(dst).write_bytes(b"music:" + key.encode())

    async def fake_process_video(src, work, **k):
        got.update(k)
        if k.get("music_file") is not None:
            got["music_bytes"] = Path(k["music_file"]).read_bytes()
        raise tasks.JobError("стоп", "too_short")

    class FakeRedis:
        async def set(self, *a, **k):
            return None

        async def delete(self, *a, **k):
            return None

    monkeypatch.setattr(tasks, "settings", Settings(_env_file=None, work_dir=tmp_path))
    monkeypatch.setattr(tasks.repo, "get_job", fake_get_job)
    monkeypatch.setattr(tasks.repo, "mark_running", took)
    monkeypatch.setattr(tasks.repo, "update_job", noop)
    monkeypatch.setattr(tasks.repo, "mark_failed", noop)
    monkeypatch.setattr(tasks.repo, "refund_job", noop)
    monkeypatch.setattr(tasks, "fetch_source", fake_fetch)
    monkeypatch.setattr(tasks, "fetch_top_source", lambda j, dst: _maybe(fake_fetch, j, dst, top_key))
    monkeypatch.setattr(tasks, "storage", FakeStorage())
    monkeypatch.setattr(tasks, "process_video", fake_process_video)
    return tasks, FakeRedis, got


async def _maybe(fetch, job, dst, key):
    return await fetch(job, dst) if key else None


async def test_the_worker_hands_the_reel_music_to_the_pipeline(tmp_path, monkeypatch):
    tasks, FakeRedis, got = _music_harness(tmp_path, monkeypatch, music_key="sources/job-1/music.m4a")
    with pytest.raises(tasks.JobError):
        await tasks.process_job({"redis": FakeRedis()}, "job-1")
    assert got.get("music_file") is not None
    assert got["music_bytes"] == b"music:sources/job-1/music.m4a"
    assert Path(got["music_file"]).suffix == ".m4a"


async def test_a_split_job_gets_both_the_top_video_and_the_music(tmp_path, monkeypatch):
    """«Два видео» и музыка вместе: звук нижнего плюс трек, верх по-прежнему немой."""
    tasks, FakeRedis, got = _music_harness(
        tmp_path, monkeypatch, music_key="sources/job-1/music.m4a", top_key="sources/job-1/top.mp4"
    )
    with pytest.raises(tasks.JobError):
        await tasks.process_job({"redis": FakeRedis()}, "job-1")
    assert got.get("top_src") is not None
    assert got.get("music_file") is not None


async def test_a_lost_music_file_does_not_stop_the_reel(tmp_path, monkeypatch):
    tasks, FakeRedis, got = _music_harness(
        tmp_path, monkeypatch, music_key="sources/job-1/music.m4a", broken=True
    )
    with pytest.raises(tasks.JobError) as e:
        await tasks.process_job({"redis": FakeRedis()}, "job-1")
    assert e.value.code == "too_short", "до пайплайна не дошло — музыка уронила задачу"
    assert got.get("music_file") is None


async def test_a_job_without_music_gets_none(tmp_path, monkeypatch):
    tasks, FakeRedis, got = _music_harness(tmp_path, monkeypatch, music_key=None)
    with pytest.raises(tasks.JobError):
        await tasks.process_job({"redis": FakeRedis()}, "job-1")
    assert "music_file" in got and got["music_file"] is None


# ------------------------------------------------- перерендер сводит звук


def _rerender_harness(tmp_path, monkeypatch, *, music_key=None, mix_fails=False):
    from types import SimpleNamespace

    from src.pipeline.audio_post import AudioTrack
    from src.worker import tasks

    got: dict = {"mix": []}

    async def fake_get_job(job_id):
        return SimpleNamespace(id="job-1", user_id=42, edl=edl_of().model_dump(),
                               options={"cut": False, "sfx": False},
                               top_source_key=None, music_key=music_key)

    async def fake_fetch(job, dst):
        Path(dst).write_bytes(b"\0" * 1024)
        return Path(dst)

    class FakeStorage:
        async def download(self, key, dst):
            Path(dst).write_bytes(b"music")

        async def upload(self, path, key, **k):
            return key

        def key_for(self, *parts):
            return "/".join(parts)

    def fake_crop(src, dst, **k):
        shutil.copy2(src, dst)
        return Path(dst)

    def fake_mix(edl, video, out, **k):
        got["mix"].append(k)
        if k.get("music_file") is not None:  # рабочую папку перерендер потом убирает
            got["music_bytes"] = Path(k["music_file"]).read_bytes()
        if mix_fails:
            raise RuntimeError("ffmpeg упал")
        Path(out).write_bytes(b"wav")
        return AudioTrack(path=Path(out), duration=12.0)

    def fake_plan(edl, video, **k):
        got["audio_path"] = k.get("audio_path")
        return SimpleNamespace()

    async def fake_render(plan, out, **k):
        Path(out).write_bytes(b"\0" * 64)

    monkeypatch.setattr(tasks, "settings", Settings(_env_file=None, work_dir=tmp_path))
    monkeypatch.setattr(tasks.repo, "get_job", fake_get_job)
    monkeypatch.setattr(tasks.audit, "record", fake_rerender_audit)
    monkeypatch.setattr(tasks, "fetch_source", fake_fetch)
    monkeypatch.setattr(tasks, "storage", FakeStorage())
    monkeypatch.setattr("src.pipeline.probe.probe", lambda *a, **k: info_of())
    monkeypatch.setattr("src.pipeline.crop.autocrop", fake_crop)
    monkeypatch.setattr("src.pipeline.audio_post.build_audio", fake_mix)
    monkeypatch.setattr("src.core.render_plan.build_plan", fake_plan)
    monkeypatch.setattr("src.pipeline.render.arender_remotion", fake_render)

    class FakeRedis:
        async def set(self, *a, **k):
            return None

    return tasks, FakeRedis, got


async def test_the_rerender_mixes_the_sound_like_the_first_pass(tmp_path, monkeypatch):
    """Ролик в другой теме звучит как первый: громкость, эффекты — те же опции."""
    tasks, FakeRedis, got = _rerender_harness(tmp_path, monkeypatch)
    await tasks.rerender_job({"redis": FakeRedis()}, "job-1", "pulse")
    assert len(got["mix"]) == 1, "сведение в перерендере не позвали"
    mix = got["mix"][0]
    assert mix["apply_cuts"] is False and mix["sfx"] is False
    assert mix["music_file"] is None
    assert got["audio_path"] is not None and Path(got["audio_path"]).name == "audio.wav"


async def test_the_rerender_keeps_the_reel_music(tmp_path, monkeypatch):
    tasks, FakeRedis, got = _rerender_harness(tmp_path, monkeypatch, music_key="sources/job-1/music.m4a")
    await tasks.rerender_job({"redis": FakeRedis()}, "job-1", "pulse")
    assert got["mix"][0]["music_file"] is not None
    assert got["music_bytes"] == b"music"


async def test_a_failed_mix_does_not_fail_the_rerender(tmp_path, monkeypatch):
    tasks, FakeRedis, got = _rerender_harness(tmp_path, monkeypatch, mix_fails=True)
    out = await tasks.rerender_job({"redis": FakeRedis()}, "job-1", "pulse")
    assert out["result_key"]
    assert got["audio_path"] is None

# ------------------------------------------------- переключатели монтажа


async def test_the_switches_of_a_job_reach_its_stages(harness, monkeypatch, tmp_path):
    """Галочки доезжают до этапов настройками ЭТОГО ролика, а настройки сервера
    остаются нетронутыми: выключенное у одного ролика не выключено у следующего."""
    import json

    from src.core.options import JobOptions
    from src.core.overlay_models import Visuals
    from src.pipeline.job import process_video

    src, work, seen = harness
    got: dict = {"transitions_only": 0}

    def fake_autocrop(s, d, **k):
        got["crop_cfg"], got["crop_preset"] = k["cfg"], k["preset"]
        shutil.copy2(s, d)
        return d

    def fake_audio(edl, *a, **k):
        got["audio_cfg"] = k["cfg"]

    def fake_fps(s, d, **k):
        got["fps_cfg"] = k["cfg"]
        return s

    async def fake_metadata(*a, **k):
        return {"title": "Заголовок ролика"}

    async def no_visuals(*a, **k):
        raise AssertionError("графика выключена — расстановщик звать незачем")

    def only_transitions(edl):
        got["transitions_only"] += 1
        return Visuals()

    monkeypatch.setattr("src.pipeline.job.autocrop", fake_autocrop)
    monkeypatch.setattr("src.pipeline.job.build_audio", fake_audio)
    monkeypatch.setattr("src.pipeline.job.to_output_fps", fake_fps)
    monkeypatch.setattr("src.pipeline.job.make_metadata", fake_metadata)
    monkeypatch.setattr("src.pipeline.job.plan_visuals", no_visuals)
    monkeypatch.setattr("src.pipeline.job.transitions_only", only_transitions)
    monkeypatch.setattr("src.pipeline.job._measure_behind", lambda *a, **k: None)
    cfg = Settings(_env_file=None, asr_fix_by_audio=False, output_fps=60)

    everything_off = JobOptions(
        studio=False, tracking=False, transitions=False, visuals=False,
        title=False, progress=False, grade=False, smooth=False,
    )
    result = await process_video(src, work, preset="glass", cfg=cfg, options=everything_off)

    assert result.edl.title is None, "заголовок выключен — в листе его нет"
    assert result.edl.visuals is None and got["transitions_only"] == 0
    assert got["crop_cfg"].crop_follow is False
    assert got["crop_preset"].grade.enabled is False
    assert got["audio_cfg"].voice_studio is False
    assert got["audio_cfg"].voice_denoise_db == 0 and got["audio_cfg"].voice_highpass_hz == 0
    assert got["fps_cfg"].output_fps == 0
    meta = json.loads((work / "plan.json").read_text(encoding="utf-8"))["meta"]
    assert "progress" not in meta and "cuts" not in meta
    assert cfg.crop_follow and cfg.voice_studio and cfg.progress_bar and cfg.output_fps == 60

    # Графика выключена, переходы оставлены: лист собирается из одних переходов.
    work2 = tmp_path / "work2"
    await process_video(src, work2, preset="glass", cfg=cfg, options=JobOptions(visuals=False))
    assert got["transitions_only"] == 1

    # Всё включено: этапы видят настройки сервера как есть.
    async def some_visuals(*a, **k):
        return Visuals()

    monkeypatch.setattr("src.pipeline.job.plan_visuals", some_visuals)
    work3 = tmp_path / "work3"
    result = await process_video(src, work3, preset="glass", cfg=cfg, options=JobOptions())
    assert result.edl.title == "Заголовок ролика"
    assert got["crop_cfg"] is cfg and got["audio_cfg"] is cfg and got["fps_cfg"] is cfg
    assert got["crop_preset"].grade.enabled is True
    assert "progress" in json.loads((work3 / "plan.json").read_text(encoding="utf-8"))["meta"]


async def test_the_rerender_repeats_the_switches_of_the_job(tmp_path, monkeypatch):
    """Ролик в другой теме — тот же ролик: без студийного звука, со стоящим
    кадром и без цветокоррекции, если человек так его и монтировал."""
    from types import SimpleNamespace

    tasks, FakeRedis, got = _rerender_harness(tmp_path, monkeypatch)

    async def fake_get_job(job_id):
        return SimpleNamespace(
            id="job-1", user_id=42, edl=edl_of().model_dump(), top_source_key=None, music_key=None,
            # Без нарезки — как в обвязке: настоящий ffmpeg тесту не нужен.
            options={"cut": False, "studio": False, "tracking": False, "grade": False,
                     "smooth": False},
        )

    def fake_crop(src, dst, **k):
        got["crop"] = k
        shutil.copy2(src, dst)
        return Path(dst)

    monkeypatch.setattr(tasks.repo, "get_job", fake_get_job)
    monkeypatch.setattr("src.pipeline.crop.autocrop", fake_crop)

    await tasks.rerender_job({"redis": FakeRedis()}, "job-1", "glass")

    mix_cfg = got["mix"][0]["cfg"]
    assert mix_cfg.voice_studio is False and mix_cfg.voice_denoise_db == 0
    assert got["crop"]["cfg"].crop_follow is False and got["crop"]["cfg"].output_fps == 0
    assert got["crop"]["preset"].grade.enabled is False
    assert tasks.settings.voice_studio and tasks.settings.crop_follow, "настройки сервера не тронуты"

async def test_background_music_is_picked_only_when_asked_and_only_without_own_track(
    harness, monkeypatch, tmp_path
):
    """Галочка «Фоновая музыка»: трек библиотеки ложится в лист — оттуда его берут
    сведение и перерендер. Без галочки подбор не зовётся, а свой трек человека
    («Музыка по ссылке») главнее подобранного."""
    from src.core.edl import Music
    from src.core.options import JobOptions
    from src.pipeline.job import process_video
    from src.pipeline.music import Track

    src, work, seen = harness
    calls: list[str] = []
    mixes: list[dict] = []

    async def fake_pick(text, duration, **k):
        calls.append(text)
        return Track(key="calm-01", file="calm-01.m4a", mood="спокойный", license="cc0")

    def fake_audio(edl, *a, **k):
        mixes.append({"music": edl.music, "music_file": k.get("music_file")})

    monkeypatch.setattr("src.pipeline.job.pick_music", fake_pick)
    monkeypatch.setattr("src.pipeline.job.build_audio", fake_audio)
    monkeypatch.setattr("src.pipeline.job._measure_behind", lambda *a, **k: None)
    cfg = Settings(_env_file=None, asr_fix_by_audio=False, visuals_enabled=False)

    await process_video(src, work, preset="pulse", cfg=cfg, options=JobOptions())
    assert calls == [] and mixes[-1]["music"] is None, "без галочки музыки нет"

    await process_video(src, tmp_path / "w2", preset="pulse", cfg=cfg, options=JobOptions(music=True))
    assert len(calls) == 1
    spec = mixes[-1]["music"]
    assert isinstance(spec, Music) and (spec.source, spec.track) == ("asset", "calm-01.m4a")
    assert spec.gain_db == -14.0, "на 14 LU под голосом темы (цель −16)"

    own = tmp_path / "own.m4a"
    own.write_bytes(b"\0")
    await process_video(
        src, tmp_path / "w3", preset="pulse", cfg=cfg, options=JobOptions(music=True),
        music_file=own,
    )
    assert len(calls) == 1, "свой трек главнее — подбор не зовётся"
    assert mixes[-1]["music_file"] == own

async def test_a_reel_in_a_script_the_captions_cannot_draw_is_refused(harness, monkeypatch):
    """Ролик на китайском: распознан, но иероглифов в шрифтах субтитров нет.
    Отказ с кодом (и возвратом у воркера) вместо ролика с пустыми прямоугольниками."""
    from src.core.edl import Word
    from src.pipeline.asr import ASRResult
    from src.pipeline.job import JobError, process_video

    src, work, seen = harness
    words = [Word(idx=0, text="我那万丈的胸心", start=0.0, end=2.5),
             Word(idx=1, text="从来没有消失过", start=2.5, end=5.7)]
    monkeypatch.setattr(
        "src.pipeline.job.transcribe",
        lambda *a, **k: ASRResult(words=words, language="zh", backend="test", model="—"),
    )
    with pytest.raises(JobError) as e:
        await process_video(src, work, preset="pulse", cfg=Settings(_env_file=None))
    assert e.value.code == "unsupported_language"
    assert "autocrop" not in seen, "отказ до тяжёлых этапов"


async def test_the_master_is_kept_whole_and_the_chat_gets_a_copy_next_to_it(tmp_path, monkeypatch):
    """Кирилл 13.12.2026: качество. Мастер — в `key`, копия под чат — рядом."""
    from src.pipeline import fit
    from src.worker import tasks

    master = tmp_path / "result.mp4"
    master.write_bytes(b"m" * 10)
    copy = tmp_path / "result.fit.mp4"
    uploaded: dict[str, bytes] = {}

    async def fake_upload(path, key, **kw):
        uploaded[key] = Path(path).read_bytes()

    async def fake_for_chat(path, limit, *, threads=2, preset="veryfast"):
        assert threads == fit.CHAT_COPY_THREADS and preset == fit.CHAT_COPY_PRESET
        copy.write_bytes(b"c" * 5)
        return copy

    monkeypatch.setattr(tasks.storage, "upload", fake_upload)
    monkeypatch.setattr(fit, "for_chat", fake_for_chat)
    files = await tasks.upload_result(master, "results/x/result.mp4")
    assert files == ("results/x/result.mp4", "results/x/result.chat.mp4")
    assert uploaded == {"results/x/result.mp4": b"m" * 10, "results/x/result.chat.mp4": b"c" * 5}
    assert not copy.exists(), "копия — во временном файле, после заливки не нужна"

    async def small_enough(path, limit, *, threads=2, preset="veryfast"):
        return path

    uploaded.clear()
    monkeypatch.setattr(fit, "for_chat", small_enough)
    assert await tasks.upload_result(master, "results/y/result.mp4") == ("results/y/result.mp4",)
    assert list(uploaded) == ["results/y/result.mp4"]


@pytest.mark.parametrize('repair_action', ['drop', 'placement', 'none', 'bad_render'])
async def test_editorial_entry_point_is_bounded_and_preserves_output(harness, monkeypatch, repair_action):
    from src.core.editorial import EditorialScene, EditorialRepair
    from src.llm.client import LLMClient
    from src.pipeline.job import process_video

    src, work, _ = harness
    edl = edl_of()
    edl.preset = 'editorial-pop'
    scene = EditorialScene(start=2, end=4, template='hero', headline='сл2 сл3', placement='top')
    calls = []

    async def fake_direct(*args, **kwargs):
        return edl

    async def fake_plan(*args, **kwargs):
        calls.append('plan')
        return [scene]

    async def fake_review(*args, **kwargs):
        calls.append('review')
        if repair_action == 'none':
            return None
        if repair_action == 'placement':
            return EditorialRepair(scene_index=0, problem='face_overlap', action='placement', placement='right')
        return EditorialRepair(scene_index=0, problem='overflow', action='drop')

    async def fake_render(plan, out, **kwargs):
        calls.append('render')
        if repair_action == 'bad_render' and calls.count('render') == 2:
            raise RuntimeError('synthetic render failure')
        out.write_bytes(b'rendered' + bytes([calls.count('render')]))

    monkeypatch.setattr('src.pipeline.job.direct', fake_direct)
    monkeypatch.setattr('src.pipeline.editorial.plan_editorial', fake_plan)
    monkeypatch.setattr('src.pipeline.editorial.review_editorial', fake_review)
    monkeypatch.setattr('src.pipeline.job.arender_remotion', fake_render)

    cfg = Settings(_env_file=None, editorial_enabled=True, editorial_qa_enabled=True,
                   visuals_enabled=True, audio_post_enabled=False, asr_fix_by_audio=True)
    class ReadyLLM(LLMClient):
        @property
        def ready(self):
            return True

    result = await process_video(src, work, preset='editorial-pop', cfg=cfg, llm=ReadyLLM())
    assert calls == ['plan', 'render', 'review'] + ([] if repair_action == 'none' else ['render'])
    success = repair_action in {'drop', 'placement'}
    assert result.output.read_bytes() == b'rendered' + bytes([2 if success else 1])
    assert result.editorial['repaired'] is success
    assert result.editorial['scenes'] == (0 if repair_action == 'drop' else 1)
    if repair_action == 'placement':
        assert result.edl.editorial_scenes[0].placement == 'right'


def test_editorial_explicit_gate():
    from src.pipeline.job import editorial_eligible
    from src.core.preset import available
    cfg = Settings(_env_file=None, editorial_enabled=True, visuals_enabled=True)
    args = dict(preset='editorial-pop', duration=30, top_seconds=None, backend='remotion')
    assert editorial_eligible(cfg, **args)
    assert not editorial_eligible(cfg.model_copy(update={'editorial_enabled': False}), **args)
    assert not editorial_eligible(cfg, **{**args, 'preset': 'pulse'})
    assert not editorial_eligible(cfg, **{**args, 'duration': 91})
    assert not editorial_eligible(cfg, **{**args, 'top_seconds': 5})
    assert not editorial_eligible(cfg, **{**args, 'backend': 'ass'})
    assert not editorial_eligible(cfg.model_copy(update={'visuals_enabled': False}), **args)


async def test_editorial_initial_job_requests_local_depth_once(harness, monkeypatch):
    import json
    from src.core.editorial import EditorialScene
    from src.core.options import JobOptions
    from src.core.track import FaceTrack, TrackPoint
    from src.llm.client import LLMClient
    from src.pipeline.job import process_video
    from src.pipeline import editorial_depth
    from tests.test_editorial_depth import runner_factory

    src, work, _ = harness
    edl = edl_of()
    edl.preset = 'editorial-pop'
    edl.camera = False
    scene = EditorialScene(start=0, end=2, template='hero', headline='Новый проект')
    calls = []
    track = FaceTrack(fps=30, points=[TrackPoint(f=i,cx=.5,cy=.24,h=.16,conf=.95) for i in range(360)])
    async def fake_direct(*args, **kwargs):
        return edl
    async def fake_plan(*args, **kwargs):
        return [scene]
    actual = editorial_depth.attach_editorial_depth
    def wrapped(*args, **kwargs):
        return actual(*args, **{**kwargs, 'runner':runner_factory(calls,'full')})
    monkeypatch.setattr('src.pipeline.job.direct',fake_direct)
    monkeypatch.setattr('src.pipeline.editorial.plan_editorial',fake_plan)
    monkeypatch.setattr('src.pipeline.job.load_track',lambda *args: track)
    monkeypatch.setattr(editorial_depth,'attach_editorial_depth',wrapped)
    cfg=Settings(_env_file=None, editorial_enabled=True, editorial_qa_enabled=False,
                 visuals_enabled=True, audio_post_enabled=False, asr_fix_by_audio=True,
                 transitions_enabled=False)
    class ReadyLLM(LLMClient):
        @property
        def ready(self):
            return True
    result=await process_video(src,work,preset='editorial-pop',cfg=cfg,llm=ReadyLLM(),
                               options=JobOptions(camera=False, transitions=False))
    assert len(calls)==1
    data=json.loads((work/'plan.json').read_text())
    assert data['editorial_scenes'][0]['behind'] is True
    assert result.edl.editorial_scenes[0].behind is False
    assert sum(bool(b.get('editorial_mask_only')) for b in data['blocks'])==1
