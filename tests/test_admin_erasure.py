"""Erasure uses only synthetic accounts and disposable filesystem/PG."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text

from src.core import erasure_gate
from src.core.config import Settings
from src.db import admin, audit, erasure, repo
from src.db.models import ActivityEvent, AdminAction, Job, JobStatus, MarketingPreference, User
from src.storage.s3 import LocalStorage


@pytest.fixture
def cfg(tmp_path):
    return Settings(_env_file=None, admin_ids=[999, 998], admin_erasure_enabled=True,
                    storage_backend="local", storage_dir=tmp_path/"storage", work_dir=tmp_path/"work")


def put(path: Path, data=b"fixture"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


async def settled(uid):
    created = await repo.create_job(uid, source_file_id=None, source_key=None,
                                    source_size=12, preset="pulse")
    await repo.update_job(created.id, status=JobStatus.DONE, delivered=True,
                          source_key=f"sources/2026/12/26/{created.id}/source.mp4",
                          result_key=f"results/2026/12/26/{created.id}/result.mp4")
    return await repo.get_job(created.id)


async def test_full_scoped_erasure_then_reregister(db, cfg, monkeypatch):
    monkeypatch.setattr(erasure, "_check_queue", AsyncMock())
    from src.pipeline.trial_preview import cache_path
    target = await repo.upsert_user(42, username="synthetic")
    other = await repo.upsert_user(43, username="other")
    job = await settled(42)
    foreign = await settled(43)
    paths = [put(cfg.storage_dir / job.source_key),
             put(cfg.storage_dir / job.result_key),
             put(cfg.storage_dir / f"results/2026/12/26/{job.id}-pulse/result.mp4"),
             put(cfg.storage_dir / "edit-media/2026/12/26/42" / ("a"*32+".jpg")),
             put(cfg.work_dir / str(job.id) / "frame.jpg"),
             put(cfg.work_dir / "media-cache" / f"{job.id}.strip.jpg"),
             put(cache_path(job.result_key, cfg.work_dir)),
             put(cfg.work_dir / ("upload-"+ "b"*32) / "meta.json", json.dumps({"user_id":42}).encode()),
             put(cfg.work_dir / ("edit-music-"+ "c"*32) / "owner", f"42:{job.id}".encode())]
    preserved = [put(cfg.storage_dir / foreign.source_key),
                 put(cfg.storage_dir / "edit-media/2026/12/26/43" / ("a"*32+".jpg")),
                 put(cfg.work_dir / ("upload-"+ "d"*32) / "meta.json", json.dumps({"user_id":43}).encode())]
    await admin.grant_tokens(42, 10, actor_id=999, request_id="test-a")
    await admin.grant_tokens(43, 20, actor_id=999, request_id="test-b")
    await audit.record(user_id=42, source="bot", action="start", outcome="accepted")
    await audit.record(user_id=43, source="bot", action="start", outcome="accepted")
    async with repo.session() as s:
        s.add(MarketingPreference(user_id=42, enabled=False))
    progress = AsyncMock()
    monkeypatch.setattr(erasure, "_delete_progress", progress)
    info = await erasure.preview(999, 42, cfg)
    assert (info.jobs, info.balance, info.reason) == (1, 10, None)
    receipt = await erasure.erase(999, 42, info.created_at, cfg)
    assert len(receipt)==32
    progress.assert_awaited_once()
    assert all(not f.exists() for f in paths)
    assert all(f.exists() for f in preserved)
    assert await repo.get_user(42) is None
    assert await repo.get_job(job.id) is None
    assert (await repo.get_user(43)).balance == 20
    assert await repo.get_job(foreign.id)
    async with repo.session() as s:
        assert not await s.scalar(select(ActivityEvent).where(ActivityEvent.user_id==42))
        assert await s.scalar(select(ActivityEvent).where(ActivityEvent.user_id==43))
        assert not await s.scalar(select(AdminAction).where(AdminAction.user_id==42))
        assert await s.scalar(select(AdminAction).where(AdminAction.user_id==43))
        assert not await s.get(MarketingPreference, 42)
    with pytest.raises(erasure.Refused, match="missing"):
        await erasure.erase(999, 42, info.created_at, cfg)
    fresh = await repo.upsert_user(42, username="new")
    assert fresh.balance == 0 and fresh.created_at != target.created_at
    with pytest.raises(erasure.Refused, match="changed"):
        await erasure.erase(999, 42, info.created_at, cfg)
    assert await repo.get_user(42)


@pytest.mark.parametrize("case", ["payment", "wata", "payhot", "referral", "active", "worker", "admin"])
async def test_obligations_and_active_workers_refuse(db, cfg, case):
    owner = await repo.upsert_user(42, is_admin=case=="admin")
    if case=="payment":
        assert await repo.credit_payment(42, charge_id="synthetic", stars=1, tokens=23, payload="tokens:23")
    elif case=="wata":
        await repo.create_wata_order(user_id=42, tokens=23, rub=199, amount_minor=19900)
    elif case=="payhot":
        async with repo.session() as s:
            await s.execute(text("CREATE TABLE payhot_orders (user_id bigint NOT NULL)"))
            await s.execute(text("INSERT INTO payhot_orders VALUES (42)"))
    elif case=="referral":
        await repo.upsert_user(43)
        assert await repo.attach_referrer(43, 42)
    elif case=="active":
        await repo.create_job(42, source_file_id=None, source_key=None, source_size=1, preset="pulse")
    elif case=="worker":
        async with repo.session() as s:
            assert await erasure.worker_lock(s, 42)
            with pytest.raises(erasure.Refused, match="busy"):
                await erasure.erase(999, 42, owner.created_at, cfg)
        assert await repo.get_user(42)
        return
    reason = {"payment":"payments", "wata":"payments", "payhot":"payments",
              "referral":"referrals", "active":"jobs", "admin":"admin"}[case]
    assert (await erasure.preview(999, 42, cfg)).reason == reason
    with pytest.raises(erasure.Refused, match=reason):
        await erasure.erase(999, 42, owner.created_at, cfg)
    assert await repo.get_user(42)


async def test_storage_partial_failure_is_retryable(db, cfg, monkeypatch):
    monkeypatch.setattr(erasure, "_check_queue", AsyncMock())
    owner = await repo.upsert_user(42)
    job = await settled(42)
    src = put(cfg.storage_dir / job.source_key)
    result = put(cfg.storage_dir / job.result_key)
    preserved = put(cfg.storage_dir / "sources/2026/12/26/unrelated/other.mp4")
    store = LocalStorage(cfg)
    original = store.delete
    async def failed(key):
        if key == job.source_key:
            raise OSError("sensitive path suppressed")
        await original(key)
    progress = AsyncMock()
    monkeypatch.setattr(erasure, "_delete_progress", progress)
    monkeypatch.setattr(store, "delete", failed)
    with pytest.raises(erasure.Refused, match="storage_failed"):
        await erasure.erase(999, 42, owner.created_at, cfg, store=store)
    assert src.exists() and not result.exists() and preserved.exists()
    assert await repo.get_user(42) and await repo.get_job(job.id)
    monkeypatch.setattr(store, "delete", original)
    await erasure.erase(999, 42, owner.created_at, cfg, store=store)
    assert not src.exists() and preserved.exists()
    assert not await repo.get_user(42)


async def test_foreign_path_symlink_and_shared_job_are_rejected(db, cfg, monkeypatch):
    monkeypatch.setattr(erasure, "_check_queue", AsyncMock())
    owner = await repo.upsert_user(42)
    await repo.upsert_user(43)
    job, other = await settled(42), await settled(43)
    preserved = put(cfg.storage_dir / other.source_key)
    await repo.update_job(job.id, source_key=other.source_key)
    with pytest.raises(erasure.Refused, match="unsafe_storage"):
        await erasure.erase(999, 42, owner.created_at, cfg)
    assert preserved.exists()
    await repo.update_job(job.id, source_key=f"sources/2026/12/26/{job.id}/source.mp4")
    dst = cfg.storage_dir / f"sources/2026/12/26/{job.id}"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.symlink_to(preserved.parent, target_is_directory=True)
    with pytest.raises(erasure.Refused, match="unsafe_storage"):
        await erasure.erase(999, 42, owner.created_at, cfg)
    assert preserved.exists()


async def test_signed_http_request_gated_only_for_target(cfg):
    from aiohttp.test_utils import TestClient, TestServer
    from src.webapp.server import create_app
    from src.webapp.auth import sign_init_data
    import time
    cfg.bot_token = "123:synthetic"
    app = create_app(None, cfg)
    headers = lambda uid: {"Authorization":"tma "+sign_init_data(
        {"auth_date":str(int(time.time())), "user":json.dumps({"id":uid})}, cfg.bot_token)}
    async with TestClient(TestServer(app)) as c:
        with erasure_gate.deletion(42) as allowed:
            assert allowed
            denied = await c.get("/api/bootstrap", headers=headers(42))
            assert denied.status == 409
            assert (await c.get("/api/bootstrap")).status == 401
        with erasure_gate.request(42) as allowed:
            assert allowed
            with erasure_gate.deletion(42) as conflict:
                assert not conflict
            with erasure_gate.deletion(43) as unaffected:
                assert unaffected


async def test_confirm_requires_actor_nonce_and_expiration(monkeypatch):
    from src.bot.handlers import admin as panel
    from aiogram.types import CallbackQuery, Chat, Message, User as TgUser
    actor = TgUser(id=999, is_bot=False, first_name="admin")
    callback = CallbackQuery(id="fake", chat_instance="fake", data="erase:n",
                             message=Message(message_id=1, date=datetime.now(timezone.utc),
                                             chat=Chat(id=999,type="private")),
                             from_user=actor)
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    monkeypatch.setattr(panel.settings, "admin_ids", [999, 998])
    erase = AsyncMock(return_value="receipt")
    monkeypatch.setattr(panel.erasure, "erase", erase)
    state = SimpleNamespace(get_data=AsyncMock(), get_state=AsyncMock(return_value=panel.AdminInput.erase.state),
                            clear=AsyncMock())
    valid = {"erase_nonce":"n", "actor":999, "target":42,
             "created":datetime.now(timezone.utc).isoformat(), "jobs":0, "balance":0, "state_hash":"hash", "expires":datetime.now(timezone.utc).timestamp()+120}
    for bad in ({**valid,"actor":998}, {**valid,"erase_nonce":"different"}, {**valid,"expires":0}):
        state.get_data.return_value = bad
        await panel.confirm_erase(callback, panel.EraseConfirm(nonce="n"), state)
    erase.assert_not_awaited()
    state.clear.assert_not_awaited()
    callback = callback.model_copy(update={"from_user":TgUser(id=998,is_bot=False,first_name="different")})
    state.get_data.return_value = valid
    await panel.confirm_erase(callback, panel.EraseConfirm(nonce="n"), state)
    erase.assert_not_awaited()
    callback = callback.model_copy(update={"from_user":actor})
    # Successful exact confirmation; use a mock Message.answer method, not Telegram.
    monkeypatch.setattr(Message, "answer", AsyncMock())
    await panel.confirm_erase(callback, panel.EraseConfirm(nonce="n"), state)
    erase.assert_awaited_once()
    assert erase.await_args.args[:2] == (999,42)
    state.clear.assert_awaited_once()
    state.get_state.return_value = None
    await panel.confirm_erase(callback, panel.EraseConfirm(nonce="n"), state)
    erase.assert_awaited_once()


def test_object_storage_manifest_and_versioned_refusal():
    uid = 42
    jid = "11111111-1111-4111-8111-111111111111"
    keys = [
        f"results/2026/12/26/{jid}-pulse/result.mp4",
        f"sources/2026/12/26/{jid}/part1.mp4",
        f"edit-media/2026/12/26/{uid}/" + "a"*32 + ".jpg",
        f"edit-media/2026/12/26/{uid}0/" + "a"*32 + ".jpg",
        "results/2026/12/26/other/result.mp4",
    ]
    pager = SimpleNamespace(paginate=lambda **kw: [{"Contents":[{"Key":k} for k in keys if k.startswith(kw["Prefix"])]}])
    client = SimpleNamespace(get_bucket_versioning=lambda **kw: {},
                             get_paginator=lambda _: pager)
    store = SimpleNamespace(client=client, bucket="synthetic")
    assert erasure._keys(store, {jid}, uid) == set(keys[:3])
    client.get_bucket_versioning = lambda **kw: {"Status":"Suspended"}
    with pytest.raises(erasure.Refused, match="versioned_storage"):
        erasure._keys(store, {jid}, uid)


async def test_paid_order_replay_is_never_credited_twice_after_refusal(db, cfg):
    owner = await repo.upsert_user(42)
    payment = {"charge_id":"synthetic-replay", "stars":136, "tokens":23, "payload":"tokens:23"}
    assert await repo.credit_payment(42, **payment)
    with pytest.raises(erasure.Refused, match="payments"):
        await erasure.erase(999, 42, owner.created_at, cfg)
    assert not await repo.credit_payment(42, **payment)
    assert (await repo.get_user(42)).balance == 23


async def test_confirmation_summary_change_and_unauthorized(db, cfg):
    owner = await repo.upsert_user(42)
    with pytest.raises(erasure.Refused, match="unauthorized"):
        await erasure.erase(43,42,owner.created_at,cfg)
    await admin.grant_tokens(42,7,actor_id=999,request_id="grant-after-preview")
    with pytest.raises(erasure.Refused, match="changed"):
        await erasure.erase(999,42,owner.created_at,cfg,expected_jobs=0,expected_balance=0)
    assert (await repo.get_user(42)).balance==7


async def test_job_status_change_requires_fresh_confirmation(db, cfg):
    owner = await repo.upsert_user(42)
    job = await settled(42)
    info = await erasure.preview(999, 42, cfg)
    await repo.update_job(job.id, status=JobStatus.FAILED)
    with pytest.raises(erasure.Refused, match="changed"):
        await erasure.erase(999,42,owner.created_at,cfg,expected_state_hash=info.state_hash)
    assert await repo.get_job(job.id)


async def test_worker_waits_for_account_lock_without_skipping_paid_queue(db):
    import asyncio
    from sqlalchemy import func
    await repo.upsert_user(42)
    async def start_worker():
        async with repo.session() as session:
            return await erasure.worker_lock(session, 42)
    async with repo.session() as admin_session:
        assert await admin_session.scalar(select(func.pg_try_advisory_xact_lock(erasure.lock_key(42))))
        worker = asyncio.create_task(start_worker())
        await asyncio.sleep(0.05)
        assert not worker.done()
    assert await asyncio.wait_for(worker, 2)


async def test_redis_cleanup_only_exact_job_keys(monkeypatch):
    from src.worker import tasks
    import uuid
    jid = uuid.uuid4()
    queue = SimpleNamespace(delete=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(tasks, "get_queue", AsyncMock(return_value=queue))
    await erasure._delete_progress([SimpleNamespace(id=jid)], 42)
    keys = queue.delete.await_args.args
    assert tasks.rerender_lock_key(42) in keys
    assert all(str(jid) in k for k in keys if k != tasks.rerender_lock_key(42))
    queue.close.assert_awaited_once()


async def test_disabled_worker_fast_path_never_reads_database_or_redis(monkeypatch):
    from src.worker import tasks
    monkeypatch.setattr(tasks.settings, "admin_erasure_enabled", False)
    get_job = AsyncMock(side_effect=AssertionError("disabled path must not read jobs"))
    monkeypatch.setattr(tasks.repo, "get_job", get_job)
    fn = AsyncMock(return_value={"result":"ordinary"})
    assert await tasks._guard_erasure(fn)({}, "synthetic", "pulse") == {"result":"ordinary"}
    fn.assert_awaited_once_with({}, "synthetic", "pulse")
    get_job.assert_not_awaited()


async def test_durable_worker_leases_survive_concurrent_settings_writes_and_lock_loss(db, cfg):
    import asyncio
    owner = await repo.upsert_user(42)
    job = await settled(42)
    # The short user row locks serialize two worker writes plus normal settings.
    first, second, _ = await asyncio.gather(
        erasure.acquire_worker_lease(42, job.id),
        erasure.acquire_worker_lease(42, job.id),
        repo.set_user_settings(42, accent="blue"),
    )
    assert first != second
    settings = (await repo.get_user(42)).settings
    assert settings[erasure.WORKER_LEASES] == {first:str(job.id), second:str(job.id)}
    assert settings["accent"] == "blue"
    await erasure.release_worker_lease(42, first)
    remaining = (await repo.get_user(42)).settings
    assert remaining[erasure.WORKER_LEASES] == {second:str(job.id)}
    # No live advisory lock and terminal job: durable marker alone blocks erasure.
    assert (await erasure.preview(999,42,cfg)).reason == "worker_lease"
    with pytest.raises(erasure.Refused, match="worker_lease"):
        await erasure.erase(999,42,owner.created_at,cfg)
    # Stale marker never blocks normal user settings/new job or crediting a payment.
    await repo.set_user_settings(42, font="synthetic")
    assert await repo.credit_payment(42, charge_id="synthetic-after-lease", stars=136,
                                     tokens=23,payload="tokens:23")
    created = await repo.create_job(42, source_file_id=None, source_key=None, source_size=1,
                                    preset="pulse", charge=True, cost=1)
    assert created.status == JobStatus.QUEUED
    await erasure.release_worker_lease(42, second)
    saved = (await repo.get_user(42)).settings
    assert erasure.WORKER_LEASES not in saved
    assert saved["accent"] == "blue" and saved["font"] == "synthetic"


async def test_enabled_worker_persists_lease_until_completion_or_cancel(db, cfg, monkeypatch):
    import asyncio
    from src.worker import tasks
    monkeypatch.setattr(tasks.settings, "admin_erasure_enabled", True)
    await repo.upsert_user(42)
    job = await settled(42)
    redis = SimpleNamespace(set=AsyncMock(), eval=AsyncMock())
    async def synthetic_render(ctx, jid):
        assert (await repo.get_user(42)).settings[erasure.WORKER_LEASES]
        return {"rendered": True}
    assert await tasks._guard_erasure(synthetic_render)({"redis":redis}, str(job.id)) == {"rendered":True}
    assert erasure.WORKER_LEASES not in (await repo.get_user(42)).settings
    redis.set.assert_awaited_once()
    redis.eval.assert_awaited_once()

    async def cancelled(ctx, jid):
        assert (await repo.get_user(42)).settings[erasure.WORKER_LEASES]
        raise asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await tasks._guard_erasure(cancelled)({"redis":redis}, str(job.id))
    assert (await erasure.preview(999,42,cfg)).reason == "worker_lease"
    assert redis.eval.await_count == 1  # cancelled job's marker not cleared


@pytest.mark.parametrize("redis_fault", [False, True])
async def test_queue_marker_or_outage_blocks_before_storage(db, cfg, monkeypatch, redis_fault):
    from src.worker import tasks
    owner = await repo.upsert_user(42)
    job = await settled(42)
    exists = AsyncMock(side_effect=OSError("synthetic outage")) if redis_fault else AsyncMock(return_value=1)
    queue = SimpleNamespace(exists=exists, close=AsyncMock())
    monkeypatch.setattr(tasks, "get_queue", AsyncMock(return_value=queue))
    storage = AsyncMock()
    monkeypatch.setattr(erasure, "_delete_storage", storage)
    with pytest.raises(erasure.Refused, match="queue_unavailable" if redis_fault else "busy"):
        await erasure.erase(999,42,owner.created_at,cfg)
    storage.assert_not_awaited()
    assert erasure.worker_marker(job.id) in queue.exists.await_args.args
    assert await repo.get_user(42)
