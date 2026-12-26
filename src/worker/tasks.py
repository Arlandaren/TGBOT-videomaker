"""M4: arq-воркеры и композиция job'ов.

Три пула (§5 M4): `gpu` — ASR, `cpu` — ffmpeg и рендер, `light` — LLM и мелочь.
Пул выбирается очередью, в которую положили задачу; здесь описаны сами задачи.

Прогресс живёт в Redis, а не в БД: бот читает его раз в 3 секунды, и делать ради
этого запись в постгрес на каждый шаг незачем.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import socket
import time
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, AsyncIterator

from arq import cron, create_pool
from arq.connections import ArqRedis, RedisSettings
from redis.exceptions import RedisError
from sqlalchemy.exc import DBAPIError

from src.core.config import CLAIMED_PREFIX, EDIT_MUSIC_PREFIX, MUSIC_PREFIX, UPLOAD_PREFIX, settings
from src.core.logging import setup_logging
from src.db import audit, repo
from src.db.models import JobStatus
from src.core.options import JobOptions, apply_accent, apply_font, apply_grade, job_settings
from src.llm.client import LLMClient, Usage
from src.pipeline.job import STAGE_KEYS_BY_TITLE, JobError, process_video
from src.pipeline import fit, trial_preview
from src.storage.s3 import RESULTS, SOURCES, LocalStorage, RemoteStorage, storage

log = logging.getLogger(__name__)

QUEUE_GPU = "arq:queue:gpu"
QUEUE_CPU = "arq:queue:cpu"
QUEUE_LIGHT = "arq:queue:light"

PROGRESS_TTL = 3 * 3600
# Срок одной задачи пула `cpu`. Именем, а не числом в настройках пула: от него
# считают срок наблюдателя в чате (`bot.handlers.video`) и срок самого рендера
# (`pipeline.render.RENDER_TIMEOUT`, обязан быть меньше).
JOB_TIMEOUT = 3 * 3600

# Один перерендер на пользователя за раз. Перерендер бесплатный и идёт в ту же
# очередь `cpu`, что и оплаченные ролики, а она берёт их по одному: без замка
# десяток нажатий на кнопки тем вставал в очередь впереди чужих платных задач.
# Замок ставит бот, снимает воркер в конце перерендера. Срок жизни — страховка на
# случай, когда снять некому (воркер убит): дольше него замок не провисит.
RERENDER_LOCK_TTL = 3600


def rerender_lock_key(user_id: Any) -> str:
    return f"reelbot:rerender:{user_id}"


def redis_settings() -> RedisSettings:
    return RedisSettings.from_dsn(settings.redis_url)


async def get_queue(name: str = QUEUE_CPU):
    return await create_pool(redis_settings(), default_queue_name=name)


async def publish_processing_job(redis: ArqRedis, job_id: uuid.UUID) -> bool:
    key = str(job_id)
    job = await redis.enqueue_job("process_job", key, _job_id=key, _queue_name=QUEUE_CPU)
    return job is not None


def progress_key(job_id: str) -> str:
    return f"reelbot:progress:{job_id}"


# Пульс задачи: пока воркер жив, он подновляет этот ключ. Сторож (`reap_stuck_jobs`)
# по его отсутствию отличает мёртвую задачу от долгой — больше ничем они в базе не
# различаются. Срок жизни с запасом на четыре пропущенных удара: loop занят
# вытеснением тяжёлых этапов в поток, и ровный такт ему никто не гарантирует.
JOB_HEARTBEAT_TTL = 120
JOB_HEARTBEAT_EVERY = 30
# Значение пульса — имя сервера, на котором идёт монтаж. Сторожу хватает самого
# ключа, а перед переносом очереди по нему можно проверить, занят ли воркер
# ИМЕННО этого сервера, и ждёт конца ролика, прежде чем его перезапускать.
HOST = socket.gethostname()
# Пульс задачи, которую отменил SIGTERM: arq поставит её заново, и новый воркер
# подхватит её, когда поднимется. Старый воркер дожидается своих потоков
# (распознавание, ffmpeg), новый грузит модели — на выкладке это полминуты, а
# запас взят с лихвой. Не пришёл никто — сторож снимет задачу после этого срока.
RESTART_GRACE = 10 * 60


# Сколько секунд воркер терпит обрыв связи с главным сервером (очередь, база,
# хранилище). Ноль — воркер стоит рядом с ними, и терпеть нечего. Второй воркер
# может ходить к ним через ssh-туннель на другой сервер, и связь
# там пропадает на минуты. Без терпения ролик падал на первой же записи
# прогресса, а если обрыв приходился на долгий рендер — сторож возвращал токен
# за ролик, который воркер потом всё равно отдавал.
#
# Терпение работает с двух сторон сразу. Пульс второго воркера живёт столько же,
# так что сторож не снимает задачу, пока обрыв короче. А в конце воркер столько
# же (плюс обычный срок пульса) пытается донести готовый ролик. Цена: если
# второй сервер умер по-настоящему, пользователь узнаёт об этом на столько же
# позже.
LINK_PATIENCE = float(os.environ.get("LINK_PATIENCE", "") or 0)
LINK_RETRY_EVERY = 10
# Запись прогресса не имеет права держать монтаж: при зависшем туннеле вызов
# висит, пока ssh не заметит обрыв (до минуты).
PUBLISH_TIMEOUT = 15
# Ошибки, за которыми стоит связь, а не сам ролик.
LINK_ERRORS = (OSError, asyncio.TimeoutError, DBAPIError, RedisError)


async def upload_result(master: Path, key: str) -> tuple[str, ...]:
    """Мастер в полном качестве — в `key`, а если он больше предела чата, рядом
    ужатая копия для отправки (`fit.chat_key`). Копию жмёт воркер: у бота на это
    768 МБ и два потока, а ролик в чат должен уйти сразу после монтажа.

    Копия не вышла — не беда: бот ужмёт мастер сам при отправке, как раньше.
    Возвращает залитые ключи.
    """
    chat: Path | None = None
    try:
        made = await fit.for_chat(
            master, fit.send_limit_bytes(settings),
            threads=fit.CHAT_COPY_THREADS, preset=fit.CHAT_COPY_PRESET,
        )
        chat = made if made != master else None
    except fit.TooBigToSend as e:
        log.warning("копия для чата не вышла: %s — бот попробует при отправке", e)
    try:
        await through_outage(
            "заливка результата",
            lambda: storage.upload(master, key, content_type="video/mp4"),
        )
        if chat is not None:
            await through_outage(
                "заливка копии для чата",
                lambda: storage.upload(chat, fit.chat_key(key), content_type="video/mp4"),
            )
            return key, fit.chat_key(key)
        return (key,)
    finally:
        if chat is not None:
            chat.unlink(missing_ok=True)


def heartbeat_ttl() -> int:
    return int(max(JOB_HEARTBEAT_TTL, LINK_PATIENCE))


def heartbeat_key(job_id: str) -> str:
    return f"reelbot:alive:{job_id}"


async def through_outage(what: str, call: Any) -> Any:
    """Повторяет вызов к главному серверу, пока связь не вернётся.

    `call` — функция без аргументов, дающая новую корутину на каждую попытку.
    Без терпения (`LINK_PATIENCE` = 0) это один обычный вызов. «Файла нет» —
    не обрыв, его повтор не вылечит.
    """
    deadline = time.monotonic() + (LINK_PATIENCE + JOB_HEARTBEAT_TTL if LINK_PATIENCE else 0)
    while True:
        try:
            return await call()
        except LINK_ERRORS as e:
            if isinstance(e, FileNotFoundError) or time.monotonic() >= deadline:
                raise
            log.warning("%s: нет связи с главным сервером, жду (%s: %s)", what, type(e).__name__, e)
            await asyncio.sleep(LINK_RETRY_EVERY)


@asynccontextmanager
async def heartbeat(redis: Any, job_id: str) -> AsyncIterator[None]:
    """Держит пульс задачи, пока идёт работа внутри блока.

    Первый удар — ДО входа в блок, синхронно: иначе сторож, проснувшийся между
    `mark_running` и первым ударом, снимет живую задачу. Последний ключ
    снимается на выходе, чтобы доделанная задача не выглядела живой ещё две
    минуты.
    """
    key = heartbeat_key(job_id)
    ttl = heartbeat_ttl()
    await redis.set(key, HOST, ex=ttl)

    async def beat() -> None:
        while True:
            await asyncio.sleep(JOB_HEARTBEAT_EVERY)
            try:
                # Со сроком: удар, повисший в зависшем туннеле, не должен
                # задержать следующий.
                await asyncio.wait_for(redis.set(key, HOST, ex=ttl), JOB_HEARTBEAT_EVERY)
            except Exception as e:  # noqa: BLE001 — потеря удара не повод ронять монтаж
                log.warning("пульс задачи %s не поставлен: %s", job_id, e)

    task = asyncio.create_task(beat())
    cancelled = False
    try:
        yield
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        with suppress(Exception):
            if cancelled:
                await redis.set(key, HOST, ex=RESTART_GRACE)
            else:
                await redis.delete(key)


async def source_job(job: Any) -> Any:
    """Задача, у которой лежат файлы исходника.

    У версии из редактора сцен и у обложки своих файлов нет: они собираются из
    исходника ТОЙ задачи, от которой сделаны (`Job.root_id`). У обычного ролика
    это он сам.
    """
    root_id = getattr(job, "root_id", None)
    if not root_id:
        return job
    origin = await repo.get_job(root_id)
    if origin is None or origin.files_purged_at is not None:
        raise JobError("Исходный файл потерялся. Пришлите видео ещё раз.", "source_lost")
    return origin


async def build_version(
    job: Any, src_path: Path, work: Path, options: JobOptions,
    top_path: Path | None, music_path: Path | None, publish: Any,
) -> Any:
    """Версия ролика из редактора сцен: правленый лист задачи → ролик."""
    from src.core.edl import EDL
    from src.pipeline.reedit import render_edit, stage_pictures

    if not job.edl:
        raise JobError("Монтажный лист не сохранился, поэтому пересобрать ролик не получится.", "edl_missing")
    edl = EDL(**job.edl)
    edl.preset = job.preset
    await stage_pictures(edl, work, storage.download)
    return await render_edit(
        edl, src_path, work,
        options=options, cut_pauses=options.cut, cfg=settings,
        top_path=top_path, music_file=music_path, progress=publish,
    )


async def build_cover(job: Any, work: Path, publish: Any) -> str:
    """Обложка для ролика: кадр исходника (или фото человека) + надпись в стиле.

    Задача обложки (`Job.kind == "cover"`) несёт заказ в `options["cover"]`:
    стиль, текст и, если человек прислал своё фото, ключ файла. Возвращает ключ
    готовой картинки в хранилище.
    """
    from src.pipeline.cover import CoverError, make_cover

    spec = (job.options or {}).get("cover") or {}
    await publish("Скачиваю файл", 0.05, "download")
    if spec.get("source") == "graphic":
        src = None
    elif spec.get("photo_key"):
        src = work / "photo.jpg"
        await storage.download(spec["photo_key"], src)
    else:
        origin = await source_job(job)
        src = await fetch_source(origin, work / "source.mp4")
        if getattr(origin, "source_parts", None):
            src = await join_source_parts(origin, src, work)
    await publish("Рисую обложку", 0.4, "cover")
    out = work / "cover.jpg"
    try:
        await asyncio.to_thread(
            make_cover, src, out,
            text=str(spec.get("text") or ""), style=str(spec.get("style") or ""),
            from_video=src is not None and not spec.get("photo_key"),
            format=str(spec.get("format") or "portrait"),
        )
    except CoverError as e:
        raise JobError(str(e), "cover_failed")
    await publish("Загружаю результат", 0.95, "upload")
    key = storage.key_for(RESULTS, str(job.id), "cover.jpg")
    await storage.upload(out, key, content_type="image/jpeg")
    return key


async def fetch_source(job: Any, dst: Path) -> Path:
    """Кладёт исходник джоба в `dst`, откуда бы он ни был доступен.

    Локальный Bot API оставляет файл на общем томе — тогда качать из S3 незачем.
    """
    if job.source_local_path and Path(job.source_local_path).exists():
        shutil.copy2(job.source_local_path, dst)
        return dst
    if job.source_key:
        await storage.download(job.source_key, dst)
        return dst
    raise JobError("Исходный файл потерялся. Пришлите видео ещё раз.", "source_lost")


def part_key(job_id: Any, index: int, *, source_key: str | None = None) -> str:
    """Ключ дополнительного куска рядом с исходником, независимо от даты монтажа."""
    filename = f"part{index}.mp4"
    if source_key:
        return str(PurePosixPath(source_key).with_name(filename))
    return storage.key_for(SOURCES, str(job_id), filename)


async def join_source_parts(job: Any, src: Path, work: Path) -> Path:
    """Ролик из нескольких видео: докачать куски и склеить в один исходник.

    Склейка кладётся в хранилище НА МЕСТО исходника, а счётчик кусков
    обнуляется. Так перерендер и повтор задачи после перезапуска воркера видят
    обычный ролик из одного файла и не склеивают заново.
    """
    from src.pipeline.join import join_clips
    from src.core.video_limits import LongVideoAdmissionError

    count = int(getattr(job, "source_parts", None) or 0)
    if count <= 0:
        return src
    clips = [src]
    loaded_keys = []
    for i in range(1, count + 1):
        part = work / f"part{i}.mp4"
        key = part_key(job.id, i, source_key=job.source_key)
        try:
            try:
                await storage.download(key, part)
            except FileNotFoundError:
                # Старый приём мог сохранить кусок уже после смены даты исходника.
                legacy_key = part_key(job.id, i)
                if legacy_key == key:
                    raise
                key = legacy_key
                await storage.download(key, part)
        except FileNotFoundError as e:
            raise JobError("Исходный файл потерялся. Пришлите видео ещё раз.", "source_lost") from e
        loaded_keys.append(key)
        clips.append(part)
    joined = work / "joined.mp4"
    try:
        await asyncio.to_thread(join_clips, clips, joined)
    except LongVideoAdmissionError as exc:
        raise JobError("Длинный ролик не соответствует ограничениям сжатого исходника.", exc.code) from exc
    for clip in clips:
        clip.unlink(missing_ok=True)
    joined.replace(src)
    if job.source_key:
        await storage.upload(src, job.source_key, content_type="video/mp4")
        await repo.update_job(job.id, source_parts=0)
        for key in loaded_keys:
            with suppress(Exception):  # кусок доберёт уборка хранилища по сроку
                await storage.delete(key)
    return src


async def fetch_top_source(job: Any, dst: Path) -> Path | None:
    """Верхнее видео режима «Два видео» или `None`, если ролик из одного.

    Ключа нет, а лист говорит, что кадр поделён, — исходник снят уборкой по
    сроку хранения. Перерендер тогда собрал бы другой ролик, поэтому это тот же
    понятный отказ, что и у пропавшего нижнего.
    """
    key = getattr(job, "top_source_key", None)
    if not key:
        if (getattr(job, "edl", None) or {}).get("split_until") is not None:
            raise JobError("Исходный файл потерялся. Пришлите видео ещё раз.", "source_lost")
        return None
    try:
        await storage.download(key, dst)
    except FileNotFoundError as e:
        raise JobError("Исходный файл потерялся. Пришлите видео ещё раз.", "source_lost") from e
    return dst


async def fetch_music(job: Any, dst_dir: Path) -> Path | None:
    """Звук рилса, выбранный фоном, или `None`, если музыки нет.

    В отличие от исходников, пропажа трека — не отказ: ролик собирается без
    музыки, а подпись к нему говорит об этом (`music_lost`).
    """
    key = getattr(job, "music_key", None)
    if not key:
        return None
    dst = Path(dst_dir) / ("music" + (Path(key).suffix or ".m4a"))
    try:
        await storage.download(key, dst)
    except Exception as e:  # noqa: BLE001 — без музыки ролик всё равно едет
        log.warning("задача %s: трек %s не скачался — ролик без музыки: %s", job.id, key, e)
        dst.unlink(missing_ok=True)
        return None
    return dst


# --------------------------------------------------------------------------- задача


async def process_job(ctx: dict[str, Any], job_id: str) -> dict[str, Any]:
    """Полный прогон одного ролика: скачать → обработать → залить → отметить."""
    redis = ctx["redis"]
    job = await repo.get_job(job_id)
    if job is None:
        raise RuntimeError(f"задача {job_id} не найдена в БД")

    # Вторая попытка бывает только после отмены: выкладка перезапустила воркер
    # посреди ролика. Прошлая попытка оставила задачу RUNNING — её и подхватываем.
    #
    # ⚠ Потоки отменённой попытки (ffmpeg, ASR) отмена не убивает, и двойного
    # прогона здесь нет только потому, что очередь `cpu` читает одна служба:
    # systemd поднимает новый процесс после того, как старый вышел или убит по
    # `TimeoutStopSec`. Второй воркер на ту же очередь эту гарантию снимает.
    resume = ctx.get("job_try", 1) > 1
    if not await repo.mark_running(job.id, resume=resume):
        # В работу берётся только задача из очереди. Сюда попадает та, которую
        # arq вернул в очередь после смерти воркера (ключ `in-progress` живёт
        # `job_timeout`) и которую сторож уже освободил, вернув ролик на баланс.
        # Собрать её второй раз значило бы отдать видео бесплатно.
        log.warning("задача %s уже не в очереди (%s) — второй прогон не нужен", job.id, job.status)
        return {"job_id": str(job.id), "skipped": "not_queued"}

    work = Path(settings.work_dir) / str(job.id)
    work.mkdir(parents=True, exist_ok=True)

    async def publish(stage: str, share: float, key: str | None = None) -> None:
        # `stage` — русский заголовок для логов и старых читателей, `stage_key` —
        # то, по чему интерфейс покажет стадию на языке пользователя.
        key = key or STAGE_KEYS_BY_TITLE.get(stage)

        async def write() -> None:
            await redis.set(
                progress_key(str(job.id)),
                json.dumps(
                    {"stage": stage, "stage_key": key, "progress": share}, ensure_ascii=False
                ),
                ex=PROGRESS_TTL,
            )
            await repo.update_job(job.id, stage=stage[:32], progress=share)

        # Прогресс — это полоса в чате, а не часть ролика: обрыв связи с
        # очередью или базой не повод бросать монтаж на середине.
        try:
            await asyncio.wait_for(write(), PUBLISH_TIMEOUT)
        except LINK_ERRORS as e:
            log.warning(
                "задача %s: прогресс «%s» не записан: %s: %s", job.id, stage, type(e).__name__, e
            )

    async def finish(result_key: str, *, files: tuple[str, ...] = (), **values: Any) -> bool:
        """Записать итог и показать его наблюдателю. False — задачу уже сняли.

        `files` — что залито в хранилище (мастер и копия для чата); по умолчанию
        только `result_key`."""
        if not await through_outage(
            "запись итога",
            lambda: repo.finish_if_running(job.id, result_key=result_key, stage="done", **values),
        ):
            # Сторож не дождался пульса: ролик возвращён на баланс, пользователю
            # сказано про неудачу. Отдать видео теперь — подарить его.
            log.warning(
                "задача %s: готова, но её уже сняли и вернули ролик на баланс — результат не отдаю",
                job.id,
            )
            for key in files or (result_key,):
                with suppress(Exception):
                    await storage.delete(key)
            return False
        with suppress(Exception):  # итог уже в базе, наблюдатель сверится с ней
            await redis.set(
                progress_key(str(job.id)),
                json.dumps({"stage": "done", "progress": 1.0, "result_key": result_key}),
                ex=PROGRESS_TTL,
            )
        return True

    llm = LLMClient(usage_sink=_usage_sink(job.id))

    try:
        # Пульс — вокруг всей работы: пока он есть, сторож зависших задач знает,
        # что воркер жив, и не трогает задачу, сколько бы она ни шла.
        async with heartbeat(redis, str(job.id)):
            if getattr(job, "kind", "video") == "cover":
                # Обложка — та же задача по жизненному циклу (полоса, возврат
                # токенов, доставка в чат), но без монтажа.
                result_key = await build_cover(job, work, publish)
                if not await finish(result_key):
                    return {"job_id": str(job.id), "skipped": "reaped"}
                return {"job_id": str(job.id), "result_key": result_key, "kind": "cover"}

            # Файлы исходника — у самой задачи, а у версии из редактора — у
            # той, от которой она сделана.
            edited = bool(getattr(job, "root_id", None))
            origin = await source_job(job)
            await publish("Скачиваю файл", 0.01, "download")
            src_path = await fetch_source(origin, work / "source.mp4")
            if getattr(origin, "source_parts", None):
                await publish("Склеиваю видео", 0.02, "join")
                src_path = await join_source_parts(origin, src_path, work)
            top_path = await fetch_top_source(origin, work / "top.mp4")
            has_own_music = bool(getattr(job, "music_key", None))
            music_path = await fetch_music(job if has_own_music else origin, work)
            if edited and has_own_music and music_path is None:
                raise JobError("Аудиофайл не загрузился. Добавьте его в редакторе ещё раз.", "edit_music_lost")

            options = JobOptions.from_stored(job.options)
            if edited:
                result = await build_version(
                    job, src_path, work, options, top_path, music_path, publish
                )
            else:
                result = await process_video(
                    src_path,
                    work,
                    preset=job.preset,
                    llm=llm,
                    progress=publish,
                    cut_pauses=options.cut,
                    cfg=settings,
                    options=options,
                    top_src=top_path,
                    music_file=music_path,
                )

            await publish("Загружаю результат", 0.99, "upload")
            result_key = storage.key_for(RESULTS, str(job.id), "result.mp4")
            files = await upload_result(result.output, result_key)
            # Warm the bounded trial cache while the local worker still has the
            # master. If prewarming fails, delivery retries the safe derivative;
            # a completed clean master is never discarded or exposed as fallback.
            if isinstance(storage, LocalStorage) and not isinstance(storage, RemoteStorage):
                try:
                    if not await repo.clean_export_unlocked(job.user_id):
                        await trial_preview.ensure_preview(result_key, settings, master=result.output)
                except Exception as exc:
                    log.warning("trial preview cache warmup failed (%s)", type(exc).__name__)

            if not await finish(
                result_key,
                files=files,
                result_duration=round(result.edl.out_duration, 2),
                source_duration=result.info.duration,
                edl=json.loads(result.edl.model_dump_json()),
                words={
                    "words": [w.model_dump() for w in result.asr.words],
                    "language": result.asr.language,
                },
                timings=result.timings,
                edl_from_llm=result.edl_from_llm,
                cost_usd=llm.total_cost(),
            ):
                return {"job_id": str(job.id), "skipped": "reaped"}
            if not edited:
                # Версия — тот же ролик с правками, а не ещё один смонтированный.
                with suppress(Exception):  # счётчик не повод ронять отданный ролик
                    await repo.bump_videos_done(job.user_id)
            return {"job_id": str(job.id), "result_key": result_key, **result.summary()}

    except JobError as e:
        # Понятная пользователю причина: показываем как есть.
        log.warning("задача %s отклонена: %s", job.id, e)
        await _settle_failure(
            redis,
            job.id,
            str(e),
            e.code,
            {"stage": "failed", "progress": 0.0, "error": str(e), "error_code": e.code},
        )
        raise
    except Exception as e:  # noqa: BLE001 — любая другая поломка тоже должна дойти до юзера
        log.exception("задача %s упала", job.id)
        await _settle_failure(
            redis,
            job.id,
            f"{type(e).__name__}: {e}",
            "failed",
            {
                "stage": "failed",
                "progress": 0.0,
                "error": "Не получилось смонтировать этот ролик. Мы записали ошибку.",
                "error_code": "failed",
            },
        )
        raise
    finally:
        if not settings.debug:
            shutil.rmtree(work, ignore_errors=True)
        else:
            log.info("DEBUG=1: рабочая папка сохранена — %s", work)


async def _settle_failure(
    redis: Any, job_id: uuid.UUID, error: str, code: str, shown: dict[str, Any]
) -> None:
    """Ролик не получился: отметить, вернуть оплату, сказать наблюдателю.

    Ничто здесь не имеет права заслонить исходную ошибку прогона. Если до базы
    не достучаться и после ожидания, задача остаётся RUNNING без пульса — её
    снимет и вернёт на баланс сторож.
    """
    try:
        await through_outage(
            "запись отказа", lambda: repo.mark_failed(job_id, error, code=code)
        )
    except Exception as e:  # noqa: BLE001
        log.error("задача %s: отказ не записан, задачу снимет сторож: %s", job_id, e)
        return
    await _refund(job_id)
    with suppress(Exception):
        await redis.set(
            progress_key(str(job_id)), json.dumps(shown, ensure_ascii=False), ex=PROGRESS_TTL
        )


async def _refund(job_id: uuid.UUID) -> None:
    """Ролик не получился — оплата за него возвращается, в том числе за «короткое
    видео» и «нет речи». Платят за готовый монтаж, а не за попытку."""
    try:
        if await repo.refund_job(job_id):
            log.info("задача %s: ролик возвращён на баланс", job_id)
    except Exception as e:  # noqa: BLE001 — возврат не должен скрыть исходную ошибку
        log.error("задача %s: НЕ удалось вернуть ролик на баланс: %s", job_id, e)


def _usage_sink(job_id: uuid.UUID):
    async def sink(usage: Usage) -> None:
        try:
            await repo.record_llm_call(usage, job_id)
        except Exception as e:  # noqa: BLE001 — учёт не должен ронять рендер
            log.warning("не записал расход токенов: %s", e)

    return sink


async def rerender_job(ctx: dict[str, Any], job_id: str, preset: str) -> dict[str, Any]:
    """Перерендер из сохранённого EDL с другим пресетом — без ASR и LLM (§0.4)."""
    from src.core.edl import EDL
    from src.core.preset import load_preset
    from src.core.camera import filmed_plan
    from src.pipeline.audio_post import build_audio
    from src.core.track import load_track
    from src.pipeline.crop import autocrop, framing_spans
    from src.pipeline.fps import to_output_fps
    from src.pipeline.cut import apply_cuts
    from src.pipeline.job import _measure_behind, _measure_luma
    from src.pipeline.probe import probe
    from src.pipeline.reedit import stage_pictures
    from src.pipeline.render import arender_remotion, render_ass
    from src.pipeline.split import stage_split

    started = time.monotonic()
    redis = ctx["redis"]
    job = await repo.get_job(job_id)
    if job is None:
        await _rerender_failed(redis, job_id, preset, "failed")
        # No verified user exists for this missing job; do not invent an audit actor.
        raise RuntimeError(f"задача {job_id} не найдена")

    await audit.record(user_id=job.user_id, source="worker", action="rerender_running",
                       outcome="started", reference_id=job.id)
    work = Path(settings.work_dir) / f"{job.id}-rerender"
    cancelled = False
    try:
        if not job.edl:
            raise JobError("Монтажный лист не сохранился, поэтому пересобрать ролик не получится.", "edl_missing")
        work.mkdir(parents=True, exist_ok=True)
        # У версии из редактора сцен исходник лежит у исходной задачи.
        origin = await source_job(job)
        src_path = await fetch_source(origin, work / "source.mp4")
        edl = EDL(**job.edl)
        edl.preset = preset
        # Свои картинки версии скачиваются заново, а вставка, файла которой в
        # кеше уже нет, выпадает — иначе рендер падал бы на пустом пути.
        await stage_pictures(edl, work, storage.download)

        # Тяжёлое — в рабочий поток, по той же причине, что и в `process_video`:
        # loop обязан дышать, иначе воркер не слышит SIGTERM от выкладки.
        info = await asyncio.to_thread(probe, src_path)
        # Перерендер меняет ТЕМУ, а выбранные пользователем цвет выделения и
        # шрифт сохраняет: он выбирал цвет и шрифт, а не «цвет конкретной темы».
        # Шрифт берётся из листа, если он там есть, и из опций задачи иначе: лист
        # пишется этим же выбором (`process_video`), а у листов, сохранённых до
        # появления поля, его нет вовсе.
        options = JobOptions.from_stored(job.options)
        # Настройки ЭТОГО ролика: галочки задачи (студийный звук, слежение за
        # головой, переходы, полоса, 60 к/с) действуют и на перерендер — он
        # обязан дать тот же ролик в другой теме (`options.job_settings`).
        cfg = job_settings(settings, options)
        style = apply_grade(
            apply_font(
                apply_accent(load_preset(preset), options.accent), edl.font or options.font
            ),
            options.grade,
        )
        # Нарезка — решение пользователя, и перерендер обязан его повторить: без
        # этого ролик, смонтированный без вырезания пауз, при смене темы
        # нарезался бы, а субтитры и звук разъехались бы с картинкой.
        cut_path = work / "cut.mp4"
        if options.cut:
            await asyncio.to_thread(
                apply_cuts, edl, src_path, cut_path, info=info, cfg=cfg,
                defer_video=edl.split_until is None,
            )
        else:
            await asyncio.to_thread(shutil.copy2, src_path, cut_path)
        # Звук собирается заново, как и в основном прогоне. Без этого шага ролик
        # после смены темы выходил с голой дорожкой нарезки: без подложки, без
        # звуковых акцентов и с громкостью не той темы. Расстановка эффектов
        # берётся из листа (`build_audio` переиспользует `edl.sfx`), галочка
        # «звуки» — из опций задачи. Сбой не роняет перерендер: тогда в ролике
        # остаётся звук нарезки, как было раньше.
        audio_path: str | None = None
        if settings.audio_post_enabled:
            try:
                track = await asyncio.to_thread(
                    build_audio,
                    edl, cut_path, work / "audio.wav", preset=style,
                    apply_cuts=options.cut, sfx=options.sfx, cfg=cfg,
                    music_file=await fetch_music(job if getattr(job, "music_key", None) else origin, work),
                )
                if track is not None:
                    audio_path = str(track.path)
            except Exception as e:  # noqa: BLE001 — без звукового поста ролик всё равно едет
                log.warning("перерендер %s: звуковой пост пропущен: %s", job.id, e)
        # Пресет и крупность передаются ЯВНО. Без них перерендер брал цветокор из
        # `cfg.default_preset`, а не из пресета задачи, и снимал весь ролик одной
        # крупностью — то есть §0.4 «сохранённый EDL + другой пресет = новое
        # видео» выполнялся только для субтитров. `autocrop` про эту деградацию
        # предупреждает в своём докстринге; правка была за владельцем вызова.
        if edl.split_until is not None:
            # «Два видео»: момент раскрытия — из листа, не заново. Пересчёт по
            # окнам новой темы дал бы другую склейку из того же листа.
            top_path = await fetch_top_source(origin, work / "top.mp4")
            vertical = await asyncio.to_thread(
                stage_split,
                cut_path, top_path, work / "vertical.mp4",
                until=edl.split_until,
                out_duration=edl.out_duration if options.cut else info.duration,
                work_dir=work, cfg=cfg,
                preset=style, framing=framing_spans(edl, applied_cuts=options.cut),
                track_out=work / "track.json",
            )
        else:
            vertical = await asyncio.to_thread(
                autocrop,
                cut_path, work / "vertical.mp4", work_dir=work, cfg=cfg,
                preset=style, framing=framing_spans(edl, applied_cuts=options.cut),
                track_out=work / "track.json",
            )
        vertical = await asyncio.to_thread(
            to_output_fps, vertical, work / "smooth.mp4",
            info=await asyncio.to_thread(probe, vertical), work_dir=work, cfg=cfg,
        )
        staged_info = await asyncio.to_thread(probe, vertical)

        # Яркость фона под субтитрами — заново: в листе лежит замер прошлого
        # прогона, а там были другой кроп и другая тема (`pipeline.luma`: «старое
        # значение — не замер»). Правило контраста по чужому числу красило бы
        # текст под фон, которого в этом ролике нет.
        await asyncio.to_thread(
            _measure_luma, edl, vertical, preset=style, cut_pauses=options.cut, cfg=cfg
        )

        # Трек считается заново, а не берётся из кеша задачи. MOTION_PLAN просит
        # кешировать его в MinIO и не пересчитывать, но здесь всё равно заново
        # идёт и нарезка, и кроп — а трек живёт в координатах ВЫХОДНОГО кадра,
        # которые от пресета зависят (другая крупность — другое окно). Кеш дал бы
        # экономию на одном проходе YuNet ценой трека, который врёт про кадр.
        # Маска человека под титр — тоже заново и по той же причине: кроп
        # другой, значит и кадры титра другие.
        behind = await asyncio.to_thread(
            _measure_behind, edl, vertical, work, preset=style, cut_pauses=options.cut,
            backend=settings.render_backend, cfg=cfg,
        )
        # Галочка «Движение камеры» — из опций задачи: у листов, сохранённых до
        # появления `EDL.camera`, её в листе нет.
        edl.camera = edl.camera and options.camera
        plan = filmed_plan(
            edl, str(vertical), backend=settings.render_backend,
            video_duration=staged_info.duration, fps=int(round(staged_info.fps)),
            width=staged_info.width, height=staged_info.height,
            preset=style, apply_cuts=options.cut, audio_path=audio_path, cfg=cfg,
            track=load_track(work / "track.json"),
            behind=behind,
        )
        out = work / "result.mp4"
        if settings.render_backend == "ass":
            await asyncio.to_thread(render_ass, plan, out, work_dir=work, cfg=cfg)
        else:
            await arender_remotion(plan, out, assets_dir=work, job_key=work.name, cfg=cfg)

        key = storage.key_for(RESULTS, f"{job.id}-{preset}", "result.mp4")
        await upload_result(out, key)
        await redis.set(
            progress_key(f"{job_id}:{preset}"),
            json.dumps({
                "stage": "done",
                "progress": 1.0,
                "result_key": key,
                "duration_seconds": time.monotonic() - started,
            }),
            ex=PROGRESS_TTL,
        )
        await audit.record(user_id=job.user_id, source="worker", action="rerender_done",
                           outcome="done", reference_id=job.id)
        return {"job_id": str(job.id), "preset": preset, "result_key": key}
    except asyncio.CancelledError:
        # Выкладка перезапускает воркер: arq поставит перерендер заново, поэтому
        # сообщать об отказе рано, а место в очереди остаётся за пользователем.
        cancelled = True
        raise
    except JobError as e:
        log.warning("перерендер %s в «%s» отклонён: %s", job.id, preset, e)
        await _rerender_failed(redis, job_id, preset, e.code)
        await audit.record(user_id=job.user_id, source="worker", action="rerender_failed",
                           outcome="failed", reference_id=job.id, error_code=e.code)
        raise
    except Exception as exc:  # noqa: BLE001 — поломка обязана дойти до чата, а не только до лога
        log.exception("перерендер %s в «%s» упал", job.id, preset)
        await _rerender_failed(redis, job_id, preset, "failed")
        code = {
            "ProcError": "render_process_error", "CalledProcessError": "render_process_error",
            "TimeoutError": "render_timeout", "ReadTimeout": "render_timeout",
            "ConnectTimeout": "render_timeout", "MemoryError": "render_memory",
            "ConnectionError": "render_connection", "ConnectionRefusedError": "render_connection",
            "ConnectError": "render_connection",
        }.get(type(exc).__name__, "failed")
        if isinstance(exc, OSError) and exc.errno == 28:
            code = "render_disk_full"
        await audit.record(user_id=job.user_id, source="worker", action="rerender_failed",
                           outcome="failed", reference_id=job.id, error_code=code)
        raise
    finally:
        if not settings.debug:
            shutil.rmtree(work, ignore_errors=True)
        # Замок пользователя снимается на любом выходе, кроме отмены.
        user_id = getattr(job, "user_id", None)
        if user_id is not None and not cancelled:
            with suppress(Exception):
                await redis.delete(rerender_lock_key(user_id))


async def _rerender_failed(redis: Any, job_id: str, preset: str, code: str) -> None:
    """Сообщить наблюдателю в чате, что перерендер не получился.

    Наблюдатель читает только этот ключ. Без записи пользователь три часа смотрел
    на «Пересобираю…»: в базе перерендер не живёт, и сторож его не видит.
    Сама запись не имеет права скрыть исходную ошибку — отсюда `suppress`.
    """
    with suppress(Exception):
        await redis.set(
            progress_key(f"{job_id}:{preset}"),
            json.dumps({"stage": "failed", "progress": 0.0, "error_code": code}),
            ex=PROGRESS_TTL,
        )


# Запас от последнего пульса до приговора. Больше срока жизни ключа — иначе
# сторож успеет застать живую задачу в промежутке между двумя ударами.
STUCK_GRACE = 5 * 60
# Ожидание в очереди, после которого задача считается потерянной. Длинное
# намеренно: пул `cpu` берёт один ролик за раз при потолке очереди в несколько
# задач, и честное ожидание здесь измеряется часами. Короткая отсечка снимала бы
# задачи, которые просто стоят за долгим роликом.
QUEUED_MAX_WAIT = 6 * 3600


async def recover_queued_jobs(ctx: dict[str, Any]) -> int:
    """Восстанавливает очередь из БД, если процесс не успел опубликовать задачу."""
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=QUEUED_MAX_WAIT)
    restored = 0
    for job_id in await repo.ready_queued_job_ids(cutoff):
        # ARQ атомарно пропускает существующий ID. Статус и баланс не трогаем:
        # единственный переход из QUEUED в RUNNING по-прежнему у воркера.
        if await publish_processing_job(ctx["redis"], job_id):
            restored += 1
            log.info("очередь: восстановлена задача %s", job_id)
    return restored


async def reap_stuck_jobs(ctx: dict[str, Any]) -> dict[str, int]:
    """Освобождает задачи, за которыми больше некому следить.

    Воркера снимают не по своей воле: выкладка перезапускает службу, OOM-killer
    убивает процесс на тяжёлом ролике. Запись в БД остаётся RUNNING навсегда, и
    потерянная задача навсегда занимает место в очереди, а списанные токены не
    возвращаются на баланс.

    Живую задачу от мёртвой отличает только пульс в Redis. Поэтому: сначала
    отсечка по времени (кандидаты, которым пульс уже пора было поставить),
    потом проверка пульса — и лишь затем приговор.

    ⚠ Потеря самого Redis (flush, переезд) выглядит отсюда как смерть всех
    воркеров: задачи в работе будут сняты и возвращены на баланс. Это
    осознанный перекос в пользу пользователя — в той же аварии теряется и
    очередь, то есть почти всегда он прав.
    """
    redis = ctx["redis"]
    now = datetime.now(timezone.utc)
    jobs = await repo.jobs_to_reap(
        running_before=now - timedelta(seconds=STUCK_GRACE),
        queued_before=now - timedelta(seconds=QUEUED_MAX_WAIT),
    )
    reaped = {"running": 0, "queued": 0}
    for job in jobs:
        queued = job.status == JobStatus.QUEUED
        if not queued and await redis.exists(heartbeat_key(str(job.id))):
            continue  # воркер жив, ролик просто долгий
        try:
            # Приговор условный: статус обязан быть всё тем же, по которому
            # задачу выбрали. Пульс снимается в конце прогона, поэтому между
            # выборкой и этой строкой ролик мог как раз доделаться — и возврат
            # за него был бы подарком вдобавок к видео.
            if not await repo.fail_if_still(
                job.id,
                "воркер не довёл задачу до конца: пульс пропал"
                if not queued
                else f"задача простояла в очереди больше {QUEUED_MAX_WAIT // 3600} ч",
                code="worker_lost",
                expect=job.status,
            ):
                log.info("сторож: задача %s разошлась с выборкой, оставляю как есть", job.id)
                continue
            await _refund(job.id)
            # Наблюдатель в чате читает прогресс из Redis, а не из БД: без этой
            # записи пользователь так и смотрел бы на полосу.
            await redis.set(
                progress_key(str(job.id)),
                json.dumps(
                    {"stage": "failed", "progress": 0.0, "error_code": "worker_lost"},
                    ensure_ascii=False,
                ),
                ex=PROGRESS_TTL,
            )
        except Exception as e:  # noqa: BLE001 — одна задача не должна оставить висеть остальные
            log.error("сторож: задачу %s освободить не удалось: %s", job.id, e)
            continue
        reaped["queued" if queued else "running"] += 1
        log.warning("сторож: задача %s освобождена (%s)", job.id, job.status)
    return reaped


# Общие папки внутри WORK_DIR: они не принадлежат ни одной задаче и живут
# своим сроком, поэтому у них смотрятся ФАЙЛЫ, а не сама папка. Снести их
# целиком по mtime папки означало бы выбросить живой кеш вместе с содержимым.
#
# `media-cache` — копии готовых роликов для перемотки в приложении.
# `broll-cache` — скачанные и НАРИСОВАННЫЕ вставки. Второе стоит денег:
# суточный срок сжигал оплаченные генерации каждый день заново, поэтому у него
# свой срок из конфига.
def _shared_caches() -> dict[str, float]:
    day = 24 * 3600
    return {
        "media-cache": day,
        "broll-cache": max(1, settings.broll_cache_days) * day,
    }


async def cleanup_old_files(ctx: dict[str, Any]) -> int:
    """Периодическая уборка рабочих папок, переживших падение воркера."""
    removed = 0
    now = datetime.now(timezone.utc).timestamp()
    cutoff = now - 24 * 3600
    # Брошенный приём файла из приложения — не папка задачи: за ним никто не
    # придёт, а держит он до гигабайта на свободном диске в 14 ГБ. Сутки для
    # него слишком долго. Живому приёму два часа не помеха: папка создаётся в
    # начале загрузки, и двух часов хватает даже гигабайту на мобильной сети.
    upload_cutoff = now - 2 * 3600
    root = Path(settings.work_dir)
    shared = _shared_caches()
    for child in root.iterdir() if root.exists() else []:
        if child.name in shared:
            continue  # не папка задачи — чистится пофайлово ниже
        if not child.is_dir():
            continue
        # Треки по ссылке и из редактора — такие же временные приёмы.
        upload = child.name.startswith((UPLOAD_PREFIX, CLAIMED_PREFIX, MUSIC_PREFIX, EDIT_MUSIC_PREFIX))
        if child.stat().st_mtime < (upload_cutoff if upload else cutoff):
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
    for name, ttl in shared.items():
        cache = root / name
        stale = now - ttl
        for f in cache.rglob("*") if cache.is_dir() else []:
            if f.is_file() and f.stat().st_mtime < stale:
                f.unlink(missing_ok=True)
                removed += 1
    if removed:
        log.info("уборка: удалено %d старых рабочих папок и файлов кеша", removed)
    return removed


# Удаление по сроку: запас к сроку для прохода по самому хранилищу. Файлы задач
# удаляются точно в срок по базе, а проход по хранилищу подбирает то, чего база
# не знает (ролики перерендера), — и запас гарантирует, что он никогда не
# опередит учёт и не сотрёт файл задачи, пока та ещё не помечена.
STORAGE_SWEEP_GRACE = 24 * 3600


async def purge_expired_files(ctx: dict[str, Any]) -> dict[str, int]:
    """Удаляет исходники и готовые ролики старше `STORAGE_RETENTION_DAYS`.

    Ролик у пользователя уже лежит в чате — Telegram хранит его сам. На сервере
    копия нужна только для перерендера в другой стиль и плеера в приложении, и
    держать её вечно при 14 ГБ свободного диска нельзя.
    """
    from datetime import timedelta

    days = settings.storage_retention_days
    if days <= 0:
        return {"jobs": 0, "files": 0, "swept": 0}
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    jobs = await repo.jobs_with_expired_files(cutoff)
    files = 0
    for job in jobs:
        keys = {job.source_key, getattr(job, "top_source_key", None),
                getattr(job, "music_key", None), job.result_key,
                # Копия для чата лежит рядом с мастером (`upload_result`).
                fit.chat_key(job.result_key) if job.result_key else None}
        # Куски несклеенного ролика (задача упала до склейки).
        keys |= {
            part_key(job.id, i, source_key=job.source_key)
            for i in range(1, int(getattr(job, "source_parts", None) or 0) + 1)
        }
        for key in keys - {None}:
            try:
                await storage.delete(key)
                files += 1
            except Exception as e:  # noqa: BLE001 — один битый ключ не должен стопорить уборку
                log.warning("задача %s: не удалил %s: %s", job.id, key, e)
        await repo.mark_files_purged(job.id)

    swept = await storage.delete_older_than(cutoff - timedelta(seconds=STORAGE_SWEEP_GRACE))
    if jobs or swept:
        log.info(
            "срок хранения %d дн.: задач %d, файлов задач %d, прочих файлов %d",
            days, len(jobs), files, swept,
        )
    return {"jobs": len(jobs), "files": files, "swept": swept}


# --------------------------------------------------------------------------- воркеры


async def startup(ctx: dict[str, Any]) -> None:
    setup_logging(settings.log_level)
    repo.init_engine(settings)
    await storage.ensure_bucket_async()

    # Всё тяжёлое качаем на старте, а не внутри пользовательской задачи:
    # иначе первый ролик на новом языке упирается в 1.2 ГБ загрузки, а
    # оборвавшаяся закачка вешает задачу целиком.
    from src.pipeline.asr import prewarm

    try:
        await asyncio.to_thread(prewarm)
    except Exception as e:  # noqa: BLE001 — без прогрева работать можно, просто медленнее
        log.warning("прогрев ASR не удался (%s) — модели подтянутся на первом ролике", e)

    # Chromium скачивается один раз при старте, а не на каждый рендер (M5 ⚠).
    # Браузер нужен и бэкенду `ass`: его быстрая сборка снимает браузером кадры
    # с заголовком и графикой. Там он необязателен — без него ролик соберёт libass.
    from src.pipeline.render import ensure_browser, ensure_bundle

    try:
        await asyncio.to_thread(ensure_browser)
        await asyncio.to_thread(ensure_bundle)
    except Exception as e:  # noqa: BLE001
        if settings.render_backend == "remotion":
            raise
        log.warning("браузер для быстрой сборки не подготовлен (%s) — ролики соберёт libass", e)
    log.info("воркер поднят: очередь=%s", ctx.get("queue_name", "?"))


async def shutdown(ctx: dict[str, Any]) -> None:
    await repo.dispose_engine()


def _guard_erasure(fn):
    from functools import wraps
    from src.db import erasure

    @wraps(fn)
    async def guarded(ctx, job_id, *args):
        # No additional DB/Redis reads or connection held while off.
        if not settings.admin_erasure_enabled:
            return await fn(ctx, job_id, *args)
        job = await repo.get_job(job_id)
        if job is None:
            return {"skipped": "missing"}
        async with repo.session() as session:
            # Wait instead of skipping a paid queued job on contention.
            # Recheck after the lock: the job might have been erased.
            await erasure.worker_lock(session, job.user_id)
            if await repo.get_job(job_id) is None:
                return {"skipped": "missing"}
            lease = await erasure.acquire_worker_lease(job.user_id, job.id)
            redis = ctx["redis"]
            marker = erasure.worker_marker(job.id)
            cancelled = False
            try:
                # Durable DB lease independently survives a dead PG connection,
                # and Redis marks the worker in the existing queue service.
                await redis.set(marker, lease, ex=2 * JOB_TIMEOUT + RESTART_GRACE)
                return await fn(ctx, job_id, *args)
            except asyncio.CancelledError:
                # Thread/subprocess may still be winding down; never claim that
                # cancellation proves it stopped. Leave durable lease for review.
                cancelled = True
                raise
            finally:
                if not cancelled:
                    try:
                        await erasure.release_worker_lease(job.user_id, lease)
                    except Exception:
                        log.warning("erasure worker lease could not be released")
                    try:
                        await redis.eval(
                            "if redis.call('GET',KEYS[1]) == ARGV[1] then "
                            "return redis.call('DEL',KEYS[1]) else return 0 end",
                            1, marker, lease,
                        )
                    except Exception:
                        log.warning("erasure worker marker could not be released")
    return guarded


class WorkerSettings:
    """Пул `cpu`: ffmpeg и рендер. Тяжёлый, поэтому параллелизм маленький."""

    functions = [_guard_erasure(process_job), _guard_erasure(rerender_job)]
    cron_jobs = []
    on_startup = startup
    on_shutdown = shutdown
    queue_name = QUEUE_CPU
    health_check_key = f"{QUEUE_CPU}:{HOST}:health"
    health_check_interval = 15
    max_jobs = settings.max_concurrent_jobs
    job_timeout = JOB_TIMEOUT
    # На SIGTERM перестаём брать новые задачи и доделываем текущие монтажи.
    job_completion_wait = 1200
    keep_result = 3600
    # Упавший монтаж arq не повторяет при любом `max_tries`: повтор бывает только
    # после отмены, то есть когда выкладка перезапустила воркер посреди ролика.
    # С одной попыткой такая задача висела на своём проценте до сторожа, а потом
    # приходил отказ. Три — чтобы пережить и две выкладки подряд.
    max_tries = 3
    # При нескольких воркерах свободную задачу берёт тот, кто заглянул первым.
    poll_delay = float(os.environ.get("WORKER_POLL_DELAY", "") or 0.5)
    # arq читает это как атрибут-значение, а не как метод.
    redis_settings = redis_settings()


async def light_startup(ctx: dict[str, Any]) -> None:
    """Старт пула уборки: без прогрева распознавания и Chromium.

    Унаследованный `startup` грузил модель Whisper и браузер рендера — уборщику
    они не нужны, а в его лимит памяти на сервере это просто не помещается.
    """
    setup_logging(settings.log_level)
    repo.init_engine(settings)
    log.info("уборщик поднят")


class LightWorkerSettings(WorkerSettings):
    """Пул `light`: уборка и мелкие задачи, не занимает CPU-слот.

    ⚠ arq читает настройки из `__dict__` класса, а не через наследование: всё,
    что не объявлено здесь явно, для него не существует. Без явного
    `redis_settings` пул подключался к Redis по умолчанию, localhost:6379, — на
    общем сервере это оказался Redis соседнего проекта.
    """

    redis_settings = WorkerSettings.redis_settings
    on_shutdown = WorkerSettings.on_shutdown
    max_tries = WorkerSettings.max_tries
    keep_result = WorkerSettings.keep_result
    on_startup = light_startup
    functions = [cleanup_old_files, purge_expired_files, reap_stuck_jobs, recover_queued_jobs]
    # Раз в час: папки задач, переживших падение воркера, и файлы старше срока
    # хранения. Второе — сразу при старте тоже: после долгого простоя ждать час
    # незачем, а работа идемпотентна.
    #
    # Сторож зависших задач — раз в пять минут и обязательно при старте: самая
    # частая причина его работы это выкладка, а она перезапускает и этот пул.
    # Час ожидания означал бы час, в котором пользователь не может прислать
    # видео и не видит своих денег.
    cron_jobs = [
        cron(cleanup_old_files, minute=17, run_at_startup=False),
        cron(purge_expired_files, minute=47, run_at_startup=True),
        cron(reap_stuck_jobs, minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55},
             run_at_startup=True),
        cron(recover_queued_jobs, second=30, run_at_startup=True),
    ]
    queue_name = QUEUE_LIGHT
    health_check_key = f"{QUEUE_LIGHT}:{HOST}:health"
    health_check_interval = 15
    max_jobs = 4
    job_timeout = 600


class GpuWorkerSettings(WorkerSettings):
    """Пул `gpu`: ASR. На машине без GPU совпадает с cpu по поведению."""

    # Явно, а не наследованием: arq читает только `__dict__` класса.
    redis_settings = WorkerSettings.redis_settings
    on_startup = WorkerSettings.on_startup
    on_shutdown = WorkerSettings.on_shutdown
    max_tries = WorkerSettings.max_tries
    keep_result = WorkerSettings.keep_result

    functions = [_guard_erasure(process_job)]
    queue_name = QUEUE_GPU
    max_jobs = 1
    job_timeout = JOB_TIMEOUT
