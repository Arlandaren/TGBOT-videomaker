"""Подготовка исходников и постановка оплаченной задачи на монтаж."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from src.db import repo
from src.db.models import JobStatus
from src.storage.s3 import SOURCES, storage
from src.worker import tasks

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class VideoSources:
    primary: Path
    duration: float | None = None
    bot_api_path: str | None = None
    parts: tuple[Path, ...] = ()
    top: Path | None = None
    music: Path | None = None


class SubmissionError(RuntimeError):
    def __init__(self, stage: Literal["source", "queue"]):
        super().__init__(stage)
        self.stage = stage


async def _store_sources(job_id: UUID, sources: VideoSources) -> bool:
    key = storage.key_for(SOURCES, str(job_id), "source.mp4")
    await storage.upload(sources.primary, key, content_type="video/mp4")
    for index, part in enumerate(sources.parts, start=1):
        await storage.upload(part, tasks.part_key(job_id, index, source_key=key), content_type="video/mp4")
    top_key = None
    if sources.top is not None:
        top_key = storage.key_for(SOURCES, str(job_id), "top.mp4")
        await storage.upload(sources.top, top_key, content_type="video/mp4")
    music_key = None
    if sources.music is not None:
        candidate = storage.key_for(SOURCES, str(job_id), "music" + sources.music.suffix)
        try:
            content_type = "audio/mp4" if sources.music.suffix == ".m4a" else "application/octet-stream"
            await storage.upload(sources.music, candidate, content_type=content_type)
            music_key = candidate
        except Exception:  # без дополнительного трека ролик можно смонтировать
            log.warning("задача %s: не удалось сохранить музыку", job_id, exc_info=True)
    await repo.update_job(
        job_id, source_key=key, source_duration=sources.duration,
        source_local_path=sources.bot_api_path, source_parts=len(sources.parts) or None,
        top_source_key=top_key, music_key=music_key,
    )
    return music_key is not None


async def submit_video(job_id: UUID, sources: VideoSources | Awaitable[VideoSources]) -> bool:
    """Сохраняет исходники созданной задачи и отдаёт её воркеру. Возвращает, приложена ли музыка."""
    try:
        files = sources if isinstance(sources, VideoSources) else await sources
        music_attached = await _store_sources(job_id, files)
    except (Exception, asyncio.CancelledError) as exc:
        log.exception("задача %s: не удалось принять исходники", job_id)
        await repo.fail_if_still(job_id, f"приём файла: {exc}", expect=JobStatus.QUEUED, refund=True)
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise SubmissionError("source") from exc
    await enqueue_processing(job_id)
    return music_attached


async def enqueue_processing(job_id: UUID) -> None:
    """Публикует готовую задачу в ARQ, не возвращая деньги за уже начатый монтаж."""
    queue = None
    try:
        queue = await tasks.get_queue(tasks.QUEUE_CPU)
        await queue.enqueue_job("process_job", str(job_id), _job_id=str(job_id), _queue_name=tasks.QUEUE_CPU)
    except (Exception, asyncio.CancelledError) as exc:
        log.exception("задача %s: не удалось подтвердить постановку в очередь", job_id)
        failed = await repo.fail_if_still(
            job_id, f"постановка в очередь: {exc}", expect=JobStatus.QUEUED, refund=True,
        )
        if isinstance(exc, asyncio.CancelledError):
            raise
        # Ответ Redis мог потеряться после записи. Если воркер уже взял задачу,
        # она принята: нельзя переписывать статус или возвращать оплату.
        job = None if failed else await repo.get_job(job_id)
        if job is None or job.status not in (JobStatus.RUNNING, JobStatus.DONE):
            raise SubmissionError("queue") from exc
    finally:
        if queue is not None:
            try:
                await queue.close()
            except Exception:
                log.warning("задача %s: не удалось закрыть соединение с очередью", job_id, exc_info=True)
