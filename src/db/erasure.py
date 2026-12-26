"""Conservative administrative erasure of nonfinancial, quiescent accounts.

No provider payments, referral obligations, shared media or active jobs may be
deleted. Retry after a partial storage failure retains the user's job records.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, func, or_, select, text

from src.core import erasure_gate
from src.core.config import UPLOAD_PREFIX, CLAIMED_PREFIX, MUSIC_PREFIX, EDIT_MUSIC_PREFIX
from src.db import repo
from src.db.models import ActivityEvent, AdminAction, Job, JobStatus, MarketingAttempt, Payment, User, WataOrder
from src.storage.s3 import LocalStorage, RemoteStorage, make_storage

log = logging.getLogger(__name__)
# Separate namespace: no collision with the positive Telegram user ID or the
# application's existing queue capacity lock.
_LOCK_SALT = 0x4552415345
WORKER_LEASES = "_admin_erasure_worker_leases"
HEX = re.compile(r"^[0-9a-f]{32}$")
DATE = re.compile(r"^\d{4}/\d{2}/\d{2}$")
SAFE_NAME = re.compile(r"^[a-zA-Z0-9_.-]+$")


class Refused(Exception):
    """Reason code only, never customer content or arbitrary exception text."""


@dataclass(frozen=True)
class Preview:
    user_id: int
    created_at: datetime
    jobs: int
    balance: int
    reason: str | None
    state_hash: str


def lock_key(user_id: int) -> int:
    # bigint namespace mapped to negative numbers, distinct from positive IDs.
    return -((user_id ^ _LOCK_SALT) % (2**63 - 1) + 1)


async def worker_lock(session, user_id: int) -> bool:
    # A queued paid job must never be skipped simply because an admin checks
    # an account. Wait for the exclusive erasure check, then the worker re-reads
    # the job. The admin uses TRY exclusive and refuses active jobs.
    await session.execute(select(func.pg_advisory_xact_lock_shared(lock_key(user_id))))
    return True


def worker_marker(job_id) -> str:
    return f"reelbot:erasure-worker:{job_id}"


async def acquire_worker_lease(user_id: int, job_id) -> str:
    """Durable independent guard survives PG lock/session or Redis loss."""
    token = uuid.uuid4().hex
    async with repo.session() as session:
        user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
        if user is None:
            raise Refused("missing")
        options = dict(user.settings or {})
        leases = dict(options.get(WORKER_LEASES) or {})
        leases[token] = str(job_id)
        options[WORKER_LEASES] = leases
        user.settings = options
    return token


async def release_worker_lease(user_id: int, token: str) -> None:
    async with repo.session() as session:
        user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
        if user is None:
            return
        options = dict(user.settings or {})
        leases = dict(options.get(WORKER_LEASES) or {})
        leases.pop(token, None)
        if leases:
            options[WORKER_LEASES] = leases
        else:
            options.pop(WORKER_LEASES, None)
        user.settings = options


async def _has(session, stmt) -> bool:
    return bool(await session.scalar(select(stmt.exists())))


async def _obstacle(session, owner: User, jobs: list[Job], cfg) -> str | None:
    uid = owner.id
    if owner.is_admin or uid in cfg.admin_ids:
        return "admin"
    if owner.partner_since or owner.ref_credit or await _has(
        session, select(User.id).where(User.referrer_id == uid)
    ):
        return "referrals"
    if await _has(session, select(Payment.id).where(Payment.user_id == uid)) or await _has(
        session, select(WataOrder.id).where(WataOrder.user_id == uid)
    ):
        return "payments"
    # Historical PayHot is retained in migrated databases but not in the ORM.
    if await session.scalar(text("SELECT to_regclass('payhot_orders')")):
        if await session.scalar(text("SELECT EXISTS (SELECT 1 FROM payhot_orders WHERE user_id=:uid)"),
                                {"uid": uid}):
            return "payments"
    if (owner.settings or {}).get("_starter_checkout_v1"):
        return "payments"
    if await _has(session, select(ActivityEvent.id).where(
        ActivityEvent.user_id == uid, ActivityEvent.action.in_(["invoice", "payment", "wata_order"])
    )):
        return "payments"
    if (owner.settings or {}).get(WORKER_LEASES):
        return "worker_lease"
    if any(j.status in (JobStatus.QUEUED, JobStatus.RUNNING)
           or (j.status == JobStatus.DONE and not j.delivered and j.chat_id is not None)
           for j in jobs):
        return "jobs"
    if await _has(session, select(AdminAction.request_id).where(
        AdminAction.user_id == uid, AdminAction.action == "message", AdminAction.outcome == "pending"
    )):
        return "marketing"
    if await _has(session, select(MarketingAttempt.user_id).where(
        MarketingAttempt.user_id == uid, MarketingAttempt.state == "claimed"
    )):
        return "marketing"
    ids = {j.id for j in jobs}
    if ids and await _has(session, select(Job.id).where(Job.user_id != uid, Job.root_id.in_(ids))):
        return "shared_media"
    return None


def _state_hash(owner: User, jobs: list[Job]) -> str:
    # Ephemeral confirmation digest; only the private admin's FSM stores it
    # until the three-minute confirmation expires. No copied profile content.
    signature = (
        owner.created_at.isoformat(), owner.balance, owner.is_blocked,
        owner.referrer_id, owner.ref_credit,
        owner.partner_since.isoformat() if owner.partner_since else None,
        sorted((str(j.id), str(j.status), j.delivered, j.stage,
                j.files_purged_at.isoformat() if j.files_purged_at else None,
                j.source_key, j.top_source_key, j.music_key, j.result_key)
               for j in jobs),
    )
    return hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()


async def preview(actor: int, uid: int, cfg) -> Preview:
    if not cfg.admin_erasure_enabled or actor not in cfg.admin_ids or actor == uid:
        raise Refused("unauthorized")
    async with repo.session() as s:
        owner = await s.get(User, uid)
        if owner is None:
            raise Refused("missing")
        jobs = list(await s.scalars(select(Job).where(Job.user_id == uid)))
        return Preview(uid, owner.created_at, len(jobs), owner.balance,
                       await _obstacle(s, owner, jobs, cfg), _state_hash(owner, jobs))


def _key_shape(key: str, ids: set[str], uid: int) -> bool:
    if not isinstance(key, str) or "\\" in key or key.startswith("/") or "//" in key:
        return False
    parts = key.split("/")
    if len(parts) != 6 or not DATE.fullmatch("/".join(parts[1:4])):
        return False
    prefix, folder, filename = parts[0], parts[4], parts[5]
    if not SAFE_NAME.fullmatch(filename) or filename in {".", ".."}:
        return False
    if prefix == "edit-media":
        return folder == str(uid) and bool(re.fullmatch(r"[0-9a-f]{32}\.jpg", filename))
    if prefix not in {"sources", "results"}:
        return False
    return folder in ids or (prefix == "results" and any(
        folder.startswith(j + "-") and SAFE_NAME.fullmatch(folder[len(j)+1:]) for j in ids
    ))


def _music_key(key: str) -> bool:
    return isinstance(key, str) and bool(re.fullmatch(
        r"sources/\d{4}/\d{2}/\d{2}/[0-9a-f]{32}/edit-music\.m4a", key
    ))


def _within(root: Path, relative: str) -> Path:
    """Refuse symlinks (including ancestors), absolute paths and traversal."""
    parts = relative.split("/")
    if any(p in {"", ".", ".."} for p in parts) or "\\" in relative:
        raise Refused("unsafe_storage")
    path = root
    for p in parts:
        path = path / p
        if path.is_symlink():
            raise Refused("unsafe_storage")
    if not path.is_relative_to(root):
        raise Refused("unsafe_storage")
    return path


def _keys(store, ids: set[str], uid: int) -> set[str]:
    if isinstance(store, RemoteStorage):
        # Remote worker mirrors require their own coordinated erasure; do not
        # treat rsync failure/unsupported listing as success.
        raise Refused("remote_storage")
    if isinstance(store, LocalStorage):
        root = store.root
        result = set()
        for prefix in ("sources", "results", "edit-media"):
            base = _within(root, prefix)
            if not base.is_dir():
                continue
            for folder in base.glob("*/*/*/*"):
                if not folder.is_dir():
                    continue
                relative = folder.relative_to(root).as_posix()
                probe = relative + ("/" + "0"*32 + ".jpg" if prefix == "edit-media" else "/result.mp4")
                if not _key_shape(probe, ids, uid):
                    continue
                _within(root, relative)  # verify all ancestors
                for item in folder.iterdir():
                    key = item.relative_to(root).as_posix()
                    if not _key_shape(key, ids, uid) or _within(root, key).is_dir():
                        raise Refused("unsafe_storage")
                    result.add(key)
        return result
    versioning = store.client.get_bucket_versioning(Bucket=store.bucket)
    if versioning.get("Status") in {"Enabled", "Suspended"}:
        raise Refused("versioned_storage")
    keys = set()
    for prefix in ("sources/", "results/", "edit-media/"):
        for page in store.client.get_paginator("list_objects_v2").paginate(Bucket=store.bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if _key_shape(key, ids, uid):
                    keys.add(key)
    return keys


def _work_paths(cfg, ids: set[str], uid: int, keys: set[str]) -> list[Path]:
    root = Path(cfg.work_dir).resolve()
    targets = []
    if not root.is_dir():
        return targets
    for p in root.iterdir():
        name = p.name
        for prefix in (UPLOAD_PREFIX, CLAIMED_PREFIX, MUSIC_PREFIX, EDIT_MUSIC_PREFIX):
            if not name.startswith(prefix) or not HEX.fullmatch(name[len(prefix):]):
                continue
            if p.is_symlink():
                continue  # never follow a foreign/unowned symlink
            try:
                if prefix == EDIT_MUSIC_PREFIX:
                    owner_path = _within(root, f"{name}/owner")
                    owner = owner_path.read_text().split(":", 1)[0]
                    owned = owner == str(uid)
                else:
                    meta = _within(root, f"{name}/meta.json")
                    owned = json.loads(meta.read_text()).get("user_id") == uid
            except (OSError, ValueError, AttributeError):
                continue  # interrupted anonymous uploads: leave TTL cleanup
            if owned:
                targets.append(_within(root, name))
            break
        if any(name in {j, j + "-rerender"} or
               (name.startswith((f"deliver-{j}.", f"resend-{j}.", f"rerender-{j}-"))
                and SAFE_NAME.fullmatch(name)) for j in ids):
            targets.append(_within(root, name))
    cache = _within(root, "media-cache")
    hashes = {hashlib.sha256(k.encode()).hexdigest() for k in keys}
    if cache.is_dir():
        for p in cache.iterdir():
            if any(p.name.startswith(j + ".") for j in ids) or any(
                p.name.startswith("trial-v2-" + h + ".") for h in hashes
            ):
                targets.append(_within(root, p.relative_to(root).as_posix()))
    return sorted(set(targets))


def _remove_work(paths: list[Path]) -> None:
    for p in paths:
        if p.is_symlink():
            raise Refused("unsafe_storage")
        if p.is_dir():
            # shutil.rmtree doesn't follow nested symlinks; it unlinks them.
            shutil.rmtree(p)
        else:
            p.unlink(missing_ok=True)


async def _delete_storage(cfg, jobs: list[Job], uid: int, store, session) -> None:
    ids = {str(j.id) for j in jobs}
    keys = await asyncio.to_thread(_keys, store, ids, uid)
    direct = {key for j in jobs for key in (
        j.source_key, j.top_source_key, j.result_key, j.music_key
    ) if key}
    for key in direct:
        if not _key_shape(key, ids, uid) and not _music_key(key):
            raise Refused("unsafe_storage")
    keys |= direct
    if keys and await _has(session, select(Job.id).where(Job.user_id != uid, or_(
        Job.source_key.in_(keys), Job.top_source_key.in_(keys), Job.result_key.in_(keys), Job.music_key.in_(keys),
    ))):
        raise Refused("shared_media")
    # Validate the complete manifest before any file mutation. No global sweep.
    if isinstance(store, LocalStorage):
        for key in keys:
            _within(store.root, key)
    paths = await asyncio.to_thread(_work_paths, cfg, ids, uid, keys)
    # Preserve manifest-bearing DB rows on any failure. Absent files on retry
    # are success; newly missing object storage cannot be confused with outage.
    try:
        for key in sorted(keys):
            await store.delete(key)
        await asyncio.to_thread(_remove_work, paths)
    except Exception:
        raise Refused("storage_failed") from None


async def _check_queue(jobs, uid):
    if not jobs:
        return
    from src.worker.tasks import get_queue, heartbeat_key, rerender_lock_key
    queue = await get_queue()
    try:
        keys = [rerender_lock_key(uid)]
        for job in jobs:
            keys.extend([heartbeat_key(str(job.id)), worker_marker(job.id)])
        # Unavailable Redis is not evidence that jobs have stopped.
        if await queue.exists(*keys):
            raise Refused("busy")
    finally:
        await queue.close()


async def _delete_progress(jobs, uid):
    if not jobs:
        return
    from src.worker.tasks import get_queue, progress_key, heartbeat_key, rerender_lock_key
    from src.core.preset import available

    queue = await get_queue()
    try:
        # Only keys of this exact user's jobs. Other ARQ metadata has its
        # existing TTL; never scan/delete arbitrary queue members.
        keys = [rerender_lock_key(uid)]
        for job in jobs:
            jid = str(job.id)
            keys.extend([progress_key(jid), heartbeat_key(jid), f"arq:result:{jid}"])
            keys.extend(progress_key(f"{jid}:{preset}") for preset in available())
        await queue.delete(*keys)
    finally:
        await queue.close()


async def erase(actor: int, uid: int, created_at: datetime, cfg, *, store=None,
                expected_jobs: int | None = None, expected_balance: int | None = None,
                expected_state_hash: str | None = None) -> str:
    if not cfg.admin_erasure_enabled or actor not in cfg.admin_ids or actor == uid:
        raise Refused("unauthorized")
    with erasure_gate.deletion(uid) as acquired:
        if not acquired:
            raise Refused("busy")
        # Keep the user row and DB lock until the scoped storage phase is done.
        # Paid webhooks serialize through the user FK; a late confirmed Stars
        # event is not swallowed and may create a fresh account afterwards.
        async with repo.session() as s:
            if not await s.scalar(select(func.pg_try_advisory_xact_lock(lock_key(uid)))):
                raise Refused("busy")
            owner = await s.scalar(select(User).where(User.id == uid).with_for_update())
            if owner is None:
                raise Refused("missing")
            if owner.created_at != created_at:
                raise Refused("changed")
            jobs = list(await s.scalars(select(Job).where(Job.user_id == uid)))
            if ((expected_jobs is not None and len(jobs) != expected_jobs)
                    or (expected_balance is not None and owner.balance != expected_balance)
                    or (expected_state_hash is not None and expected_state_hash != _state_hash(owner, jobs))):
                raise Refused("changed")
            reason = await _obstacle(s, owner, jobs, cfg)
            if reason:
                raise Refused(reason)
            store = store or make_storage(cfg)
            try:
                await _check_queue(jobs, uid)
            except Refused:
                raise
            except Exception:
                raise Refused("queue_unavailable") from None
            try:
                await _delete_storage(cfg, jobs, uid, store, s)
                await _delete_progress(jobs, uid)
            except Refused:
                raise
            except Exception:
                # Do not leak key/path/exception text. DB metadata kept for retry.
                log.warning("admin erasure storage incomplete")
                raise Refused("storage_failed") from None
            # Cascade jobs, LLM calls, marketing preferences/attempts, rewards
            # (once that additive migration lands); remove non-FK audit tables.
            await s.execute(delete(ActivityEvent).where(ActivityEvent.user_id == uid))
            await s.execute(delete(AdminAction).where(or_(
                AdminAction.user_id == uid, AdminAction.actor_id == uid,
            )))
            await s.execute(delete(User).where(User.id == uid))
        receipt = uuid.uuid4().hex
        # No target/username/request identifiers in the irreversible success log.
        log.info("admin erasure complete receipt=%s", receipt)
        return receipt
