"""Durable operational events, restricted to typed metadata.

Never put Telegram texts/captions, URLs, storage keys, invoices, file IDs, user
names, auth data, prompts, frame contents or arbitrary exception strings here.
Event IDs (including internal job/upload UUIDs) are not access credentials.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import ActivityEvent, Job

log = logging.getLogger(__name__)
RETENTION = timedelta(days=7)
# Keep all failed/rejected technical records for incident analysis. Normal
# activity expires after seven days; the error ledger contains only metadata.
ERROR_OUTCOMES = ("failed", "rejected")
_SAFE_CODE = re.compile(r"^[a-z][a-z0-9_.-]{0,47}$")
SOURCES = {"bot", "webapp", "worker", "job", "payment"}
OUTCOMES = {"attempt", "handled", "accepted", "rejected", "failed", "done", "started",
            "cancelled", "refunded"}
KINDS = {"video", "cover", "document", "video_note", "audio"}
# The allowlist is intentionally code, not user-supplied route/text values.
ACTIONS = {
    "start", "help", "language", "preset", "balance", "videos", "referral",
    "support", "channel", "channel_reward", "stats", "message", "callback", "video_upload",
    "file_upload", "video_note_upload", "photo", "audio", "voice",
    "invoice", "payment", "open_app", "upload_start", "upload_finish", "upload_cancel",
    "upload_chunk_error", "music", "send_video", "open_editor", "edit_video",
    "music_upload", "wish", "edit_media", "cover", "settings", "partner",
    "payment_history", "wata_order", "wata_status", "wata_decline", "job_created", "source_stored",
    "job_running", "job_done", "job_failed", "job_cancelled", "job_delivered",
    "job_refund", "trial_preview_failed", "rerender", "rerender_running", "rerender_done", "rerender_failed",
}


def _uuid(value: UUID | str | None) -> UUID | None:
    try:
        return UUID(str(value)) if value is not None else None
    except (ValueError, TypeError):
        return None


def _positive(value: int | float | None, *, max_value: int) -> int | float | None:
    if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= max_value:
        return value
    return None


async def add(
    session: AsyncSession, *, user_id: int, source: str, action: str, outcome: str,
    reference_id: UUID | str | None = None, kind: str | None = None,
    version: int | None = None, size_bytes: int | None = None,
    duration_s: float | None = None, http_status: int | None = None,
    error_code: str | None = None, event_key: str | None = None,
) -> None:
    if source not in SOURCES or action not in ACTIONS or outcome not in OUTCOMES:
        raise ValueError("unknown audit event")
    if type(user_id) is not int or not 0 < user_id < 2**63:
        raise ValueError("invalid audit user")
    # Dedupe keys are built in application code only (never sent to Telegram).
    await session.execute(insert(ActivityEvent).values(
        user_id=user_id, source=source, action=action, outcome=outcome,
        reference_id=_uuid(reference_id), kind=kind if kind in KINDS else None,
        version=_positive(version, max_value=10**7),
        size_bytes=_positive(size_bytes, max_value=2**53),
        duration_s=_positive(duration_s, max_value=86400),
        http_status=http_status if type(http_status) is int and 100 <= http_status <= 599 else None,
        error_code=error_code if isinstance(error_code, str) and _SAFE_CODE.fullmatch(error_code) else None,
        event_key=event_key,
    ).on_conflict_do_nothing(index_elements=["event_key"]))


async def record(**fields) -> None:
    """Audit storage failure must not fail a user's request or a completed render."""
    from src.db import repo
    try:
        async with asyncio.timeout(1.5):
            async with repo.session() as session:
                await add(session, **fields)
    except Exception as exc:  # no raw error string: may include SQL parameters
        log.warning("activity event could not be recorded: %s", type(exc).__name__)


async def add_safely(session: AsyncSession, **fields) -> None:
    """Isolate optional outbox writes inside the business transaction."""
    try:
        async with session.begin_nested():
            await add(session, **fields)
    except Exception as exc:
        log.warning("activity transaction savepoint failed: %s", type(exc).__name__)


async def job_event(session: AsyncSession, job: Job, action: str, outcome: str) -> None:
    # Same DB transaction as the job transition; retry of the same terminal event
    # does not produce another notification. A resumed job is a new attempt.
    key = f"job:{job.id}:{action}"
    if action == "job_running" and job.started_at is not None:
        key += f":{job.started_at.isoformat()}"
    await add_safely(
        session, user_id=job.user_id, source="job", action=action, outcome=outcome,
        reference_id=job.id, kind=job.kind, version=job.version,
        size_bytes=job.source_size,
        duration_s=job.result_duration if action == "job_done" else job.source_duration,
        error_code=job.error_code if action == "job_failed" else None, event_key=key,
    )


async def pending(*, since: datetime, limit: int = 12) -> list[ActivityEvent]:
    from src.db import repo
    cutoff = datetime.now(timezone.utc) - RETENTION
    async with repo.session() as session:
        rows = await session.execute(select(ActivityEvent).where(
            ActivityEvent.created_at >= since,
            or_(ActivityEvent.created_at >= cutoff, ActivityEvent.outcome.in_(ERROR_OUTCOMES)),
            ActivityEvent.published_at.is_(None),
        ).order_by(ActivityEvent.created_at, ActivityEvent.id).limit(limit))
        return list(rows.scalars())


async def published(ids: list[UUID]) -> None:
    from src.db import repo
    async with repo.session() as session:
        await session.execute(update(ActivityEvent).where(
            ActivityEvent.id.in_(ids), ActivityEvent.published_at.is_(None)
        ).values(published_at=datetime.now(timezone.utc)))


async def purge() -> None:
    from src.db import repo
    async with repo.session() as session:
        await session.execute(delete(ActivityEvent).where(
            ActivityEvent.created_at < datetime.now(timezone.utc) - RETENTION,
            ActivityEvent.outcome.not_in(ERROR_OUTCOMES),
        ))
