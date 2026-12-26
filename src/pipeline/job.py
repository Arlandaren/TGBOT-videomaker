"""Композиция этапов в один прогон: файл на входе → готовый ролик на выходе.

Здесь же собираются метрики (§7): время каждого этапа, стоимость LLM, доля
падений на валидации EDL. Без них экономика вскроется поздно.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import shutil
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from src.core import looks
from src.core.config import Settings, settings as default_settings
from src.core.edl import EDL, Music, set_music_volume, validate_edl
from src.core.video_limits import LONG_VIDEO_SECONDS, long_video_error, long_space_ok, long_profile
from src.core.options import (
    JobOptions,
    apply_accent,
    apply_captions,
    apply_font,
    apply_grade,
    job_settings,
    readable_font,
)
from src.core.preset import EDITORIAL_PRESET, load_preset
from src.core.camera import filmed_plan
from src.core.render_plan import block_windows
from src.core.track import load_track
from src.llm.client import LLMClient
from src.pipeline import broll as broll_mod
from src.pipeline.visuals import plan_visuals, transitions_only, visuals_llm
from src.pipeline.asr import (
    ASRResult,
    heard_languages,
    transcribe,
    unify_script,
    unreadable_share,
)
from src.pipeline.audio_post import REEL_DUCK_DB, build_audio
from src.pipeline.crop import autocrop, framing_spans
from src.pipeline.fps import to_output_fps
from src.pipeline.cut import apply_cuts
from src.pipeline.director import (
    clean_transcript, direct, keep_unheard_speech, make_metadata, voice_clip,
)
from src.pipeline.lazy import load_lazy, media_info
from src.pipeline.light import LightSource, make_light, plan_light
from src.pipeline.luma import measure_bg_luma
from src.pipeline.music import music_spec, pick_music
from src.pipeline.probe import MediaInfo, clean_source, is_playable, probe
from src.pipeline.render import arender_remotion, render_ass
from src.pipeline.split import choose_split_until, stage_split, top_video_seconds

log = logging.getLogger(__name__)

Progress = Callable[[str, float], Awaitable[None] | None]

STAGES = [
    ("probe", "Читаю файл", 0.03),
    ("asr", "Распознаю речь", 0.32),
    ("clean", "Проверяю расшифровку", 0.36),
    ("direct", "Собираю монтаж", 0.45),
    ("broll", "Подбираю картинки", 0.52),
    ("cut", "Режу паузы", 0.66),
    ("audio", "Свожу звук", 0.70),
    ("crop", "Кадрирую 9:16", 0.78),
    # Рендер — самый долгий этап, поэтому ему отдан диапазон 0.80…0.97: полоса
    # стартует с нижней границы и идёт по мере готовых кадров (`render_share`).
    ("render", "Рисую субтитры", 0.80),
    ("done", "Готово", 1.0),
]
STAGE_TITLES = {key: title for key, title, _ in STAGES}
RENDER_SHARE_END = 0.97


def render_share(done: float) -> float:
    """Доля всего монтажа, когда рендер готов на `done` (0..1)."""
    start = dict((k, v) for k, _, v in STAGES)["render"]
    return round(start + (RENDER_SHARE_END - start) * max(0.0, min(1.0, done)), 3)
# Обратный ход: воркер получает в прогресс русский заголовок, а интерфейсу нужен
# ключ, чтобы показать стадию на языке пользователя.
STAGE_KEYS_BY_TITLE = {title: key for key, title, _ in STAGES}
STAGE_SHARE = {key: share for key, _, share in STAGES}


# Выше этой доли «чужих» букв в расшифровке ролик считается роликом на языке,
# который субтитры нарисовать не могут. Не ноль: имя или бренд иероглифами
# посреди русской речи — не повод отказывать.
UNREADABLE_MAX = 0.3


class JobError(RuntimeError):
    """Ошибка, которую можно показать пользователю.

    Текст исключения — русский, для логов и поля `jobs.error`. Пользователь его
    не видит: интерфейс показывает фразу по `code` на языке пользователя
    (`core.i18n.ERROR_CODES`).
    """

    def __init__(self, message: str, code: str = "failed") -> None:
        super().__init__(message)
        self.code = code


@dataclass
class JobResult:
    output: Path
    edl: EDL
    asr: ASRResult
    info: MediaInfo
    timings: dict[str, float] = field(default_factory=dict)
    llm_report: dict[str, Any] = field(default_factory=dict)
    edl_from_llm: bool = False
    broll_used: int = 0
    metadata: dict[str, Any] | None = None
    transcript_fixes: int = 0
    audio: dict[str, Any] | None = None  # что сделал звуковой пост, None — не запускался
    editorial: dict[str, Any] | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "output": str(self.output),
            "source_duration": self.info.duration,
            "out_duration": round(self.edl.out_duration, 2),
            "words": len(self.asr.words),
            "blocks": len(self.edl.captions),
            "cuts_dropped": sum(1 for c in self.edl.cuts if not c.kept),
            "broll": self.broll_used,
            "edl_from_llm": self.edl_from_llm,
            "transcript_fixes": self.transcript_fixes,
            "audio": self.audio,
            "metadata": self.metadata,
            "timings": self.timings,
            "llm": self.llm_report,
            **({"editorial": self.editorial} if self.editorial is not None else {}),
        }


def _measure_luma(
    edl: EDL, staged: Path, *, preset: Any, cut_pauses: bool, cfg: Settings
) -> None:
    """Ф9: положить в EDL яркость фона под каждым субтитром.

    Место жёсткое: после кропа (под субтитром окажется именно этот кадр) и до
    `build_plan` (план уносит число в рендерер). Замер необязателен — без него
    панель просто останется той, что в пресете, и ролик всё равно выйдет.
    """
    try:
        measure_bg_luma(edl, staged, preset=preset, apply_cuts=cut_pauses, cfg=cfg)
    except Exception as e:  # noqa: BLE001 — контраст важен, но ролик важнее
        log.warning("замер яркости фона пропущен: %s", e)


def _measure_behind(
    edl: EDL,
    staged: Path,
    work: Path,
    *,
    preset: Any,
    cut_pauses: bool,
    backend: str,
    cfg: Settings,
):
    """Решение «титр уходит за голову» для `build_plan` или `None`.

    Место то же, что у замера яркости: после кропа (маска считается по кадру,
    который увидит рендерер) и до `build_plan`. Запасному рендеру маска не
    нужна — он её не рисует. Сбой здесь не стоит ролика: титр нарисуется как
    обычно (`matte.measure_behind` исключений не бросает, но модуль тянет
    numpy и onnxruntime — их отсутствие тоже не повод ронять задачу).
    """
    if backend != "remotion":
        return None
    try:
        from src.pipeline.matte import measure_behind

        return measure_behind(
            edl, staged, work, preset=preset, apply_cuts=cut_pauses,
            track=load_track(work / "track.json"), cfg=cfg,
        )
    except Exception as e:  # noqa: BLE001 — приём важен, но ролик важнее
        log.warning("титр за головой пропущен: %s", e)
        return None


def _cut_out_speaker(plan: Any, staged: Path, work: Path, *, backend: str, cfg: Settings) -> None:
    """Сцены на листе: говорящий вырезан по силуэту (`matte.cut_out_scenes`).

    Место — сразу после сборки плана: времена сцен знает только он. Маски
    пишутся в папку задачи, сцене в план дописывается `cutout`. Запасной рендер
    сцен не рисует вовсе; сбой здесь оставляет сцену с окном, как раньше.
    """
    if backend != "remotion":
        return
    try:
        from src.pipeline.matte import cut_out_scenes

        cut_out_scenes(plan, staged, work, cfg=cfg)
    except Exception as e:  # noqa: BLE001 — приём важен, но ролик важнее
        log.warning("вырез спикера пропущен: %s", e)


# Тяжёлые этапы (ffmpeg, Whisper, YuNet) синхронные, и вызываются они через
# `asyncio.to_thread`. Причина не в скорости — ускорения тут нет никакого, этапы
# всё равно идут друг за другом, а воркер берёт один ролик за раз. Причина в том,
# что loop обязан дышать: на нём висит пульс задачи (`worker.tasks.heartbeat`), по
# которому сторож отличает живой монтаж от мёртвого, и обработчик SIGTERM, которым
# выкладка просит воркер доработать. Занятый на четыре минуты loop не делает ни
# того, ни другого: systemd добивает процесс SIGKILL'ом, и задача остаётся висеть
# в RUNNING. Чистая арифметика написана прямо здесь и в поток не уезжает —
# `build_plan` считает миллисекунды, и прыжок в поток стоил бы дороже работы.
async def _notify(progress: Progress | None, stage: str) -> None:
    if progress is None:
        return
    res = progress(STAGE_TITLES.get(stage, stage), STAGE_SHARE.get(stage, 0.0))
    if hasattr(res, "__await__"):
        await res  # type: ignore[misc]


def editorial_eligible(cfg: Settings, *, preset: str, duration: float,
                       top_seconds: float | None, backend: str) -> bool:
    """Only explicit, short, unsplit, graphics-enabled premium jobs."""
    return bool(cfg.editorial_enabled and preset == EDITORIAL_PRESET
                and backend == "remotion" and cfg.visuals_enabled
                and top_seconds is None and 0 < duration <= cfg.editorial_max_seconds)


def _resolved_asset(path: str | None, work: Path) -> str | None:
    if path is None:
        return None
    source = Path(path)
    if not source.is_absolute() and not source.exists():
        source = work / source
    return str(source.resolve())


async def _editorial_rerender_once(plan, scenes, out: Path, work: Path, *, cfg: Settings):
    """One isolated retry with a new asset/cache directory.

    First output remains intact until another playable file exists. It is
    never overwritten by a failing renderer. Extra disk use and duration
    are bounded by the eligible-job guard and this free-space check.
    """
    if plan.duration > cfg.editorial_max_seconds:
        return None
    retry_dir = work / "editorial-repair"
    # This function may only be used once in a job, including failure fallback.
    if retry_dir.exists():
        return None
    try:
        # Existing source files are hard-linked by the renderer when possible.
        # Keep space for a staged input, output and browser frames.
        if shutil.disk_usage(work).free < max(768 * 1024 * 1024, 3 * out.stat().st_size if out.is_file() else 0):
            return None
        retry_dir.mkdir()
        revised = copy.deepcopy(plan)
        revised.video = _resolved_asset(revised.video, work)
        revised.audio = _resolved_asset(revised.audio, work)
        revised.editorial_scenes = list(scenes)
        revised.editorial_depth = None  # repairs always use the safe foreground
        repair_path = retry_dir / "result.mp4"
        await arender_remotion(copy.deepcopy(revised), repair_path, assets_dir=retry_dir,
                               job_key=f"{work.name}-editorial-repair", cfg=cfg)
        check = await asyncio.to_thread(probe, repair_path)
        if not check.has_audio or abs(check.duration - plan.duration) > .50:
            return None
        repair_path.replace(out)
        return revised
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # optional visual polish must not corrupt a completed result
        log.warning("editorial rerender unavailable: %s", type(exc).__name__)
        return None
    finally:
        if retry_dir.exists():
            # Leave an empty marker directory: a second retry is impossible.
            for child in list(retry_dir.iterdir()):
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)


async def _editorial_review_once(plan, out: Path, work: Path, *, llm, cfg: Settings, budget):
    from src.core.editorial import EditorialScene
    from src.pipeline.editorial import review_editorial

    if not cfg.editorial_qa_enabled or not plan.editorial_scenes:
        return None
    try:
        repair = await review_editorial(out, plan.editorial_scenes, llm=llm, cfg=cfg, budget=budget)
        if repair is None:
            return None
        scenes = list(plan.editorial_scenes)
        index = repair.scene_index
        if type(index) is not int or not 0 <= index < len(scenes):
            return None
        if repair.action == "drop":
            del scenes[index]
        elif repair.action == "placement":
            if repair.placement == scenes[index].placement:
                return None
            payload = scenes[index].model_dump()
            payload["placement"] = repair.placement
            scenes[index] = EditorialScene.model_validate(payload)
        else:
            return None
        # Only one selected scene changes; never synthesize new content here.
        return await _editorial_rerender_once(plan, scenes, out, work, cfg=cfg)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("editorial QA skipped: %s", type(exc).__name__)
        return None


async def process_video(
    src: str | Path,
    work_dir: str | Path,
    *,
    preset: str | None = None,
    llm: LLMClient | None = None,
    progress: Progress | None = None,
    cut_pauses: bool = True,
    vertical: bool = True,
    backend: str | None = None,
    cfg: Settings | None = None,
    keep_work: bool | None = None,
    options: JobOptions | None = None,
    top_src: str | Path | None = None,
    music_file: Path | None = None,
) -> JobResult:
    """Полный прогон: probe → asr → direct → broll → cut → crop → render.

    `top_src` — верхнее видео режима «Два видео» (`pipeline.split`): тогда
    картинок по смыслу нет вовсе, а вместо кропа кадр собирается из двух видео.
    Звук и речь — только у `src`.

    `music_file` — звук рилса, выбранный фоном («Музыка из рилса»). Ложится
    под голос в `build_audio`; не прочитался — ролик собирается без музыки.

    `options` — галочки пользователя (Mini App). Без них поведение прежнее: всё
    включено, цвет выделения — как в теме. Нарезка по-прежнему управляется
    `cut_pauses`; вызывающий сводит одно с другим сам.
    """
    options = options or JobOptions()
    # Дальше `cfg` — настройки ЭТОГО ролика: то, что человек выключил галочкой
    # (студийный звук, слежение за головой, переходы, графика, полоса, 60 к/с),
    # выключено и в них. Этапы про галочки не знают — они читают настройки.
    server_cfg = cfg or default_settings
    cfg = job_settings(server_cfg, options)
    if backend is not None and backend != cfg.render_backend:
        cfg = cfg.model_copy(update={"render_backend": backend})
    src = Path(src)
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    timings: dict[str, float] = {}
    # Рабочую папку удаляет вызывающий (воркер) — здесь только помечаем режим.
    keep = cfg.debug if keep_work is None else keep_work
    dressing: asyncio.Task[tuple[dict[str, Any] | None, int]] | None = None
    sound: asyncio.Task[None] | None = None
    light: LightSource | None = None

    def mark(stage: str, t0: float) -> None:
        timings[stage] = round(time.perf_counter() - t0, 2)

    try:
        # ---------------------------------------------------------- восприятие
        await _notify(progress, "probe")
        t = time.perf_counter()
        # Лишние дорожки (звук `apac` и служебные `mebx` с iPhone) снимаются до
        # первого этапа: иначе любой этап, берущий «весь звук», роняет ролик.
        src = await asyncio.to_thread(clean_source, src, work)
        if top_src:
            top_src = await asyncio.to_thread(clean_source, top_src, work, name="top-clean")
        info = await asyncio.to_thread(probe, src)
        # Верхнее видео меряется сразу: битый файл должен уронить задачу до
        # распознавания, а не после минут работы. Звук и пределы длины ему не
        # нужны, а сама длина — по видеодорожке (`top_video_seconds`).
        top_seconds = await asyncio.to_thread(top_video_seconds, Path(top_src)) if top_src else None
        mark("probe", t)

        if info.duration < cfg.min_video_seconds:
            raise JobError(
                f"Видео короче {cfg.min_video_seconds:.0f} с не подходит для монтажа.", "too_short"
            )
        if info.duration > cfg.max_video_seconds:
            raise JobError(
                f"Видео длиннее {cfg.max_video_minutes:.0f} мин. "
                f"Пришлите кусок покороче.",
                "too_long",
            )
        if not info.has_audio:
            raise JobError("В видео нет звуковой дорожки, поэтому субтитры сделать не получится.", "no_audio")
        media = [info]
        if top_src and info.duration > LONG_VIDEO_SECONDS:
            media.append(await asyncio.to_thread(probe, top_src))
        reason = long_video_error(info.duration, src.stat().st_size + (Path(top_src).stat().st_size if top_src else 0), *media)
        if reason:
            raise JobError("Длинный ролик не соответствует ограничениям сжатого исходника.", reason)
        if not long_space_ok(info.duration, work):
            raise JobError("Недостаточно рабочего места для длинного ролика.", "long_video_space")
        cfg = long_profile(cfg, info.duration)

        # Тяжёлый исходник (4K) пересжимается в лёгкую рабочую копию — в фоне,
        # пока идут распознавание и режиссёр: им нужен только звук. Дальше
        # нарезка, замеры и сборка читают копию (`pipeline/light.py`).
        light = plan_light(src, work / "light.mp4", info, cfg)
        if light is not None:
            light.start()

        await _notify(progress, "asr")
        t = time.perf_counter()
        asr = await asyncio.to_thread(transcribe, src)
        mark("asr", t)
        if not asr.words:
            raise JobError("Речь не распознана. Возможно, в ролике только музыка или шум.", "no_speech")
        if unreadable_share(asr.words) > UNREADABLE_MAX:
            # Речь распознана, но письмом, которого нет в шрифтах субтитров
            # (иероглифы, вязь): ролик вышел бы с пустыми прямоугольниками.
            # Честный отказ с возвратом лучше такого «готово».
            raise JobError(
                f"Язык ролика ({asr.language or '?'}) не поддерживается: субтитры "
                "рисуются кириллицей и латиницей.",
                "unsupported_language",
            )

        # ---------------------------------------------------------- правка ASR
        words = asr.words
        fixes = 0
        if llm is not None and llm.ready:
            await _notify(progress, "clean")
            t = time.perf_counter()
            # Корректор слушает запись: по одному тексту «Родине» в «Зенит» не
            # исправить. Звук нужен только ему, поэтому и извлекается здесь.
            voice = await asyncio.to_thread(voice_clip, src) if cfg.asr_fix_by_audio else None
            words, fixes = await clean_transcript(
                asr.words, llm=llm, language=asr.language, cfg=cfg, audio=voice
            )
            # Корректор правит слово целиком и письма записи не знает: его
            # правка латиницей в таджикской речи выправляется так же, как
            # латиница распознавания (`asr.unify_script`).
            unify_script(words, asr.language, heard_languages(asr))
            mark("clean", t)

        # ---------------------------------------------------------- режиссёр
        await _notify(progress, "direct")
        t = time.perf_counter()
        directed: dict[str, Any] = {}
        edl = await direct(
            words,
            info.duration,
            llm=llm,
            language=asr.language,
            preset=preset,
            cfg=cfg,
            report=directed,
            wish=looks.brief(options.look, options.wish),
            stumbles=options.cut,
        )
        mark("direct", t)
        # Речь на языке, которого распознавание не поняло, — не тишина: такие
        # куски монтаж не режет (ролик владельца 07.12.2026, узбекский + русский).
        keep_unheard_speech(edl, asr.meta.get("unheard_speech"))
        errors = validate_edl(edl)
        if errors:
            raise JobError("Не удалось собрать монтажный лист: " + "; ".join(errors[:3]), "edl_invalid")
        # Чей лист — говорит сам режиссёр. Раньше флаг ставился по факту вызова
        # модели, а вызов бывает и у листа, собранного фолбэком: ответ не прошёл
        # валидацию дважды — расход записан, а монтаж детерминированный.
        edl_from_llm = bool(directed.get("from_llm"))
        # Шрифт — в ЛИСТ, а не только в стиль: перерендер получает ровно лист,
        # и выбор, оставшийся в опциях задачи, до него бы не доехал (инвариант 4).
        # Буквы, которых нет в шрифте темы (таджикские ғ қ ҳ ҷ), — ролик идёт
        # запасным шрифтом, а не с дырами в словах (`options.readable_font`).
        base = load_preset(preset or edl.preset)
        editorial_mode = editorial_eligible(
            cfg, preset=base.name, duration=info.duration, top_seconds=top_seconds,
            backend=backend or cfg.render_backend,
        )
        editorial_budget = None
        if editorial_mode:
            from src.pipeline.editorial import EditorialBudget
            editorial_budget = EditorialBudget(max_cost_usd=cfg.editorial_max_cost_usd)
        edl.font = readable_font(base, options.font, (w.text for w in words))
        if edl.font != options.font:
            log.info("в шрифте темы %s нет букв этой речи — субтитры шрифтом %s", base.name, edl.font)
        # Галочка «Субтитры»: до графики и звука — щелчки на блоках и обход
        # субтитра плашками считаются уже по листу без текста.
        apply_captions(edl, options.captions)
        style = apply_grade(
            apply_font(
                apply_accent(base, options.accent), edl.font
            ),
            options.grade,
        )

        if not options.camera:
            # Движение камеры выключено: один план на весь ролик. Правится EDL, а
            # не кроп, — тогда и звуковые акценты на укрупнениях пропадают сами,
            # и сохранённый лист честно описывает то, что видно в кадре.
            for c in edl.cuts:
                c.framing = "wide"
            edl.camera = False  # и наезд внутри плана тоже (`core/camera.py`)

        # ---------------------------------------------------------- заголовок
        # Метаданные считаются ЗДЕСЬ, а не после рендера, как раньше: заголовок
        # из них — это текст ТИТРА первых секунд (STYLE_PLAN §5), а титр ставит
        # `build_plan`. Кладём его в EDL, а не носим отдельной переменной:
        # перерендер (`process_from_edl`, `rerender_job`) получает ровно лист и
        # обязан дать то же видео — см. `EDL.title`.
        #
        # Шаг необязательный, как и раньше: модель недоступна — заголовка нет,
        # титра нет, ролик собирается.
        #
        # Заголовок, картинки и графика идут В ФОНЕ, пока режутся паузы и
        # кадрируется видео: это минута-полторы ожидания GPT и генерации
        # картинок, а нарезке и кропу из них не нужно ничего — они читают
        # только `edl.cuts`. Ждут их звук (эффекты на вставках, `edl.broll`),
        # замер яркости и маска (титр, вставки) и план. Порядок внутри цепочки
        # прежний: графика обходит вставки (`overlay_rules`), значит после них.
        # Прогресс цепочка не сообщает: полоса шла бы назад от «кадрирую».
        async def dress() -> tuple[dict[str, Any] | None, int]:
            t = time.perf_counter()
            metadata = await make_metadata(
                asr.text, edl.out_duration, llm=llm, language=asr.language, cfg=cfg
            )
            title = (metadata or {}).get("title")
            # Галочка «Заголовок в начале»: без текста в листе титра нет ни в
            # этом ролике, ни в его перерендере — и маска «за головой» под него
            # не считается (`matte.measure_behind`).
            if options.title and isinstance(title, str) and title.strip():
                edl.title = title.strip()
            mark("metadata", t)

            # ------------------------------------------------------ музыка
            # Галочка «Фоновая музыка»: модель выбирает трек библиотеки под
            # смысл речи (`pipeline/music.py`), выбор ложится в лист — сведение
            # и перерендер берут его оттуда. Свой трек человека («Музыка по
            # ссылке») главнее: с ним подбор не запускается вовсе.
            if options.music and music_file is None and cfg.audio_post_enabled:
                t = time.perf_counter()
                track = await pick_music(
                    asr.text, edl.out_duration, llm=llm, language=asr.language, cfg=cfg
                )
                if track is not None:
                    edl.music = music_spec(track, target_lufs=style.audio.target_lufs)
                mark("music", t)

            # Editorial Pop replaces ordinary graphic inserts, not narration,
            # captions, cuts or camera. A failed planner leaves captions only;
            # do not pay for both design pipelines or overlay them.
            if editorial_mode:
                from src.pipeline.editorial import plan_editorial
                t = time.perf_counter()
                try:
                    scenes = await plan_editorial(edl, llm=llm, cfg=cfg, apply_cuts=cut_pauses,
                                                  budget=editorial_budget)
                    edl.set_editorial_scenes(scenes, apply_cuts=cut_pauses)
                except Exception as exc:
                    log.warning("editorial plan skipped: %s", type(exc).__name__)
                    edl.set_editorial_scenes([], apply_cuts=cut_pauses)
                edl.broll = []
                edl.visuals = None
                mark("editorial_plan", t)
                return metadata, 0

            # ------------------------------------------------------ b-roll
            broll_used = 0
            # В «Двух видео» картинок нет вовсе: верхнюю половину пользователь
            # показал сам, и ИИ ничего в кадр не добавляет (решение владельца).
            if cfg.broll_enabled and options.broll and top_seconds is None and llm is not None and llm.ready:
                t = time.perf_counter()
                try:
                    broll_used = await broll_mod.plan_and_fetch(
                        edl, src, work / "broll", llm=llm, info=info, cfg=cfg
                    )
                except Exception as e:  # noqa: BLE001 — b-roll необязателен, ролик важнее
                    log.warning("b-roll пропущен: %s", e)
                mark("broll", t)

            # ------------------------------------------------------ графика
            # Плашки, стикеры, декор и сцены по субтитрам (`pipeline/visuals.py`).
            # Модель — своя (GPT, `visuals_llm`), с потолком цены на ролик; нет
            # ключа или флага — бесплатный расстановщик. Шаг никогда не бросает.
            # В «Двух видео» графики нет по той же причине, что и картинок.
            if cfg.visuals_enabled and top_seconds is None:
                t = time.perf_counter()
                edl.visuals = await plan_visuals(edl, llm=visuals_llm(cfg), cfg=cfg)
                if not cfg.transitions_enabled:
                    # Переходы выключены: из листа уходят и они, иначе въезд
                    # кадра остался бы без картинки, но со звуком
                    # (`audio_post.plan_sfx` ставит на него свуш).
                    edl.visuals.transitions = []
                mark("visuals", t)
            elif server_cfg.visuals_enabled and cfg.transitions_enabled and top_seconds is None:
                # Графику выключил человек, а переходы оставил: они живут в том
                # же листе, поэтому лист собирается из них одних, без модели.
                edl.visuals = transitions_only(edl)
            return metadata, broll_used

        dressing = asyncio.create_task(dress())

        # ---------------------------------------------------------- монтаж
        await _notify(progress, "cut")
        t = time.perf_counter()
        cut_path = work / "cut.mp4"
        # Картинку дальше читают с рабочей копии, если она есть и собралась.
        footage, footage_info = src, info
        if light is not None:
            t_light = time.perf_counter()
            ready = await asyncio.to_thread(light.wait)
            mark("light_wait", t_light)
            timings["light"] = light.seconds
            if ready is not None:
                footage, footage_info = ready
        if cut_pauses:
            # Следом кроп — картинку пересожмёт он, одним проходом (`cut.py`).
            # «Двум видео» и сборке без кропа нужна настоящая нарезка.
            await asyncio.to_thread(
                apply_cuts, edl, footage, cut_path, info=footage_info, cfg=cfg,
                defer_video=vertical and top_src is None and edl.split_until is None,
            )
        else:
            await asyncio.to_thread(shutil.copy2, footage, cut_path)
        if not await asyncio.to_thread(is_playable, cut_path):
            # Оборванный ffmpeg (упавший воркер, kill) оставляет mp4 без
            # moov-атома. Дальше он поедет в рендер и упадёт там, где причину
            # уже не видно.
            raise JobError("Нарезка прервалась из-за повреждённого файла. Пришлите видео ещё раз.", "cut_broken")
        mark("cut", t)

        audio_path: str | None = None
        audio_report: dict[str, Any] | None = None

        async def audio_post() -> None:
            nonlocal audio_path, audio_report
            if not cfg.audio_post_enabled:
                return
            # Звуковым эффектам нужны вставки и переходы — лист после `dress`.
            # Срок идёт от её конца: ожидание — не работа этого этапа.
            with suppress(Exception):
                await asyncio.shield(dressing)
            t = time.perf_counter()
            try:
                # Persist the initial absolute volume in EDL so edited and
                # rerendered versions play the same chosen mix.
                if options.music_volume is not None:
                    if music_file is not None:
                        edl.music = Music(source="reel", track="reel", gain_db=0.0, duck_db=REEL_DUCK_DB)
                    if edl.music is not None:
                        set_music_volume(edl.music, options.music_volume)
                track = await asyncio.to_thread(
                    build_audio,
                    edl, cut_path, work / "audio.wav", preset=style,
                    apply_cuts=cut_pauses, sfx=options.sfx, cfg=cfg,
                    music_file=Path(music_file) if music_file is not None else None,
                )
                if track is not None:
                    audio_path = str(track.path)
                    audio_report = {
                        "music": track.music,
                        "sfx": track.sfx,
                        "lufs_in": track.lufs_in,
                        "target_lufs": track.target_lufs,
                    }
            except Exception as e:  # noqa: BLE001 — без звукового поста ролик всё равно едет
                log.warning("звуковой пост пропущен: %s", e)
            mark("audio", t)

        # Звук считается по `cut.mp4` и листу, кадрированное видео ему не нужно:
        # он идёт РАЗОМ с кропом, а не после него (замер 03.12.2026, прод, ролик
        # 44 с: звук 33 с — рендер ждал его целиком). «Два видео» дописывают в
        # лист момент раскрытия — там звук стартует после кропа, как раньше.
        if top_seconds is None and edl.split_until is None:
            sound = asyncio.create_task(audio_post())

        await _notify(progress, "crop")
        t = time.perf_counter()
        staged = cut_path
        out_duration = edl.out_duration if cut_pauses else info.duration
        if top_seconds is not None:
            # «Два видео»: картинок и графики тут нет, в фоне только заголовок
            # (секунды). Дождаться его, чтобы окна блоков считались по
            # окончательному листу.
            await dressing
            # Момент раскрытия — по тем же окнам блоков, что поставит план, и
            # в лист: перерендер соберёт ровно эту склейку.
            edl.split_until = choose_split_until(
                top_seconds, out_duration,
                block_windows(edl, apply_cuts=cut_pauses, cfg=cfg, preset=style),
            )
        if edl.split_until is not None:
            staged = await asyncio.to_thread(
                stage_split,
                cut_path, Path(top_src), work / "vertical.mp4",  # type: ignore[arg-type]
                until=edl.split_until, out_duration=out_duration, work_dir=work, cfg=cfg,
                preset=style, framing=framing_spans(edl, applied_cuts=cut_pauses),
                track_out=work / "track.json",
            )
        elif vertical:
            staged = await asyncio.to_thread(
                autocrop,
                cut_path, work / "vertical.mp4", work_dir=work,
                out_width=cfg.render_width, out_height=cfg.render_height,
                # Пресет несёт цветокор (Ф3), крупность — смену плана на резе (Ф6).
                # Без них обе фазы написаны, но выключены: кроп берёт пресет из
                # конфига и снимает весь ролик одной крупностью.
                preset=style, framing=framing_spans(edl, applied_cuts=cut_pauses),
                cfg=cfg, track_out=work / "track.json",
                # Файл не пишется: рендер снимет кадры с исходника (`pipeline/lazy.py`).
                lazy=True,
            )
        lazy_video = await asyncio.to_thread(load_lazy, staged)
        if lazy_video is None and not await asyncio.to_thread(is_playable, staged):
            raise JobError("Кадрирование прервалось из-за повреждённого файла. Пришлите видео ещё раз.", "crop_broken")
        mark("crop", t)

        # Частота готового ролика (`pipeline/fps.py`): дальше её берут замеры,
        # план и рендер. Прогресс — та же стадия «кадрирование».
        t = time.perf_counter()
        if lazy_video is None:  # ленивое видео уже в выходной частоте (`crop.autocrop`)
            staged = await asyncio.to_thread(
                to_output_fps, staged, work / "smooth.mp4",
                info=await asyncio.to_thread(probe, staged), work_dir=work, cfg=cfg,
            )
        mark("fps", t)

        # Дальше всё читает лист целиком: заголовок, вставки, графику.
        t = time.perf_counter()
        metadata, broll_used = await dressing
        mark("dress_wait", t)

        # ---------------------------------------------------------- звук (Ф2)
        # После кропа, но на cut.mp4: дорожка обязана лежать на том же выходном
        # таймлайне, что и план, а кроп длительность не меняет. Ждёт вставок —
        # на них ложатся звуковые эффекты. Стадию прогресса не сообщает: после
        # «кадрирую» полоса пошла бы назад.
        #
        # Звук, замер яркости и маска друг от друга не зависят и идут РАЗОМ:
        # замер пишет в лист только `bg_luma` субтитров, а звук и маска его не
        # читают. Это три разных ffmpeg/onnx на одном кадрированном видео —
        # раньше они ждали друг друга (на ролике 2:30 звук и замер — по 22 с).

        async def luma() -> None:
            t = time.perf_counter()
            await asyncio.to_thread(
                _measure_luma, edl, staged, preset=style, cut_pauses=cut_pauses, cfg=cfg
            )
            mark("luma", t)

        async def matte():
            t = time.perf_counter()
            found = await asyncio.to_thread(
                _measure_behind, edl, staged, work, preset=style, cut_pauses=cut_pauses,
                backend=backend or cfg.render_backend, cfg=cfg,
            )
            mark("matte", t)
            return found

        _, _, behind = await asyncio.gather(sound or audio_post(), luma(), matte())

        # ---------------------------------------------------------- рендер
        await _notify(progress, "render")
        t = time.perf_counter()
        # Маска могла собрать ленивое видео файлом (`lazy.ensure_real`) — смотрим заново.
        still_lazy = await asyncio.to_thread(load_lazy, staged) is not None
        staged_info = await asyncio.to_thread(media_info if still_lazy else probe, staged)
        plan = filmed_plan(
            edl,
            str(staged),
            backend=backend or cfg.render_backend,
            video_duration=staged_info.duration,
            fps=int(round(staged_info.fps)) or cfg.render_fps,
            width=staged_info.width,
            height=staged_info.height,
            preset=style,
            apply_cuts=cut_pauses,
            audio_path=audio_path,
            cfg=cfg,
            track=load_track(work / "track.json"),
            behind=behind,
        )
        t_cut = time.perf_counter()
        await asyncio.to_thread(
            _cut_out_speaker, plan, staged, work, backend=backend or cfg.render_backend, cfg=cfg
        )
        mark("cutout", t_cut)
        if editorial_mode and plan.editorial_scenes:
            # Only the editorial hero's local mask path, after the real filmed
            # plan and timeline exist. No segmentation for other templates.
            from src.pipeline.editorial_depth import attach_editorial_depth
            t_depth = time.perf_counter()
            try:
                await asyncio.to_thread(attach_editorial_depth, plan, staged, work, cfg=cfg,
                                        track=load_track(work / "track.json"))
            except Exception as exc:  # optional local depth never costs the primary render
                log.info("editorial depth skipped (%s)", type(exc).__name__)
            mark("editorial_depth", t_depth)
        (work / "plan.json").write_text(
            json.dumps(plan.to_dict(), ensure_ascii=False, indent=1), encoding="utf-8"
        )
        (work / "edl.json").write_text(edl.model_dump_json(indent=1), encoding="utf-8")
        # Слова с таймингами — единственный источник правды о времени (§3). Без них
        # разбор «подсветка уехала на слово вперёд» упирается в то, что EDL хранит
        # только индексы, а тайминги живут в памяти процесса и умирают вместе с ним.
        # Пишем ПОСЛЕ clean_transcript: именно эти слова уехали в режиссёра и рендер.
        (work / "words.json").write_text(
            json.dumps(
                {"language": asr.language, "backend": asr.backend, "model": asr.model,
                 "words": [w.model_dump() for w in words]},
                ensure_ascii=False, indent=1,
            ),
            encoding="utf-8",
        )

        out_path = work / "result.mp4"
        chosen = backend or cfg.render_backend
        if chosen == "ass":
            await asyncio.to_thread(render_ass, plan, out_path, work_dir=work, cfg=cfg)
        else:
            async def on_render(done: float) -> None:
                if progress is None:
                    return
                res = progress(STAGE_TITLES["render"], render_share(done))
                if hasattr(res, "__await__"):
                    await res  # type: ignore[misc]

            try:
                # prepare_assets can mutate its argument; retain the original
                # absolute/relative inputs for a possible isolated repair.
                await arender_remotion(
                    copy.deepcopy(plan) if editorial_mode else plan,
                    out_path, assets_dir=work, job_key=work.name, cfg=cfg,
                    on_progress=on_render,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                if not editorial_mode or not plan.editorial_scenes:
                    raise
                # The optional graphic itself could have broken rendering.
                # Spend the one retry to restore a plain captioned video.
                fallback = await _editorial_rerender_once(plan, [], out_path, work, cfg=cfg)
                if fallback is None:
                    raise
                plan = fallback
                edl.set_editorial_scenes([], apply_cuts=cut_pauses)
                log.warning("editorial render fell back to captions only")
        mark("render", t)

        editorial_repaired = False
        if editorial_mode and plan.editorial_scenes and cfg.editorial_qa_enabled:
            t_qa = time.perf_counter()
            revised = await _editorial_review_once(
                plan, out_path, work, llm=llm, cfg=cfg, budget=editorial_budget
            )
            if revised is not None:
                plan = revised
                edl.set_editorial_scenes(plan.editorial_scenes, apply_cuts=cut_pauses)
                editorial_repaired = True
            mark("editorial_qa", t_qa)
        if editorial_mode:
            # The actual rendered plan, not a rejected model proposal, is
            # persisted. Reediting/rerendering never calls the planner again.
            edl.set_editorial_scenes(plan.editorial_scenes, apply_cuts=cut_pauses)
            (work / "plan.json").write_text(json.dumps(plan.to_dict(), ensure_ascii=False, indent=1), encoding="utf-8")
            (work / "edl.json").write_text(edl.model_dump_json(indent=1), encoding="utf-8")

        await _notify(progress, "done")

        result = JobResult(
            output=out_path,
            edl=edl,
            asr=asr,
            info=info,
            timings=timings,
            llm_report=llm.report() if llm else {},
            edl_from_llm=edl_from_llm,
            broll_used=broll_used,
            metadata=metadata,
            transcript_fixes=fixes,
            audio=audio_report,
            editorial=({"scenes": len(plan.editorial_scenes), "repaired": editorial_repaired,
                        "budget": editorial_budget.report()}
                       if editorial_mode and editorial_budget is not None else None),
        )
        log.info("джоб готов: %s", json.dumps(result.summary(), ensure_ascii=False))
        return result

    except Exception:
        if keep:
            log.info("DEBUG: рабочая папка оставлена для разбора — %s", work)
        raise
    finally:
        # Нарезка или кроп упали (или задачу отменили), а фоновая цепочка ещё
        # ждёт GPT: зря тратить деньги и держать соединения незачем.
        if dressing is not None and not dressing.done():
            dressing.cancel()
        if sound is not None and not sound.done():
            sound.cancel()
        # Копия ещё собирается, а ролик уже упал или отменён: процесс снять.
        if light is not None:
            light.stop()


async def process_from_edl(
    src: str | Path,
    work_dir: str | Path,
    edl: EDL,
    *,
    preset: str | None = None,
    backend: str | None = None,
    cut_pauses: bool = True,
    vertical: bool = True,
    cfg: Settings | None = None,
    top_src: str | Path | None = None,
    music_file: Path | None = None,
) -> JobResult:
    """Пересборка ролика из готового EDL: без ASR и без LLM (§0.4).

    Лист «Двух видео» (`EDL.split_until`) пересобирается только с верхним
    видео (`top_src`): без него субтитры встали бы на шов поверх обычного кадра.

    Нужна для двух вещей: перерендер с другим пресетом и честное сравнение фаз.
    Режиссёр недетерминирован, поэтому «до и после» имеет смысл только на одном и
    том же монтажном листе — иначе меряется разброс LLM, а не правка в коде.
    """
    cfg = cfg or default_settings
    src = Path(src)
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    timings: dict[str, float] = {}

    def mark(stage: str, t0: float) -> None:
        timings[stage] = round(time.perf_counter() - t0, 2)

    t = time.perf_counter()
    src = clean_source(src, work)  # см. process_video: лишние дорожки снимаются на входе
    if top_src:
        top_src = clean_source(top_src, work, name="top-clean")
    info = probe(src)
    mark("probe", t)
    if not long_space_ok(info.duration, work):
        raise JobError("Недостаточно рабочего места для длинного ролика.", "long_video_space")
    cfg = long_profile(cfg, info.duration)

    if preset:
        edl.preset = preset
    errors = validate_edl(edl)
    if errors:
        raise JobError("Монтажный лист не проходит валидацию: " + "; ".join(errors[:3]), "edl_invalid")

    # Тяжёлый исходник — через лёгкую рабочую копию, как в `process_video`.
    # Прятать её здесь не под что (ни распознавания, ни режиссёра), но один
    # проход по 4K вместо четырёх всё равно быстрее.
    t = time.perf_counter()
    footage, footage_info = await asyncio.to_thread(
        make_light, src, work / "light.mp4", info, cfg
    ) or (src, info)
    mark("light", t)

    t = time.perf_counter()
    cut_path = work / "cut.mp4"
    if cut_pauses:
        apply_cuts(
            edl, footage, cut_path, info=footage_info, cfg=cfg,
            defer_video=vertical and edl.split_until is None,
        )
    else:
        shutil.copy2(footage, cut_path)
    if not is_playable(cut_path):
        raise JobError("Нарезка прервалась из-за повреждённого файла.", "cut_broken")
    mark("cut", t)

    # Шрифт берётся из ЛИСТА: здесь нет ни опций задачи, ни пользователя — только
    # он сам. Цвет выделения в лист не писался и остаётся цветом темы; это
    # известное расхождение, и `rerender_job` его закрывает своим путём (там
    # опции задачи есть).
    style = apply_font(load_preset(edl.preset), edl.font or "theme")
    audio_path: str | None = None
    audio_report: dict[str, Any] | None = None
    if cfg.audio_post_enabled:
        t = time.perf_counter()
        try:
            # `apply_cuts` обязан совпасть с тем, что уедет в `build_plan` ниже:
            # звуковые метки живут в ВЫХОДНОМ таймлайне, и без этого аргумента
            # они считались по нарезанному, когда ролик собирается без нарезки, —
            # то есть уезжали на всю суммарную длину вырезанного. С щелчком на
            # каждом блоке уезжало бы полтора десятка меток вместо двух.
            track = build_audio(
                edl, cut_path, work / "audio.wav",
                preset=style, apply_cuts=cut_pauses, cfg=cfg,
                music_file=Path(music_file) if music_file is not None else None,
            )
            if track is not None:
                audio_path = str(track.path)
                audio_report = {
                    "music": track.music,
                    "sfx": track.sfx,
                    "lufs_in": track.lufs_in,
                    "target_lufs": track.target_lufs,
                    "voice_ai": track.voice_ai,
                    "voice_ai_cost_usd": track.voice_ai_cost,
                }
        except Exception as e:  # noqa: BLE001 — сравнение фаз важнее звука
            log.warning("звуковой пост пропущен: %s", e)
        mark("audio", t)

    t = time.perf_counter()
    staged = cut_path
    if edl.split_until is not None:
        if top_src is None:
            raise JobError("Исходный файл потерялся. Пришлите видео ещё раз.", "source_lost")
        staged = stage_split(
            cut_path, Path(top_src), work / "vertical.mp4",
            until=edl.split_until,
            out_duration=edl.out_duration if cut_pauses else info.duration,
            work_dir=work, cfg=cfg,
            preset=style, framing=framing_spans(edl, applied_cuts=cut_pauses),
            track_out=work / "track.json",
        )
    elif vertical:
        staged = autocrop(
            cut_path, work / "vertical.mp4", work_dir=work,
            out_width=cfg.render_width, out_height=cfg.render_height,
            preset=style, framing=framing_spans(edl, applied_cuts=cut_pauses),
            cfg=cfg, track_out=work / "track.json",
            lazy=True,  # как в `process_video`: кадры снимет рендер
        )
    lazy_video = load_lazy(staged)
    if lazy_video is None and not is_playable(staged):
        raise JobError("Кадрирование прервалось из-за повреждённого файла.", "crop_broken")
    mark("crop", t)

    t = time.perf_counter()
    if lazy_video is None:
        staged = to_output_fps(
            staged, work / "smooth.mp4", info=probe(staged), work_dir=work, cfg=cfg
        )
    mark("fps", t)

    t = time.perf_counter()
    _measure_luma(edl, staged, preset=style, cut_pauses=cut_pauses, cfg=cfg)
    mark("luma", t)

    t = time.perf_counter()
    behind = _measure_behind(
        edl, staged, work, preset=style, cut_pauses=cut_pauses,
        backend=backend or cfg.render_backend, cfg=cfg,
    )
    mark("matte", t)

    t = time.perf_counter()
    staged_info = media_info(staged) if load_lazy(staged) is not None else probe(staged)
    plan = filmed_plan(
        edl,
        str(staged),
        backend=backend or cfg.render_backend,
        video_duration=staged_info.duration,
        fps=int(round(staged_info.fps)) or cfg.render_fps,
        width=staged_info.width,
        height=staged_info.height,
        preset=style,
        apply_cuts=cut_pauses,
        audio_path=audio_path,
        cfg=cfg,
        track=load_track(work / "track.json"),
        behind=behind,
    )
    _cut_out_speaker(plan, staged, work, backend=backend or cfg.render_backend, cfg=cfg)
    (work / "plan.json").write_text(
        json.dumps(plan.to_dict(), ensure_ascii=False, indent=1), encoding="utf-8"
    )
    (work / "edl.json").write_text(edl.model_dump_json(indent=1), encoding="utf-8")

    out_path = work / "result.mp4"
    chosen = backend or cfg.render_backend
    if chosen == "ass":
        render_ass(plan, out_path, work_dir=work, cfg=cfg)
    else:
        await arender_remotion(plan, out_path, assets_dir=work, job_key=work.name, cfg=cfg)
    mark("render", t)

    return JobResult(
        output=out_path,
        edl=edl,
        asr=ASRResult(words=list(edl.words), language="", backend="edl", model="—"),
        info=info,
        timings=timings,
        audio=audio_report,
    )
