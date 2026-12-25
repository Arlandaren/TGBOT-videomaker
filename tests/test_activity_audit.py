"""Through the real bot/API entry points, outbox retry and DB transitions."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from aiogram import Bot, Dispatcher, Router
from aiogram.types import Chat, Message, Update, User
from aiohttp.test_utils import TestClient, TestServer

from src.bot import notify
from src.bot.middlewares.audit import OperationalAudit
from src.core.config import Settings
from src.db import audit, repo
from src.db.models import ActivityEvent, JobStatus
from src.webapp.auth import sign_init_data
from src.webapp.server import create_app

TOKEN = "123456:TEST-token"


class FakeBot:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    async def send_message(self, chat_id, text):
        if self.fail:
            raise RuntimeError("offline")
        self.sent.append((chat_id, text))


async def test_private_bot_actions_only_metadata(monkeypatch):
    captured = []

    async def record(**fields):
        captured.append(fields)

    monkeypatch.setattr(audit, "record", record)
    router = Router()

    @router.message()
    async def handle(_message):
        return None

    dp = Dispatcher()
    dp.message.outer_middleware(OperationalAudit())
    dp.include_router(router)
    bot = Bot(TOKEN)
    now = datetime.now(timezone.utc)
    try:
        for mid, kind, body in [(1, "private", "/start private-token"),
                                (2, "private", "private conversation"),
                                (3, "supergroup", "private conversation")]:
            await dp.feed_update(bot, Update(update_id=mid, message=Message(
                message_id=mid, date=now, chat=Chat(id=42, type=kind),
                from_user=User(id=42, is_bot=False, first_name="Private"),
                text=body,
            )))
    finally:
        await bot.session.close()
    assert [x["action"] for x in captured] == ["start", "message"]
    assert all(x["user_id"] == 42 for x in captured)
    assert "private-token" not in str(captured)
    assert "private conversation" not in str(captured)
    assert "Private" not in str(captured)


async def test_webapp_upload_attempts_authenticated_and_sanitized(tmp_path, monkeypatch):
    import json
    import time

    captured = []

    async def record(**fields):
        captured.append(fields)

    async def no_user(_user_id):
        return None

    monkeypatch.setattr(audit, "record", record)
    monkeypatch.setattr(repo, "get_user", no_user)
    cfg = Settings(_env_file=None, bot_token=TOKEN, work_dir=tmp_path,
                   webapp_chunk_mb=1, webapp_max_upload_mb=5)
    app = create_app(bot=None, cfg=cfg)
    signed = sign_init_data({"auth_date": str(int(time.time())),
                             "user": json.dumps({"id": 42, "first_name": "private"})}, TOKEN)
    headers = {"Authorization": f"tma {signed}"}
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/api/uploads", json={"size": 10})).status == 401
        over = await client.post("/api/uploads", json={"size": 6 * 1024**2}, headers=headers)
        assert over.status == 413
        response = await client.post("/api/uploads",
                                     json={"size": 10, "name": "private-file.mp4"},
                                     headers=headers)
        assert response.status == 200
        upload_id = (await response.json())["upload_id"]
        assert (await client.put(f"/api/uploads/{upload_id}?offset=0",
                                 data=b"secret", headers=headers)).status == 200
        assert (await client.put(f"/api/uploads/{upload_id}?offset=6",
                                 data=b"too-long", headers=headers)).status == 400
        assert (await client.delete(f"/api/uploads/{upload_id}", headers=headers)).status == 200

    assert [(x["action"], x["outcome"]) for x in captured] == [
        ("upload_start", "rejected"), ("upload_start", "accepted"),
        ("upload_chunk_error", "rejected"), ("upload_cancel", "accepted"),
    ]
    assert captured[1]["size_bytes"] == 10 and captured[1]["reference_id"] == upload_id
    assert all(x["user_id"] == 42 for x in captured)
    assert not any(term in str(captured) for term in ("private-file", signed, "secret", "too-long"))


async def test_group_send_failure_retries_same_events_and_group_move_drops_backlog(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    path = tmp_path / "notify.json"
    notify.save_state(notify.State(-100, now, now, activity_since=now), path)
    event = ActivityEvent(id=uuid4(), user_id=42, source="job", action="job_done",
                          outcome="done", kind="video", reference_id=uuid4(),
                          created_at=now+timedelta(seconds=1), size_bytes=1000, duration_s=12.5)
    published = []

    async def pending(*, since, limit):
        if event.id not in published and event.created_at >= since:
            return [event]
        return []

    async def mark(ids):
        published.extend(ids)

    async def usernames(events):
        assert [item.user_id for item in events] == [42]
        return {42: "tester_42"}

    monkeypatch.setattr(audit, "pending", pending)
    monkeypatch.setattr(audit, "published", mark)
    monkeypatch.setattr(notify, "activity_usernames", usernames)
    with pytest.raises(RuntimeError, match="offline"):
        await notify.poll_activity(FakeBot(fail=True), path=path)
    assert published == []
    bot = FakeBot()
    assert await notify.poll_activity(bot, path=path) == 1
    assert published == [event.id]
    assert bot.sent[0][0] == -100
    assert "Видео сгенерировано" in bot.sent[0][1]
    assert "@tester_42" in bot.sent[0][1] and "ID <code>42</code>" in bot.sent[0][1]
    assert str(event.reference_id) in bot.sent[0][1]
    assert await notify.poll_activity(bot, path=path) == 0
    published.clear()
    later = now + timedelta(seconds=10)
    notify.save_state(notify.State(-200, later, later), path)
    notify.prepare_activity_state(path, now=later)
    assert notify.load_state(path).activity_since == later
    assert await notify.poll_activity(bot, path=path, now=later) == 0


async def test_db_job_transitions_are_durable_and_idempotent(db):
    from sqlalchemy import select

    await repo.upsert_user(42, first_name="Private", username="known_user")
    job = await repo.create_job(42, source_file_id="tg-secret", source_key=None,
                                source_size=12345, preset="pulse")
    await repo.update_job(job.id, source_key="private-storage-key", source_duration=15.0)
    assert await repo.mark_running(job.id)
    assert not await repo.mark_running(job.id)
    assert await repo.mark_running(job.id, resume=True)
    assert await repo.finish_if_running(job.id, result_key="private-result-key", result_duration=12.1)
    assert await repo.finish_if_running(job.id, result_key="private-result-key", result_duration=12.1)
    await repo.mark_delivered(job.id)
    await repo.mark_delivered(job.id)
    failed = await repo.create_job(42, source_file_id=None, source_key=None,
                                    source_size=1000, preset="pulse")
    await repo.update_job(failed.id, stage="render", progress=0.8)
    error = "ProcError: ffmpeg завершился с кодом 234\nCould not find tag for codec secret; sensitive exception"
    assert await repo.fail_if_still(failed.id, error, expect=JobStatus.QUEUED)
    assert not await repo.fail_if_still(failed.id, "sensitive exception", expect=JobStatus.QUEUED)
    async with repo.session() as session:
        rows = (await session.execute(select(ActivityEvent).where(
            ActivityEvent.reference_id.in_([job.id, failed.id])
        ).order_by(ActivityEvent.created_at))).scalars().all()
    got = [row.action for row in rows]
    assert got == ["job_created", "source_stored", "job_running", "job_running",
                   "job_done", "job_delivered", "job_created", "job_failed"]
    handles = await notify.activity_usernames(rows)
    assert handles == {42: "known_user"}
    diagnostics = await notify.activity_job_failures(rows)
    assert list(diagnostics) == [(failed.id, 42)]
    messages = "\n".join(notify.activity_text(row, handles.get(row.user_id),
                                               diagnostics.get((row.reference_id, row.user_id))) for row in rows)
    assert "код выхода 234" in messages and "не удалось упаковать дорожку" in messages
    assert "Рисую субтитры" in messages and "прогресс 80%" in messages
    assert "Could not find tag" not in messages and "codec secret" not in messages
    assert messages.count("@known_user") == len(rows)
    assert "ID <code>42</code>" in messages
    assert "@known_user" not in notify.activity_text(rows[0])
    assert "<script>" not in notify.activity_text(rows[0], "<script>")
    assert "ID <code>42</code>" in notify.activity_text(rows[0], "<script>")
    assert not any(x in messages for x in ("Private", "tg-secret", "private-storage-key",
                                           "private-result-key", "sensitive exception"))
    pending = await audit.pending(since=datetime.now(timezone.utc)-timedelta(minutes=1))
    assert len(pending) == len(rows)
    await audit.published([r.id for r in pending])
    assert await audit.pending(since=datetime.now(timezone.utc)-timedelta(minutes=1)) == []

def test_detailed_api_error_is_safe():
    event = ActivityEvent(id=uuid4(), user_id=42, source="webapp", action="upload_start",
                          outcome="rejected", error_code="api.no_space",
                          http_status=507, created_at=datetime.now(timezone.utc))
    message = notify.activity_text(event, "example_user")
    assert "HTTP 507" in message and "api.no_space" in message
    assert "Недостаточно свободного места" in message and "Проверить:" in message
    assert notify.safe_exception_diagnostic("OSError: [Errno 28] No space left on device: /private") == "ОС: ENOSPC (на диске не осталось места)"
    assert notify.safe_exception_diagnostic("private message: user-token") is None


async def test_long_error_batch_does_not_mark_unsent_events(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    path = tmp_path / "notify.json"
    notify.save_state(notify.State(-100, now, now, activity_since=now), path)
    rows = [ActivityEvent(id=uuid4(), user_id=42, source="webapp", action="upload_start",
                          outcome="rejected", error_code="api.no_space", http_status=507,
                          reference_id=uuid4(), size_bytes=1000000,
                          created_at=now+timedelta(seconds=1)) for _ in range(10)]
    sent_ids = []

    async def pending(*, since, limit):
        return [event for event in rows if event.id not in sent_ids][:limit]

    async def mark(ids):
        sent_ids.extend(ids)

    async def usernames(events):
        return {42: "example_user"}

    monkeypatch.setattr(audit, "pending", pending)
    monkeypatch.setattr(audit, "published", mark)
    monkeypatch.setattr(notify, "activity_usernames", usernames)
    bot = FakeBot()
    first = await notify.poll_activity(bot, path=path)
    assert 0 < first < len(rows)
    assert sent_ids == [event.id for event in rows[:first]]
    assert len(bot.sent[0][1].encode("utf-16-le")) // 2 <= 3500
    while await notify.poll_activity(bot, path=path):
        pass
    assert sent_ids == [event.id for event in rows]


def test_unsupported_language_reports_actual_detector_code_without_raw_message():
    event = ActivityEvent(id=uuid4(), user_id=42, source="job", action="job_failed",
                          outcome="failed", error_code="unsupported_language",
                          created_at=datetime.now(timezone.utc))
    error = "Язык ролика (zh) не поддерживается: субтитры рисуются кириллицей и латиницей."
    info = notify.job_failure_info("asr", 0.2, error)
    text = notify.activity_text(event, "example_user", info)
    assert "Распознанный язык: zh — китайский" in text
    assert notify.detected_language("Язык ролика (ja) не поддерживается: субтитры") == "ja — японский"
    assert notify.detected_language("Язык ролика (<secret>) не поддерживается:") is None
    assert notify.detected_language("Язык ролика (?) не поддерживается:") == "не определён"


async def test_purge_preserves_all_errors_but_expires_normal_activity(db):
    from sqlalchemy import select, update
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=8)
    async with repo.session() as session:
        for outcome in ("accepted", "failed", "rejected"):
            await audit.add(session, user_id=42, source="webapp", action="upload_start",
                            outcome=outcome, error_code="api.no_space" if outcome != "accepted" else None,
                            event_key=f"retention-test:{outcome}")
        await session.execute(update(ActivityEvent).where(ActivityEvent.event_key.startswith("retention-test:"))
                              .values(created_at=old))
    await audit.purge()
    async with repo.session() as session:
        rows = (await session.execute(select(ActivityEvent.outcome)
                                     .where(ActivityEvent.event_key.startswith("retention-test:")))).scalars().all()
    assert set(rows) == {"failed", "rejected"}
    older_pending = await audit.pending(since=old-timedelta(seconds=1), limit=20)
    assert {row.outcome for row in older_pending if row.event_key and row.event_key.startswith("retention-test:")} == {"failed", "rejected"}
    recent_pending = await audit.pending(since=now-timedelta(minutes=1), limit=20)
    assert not any(row.event_key and row.event_key.startswith("retention-test:") for row in recent_pending)
