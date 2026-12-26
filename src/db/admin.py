"""User administration and transactional audit records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, load_only

from src.db import repo
from src.db.models import AdminAction, Job, JobStatus, Payment, User

MAX_BALANCE = 2**31 - 1  # PostgreSQL integer
PAGE_SIZE = 5


class UserNotFound(Exception):
    pass


class BalanceLimit(Exception):
    pass


@dataclass(frozen=True)
class UserPage:
    users: list[User]
    has_newer: bool
    has_older: bool


@dataclass(frozen=True)
class GrantResult:
    balance: int
    applied: bool


async def list_users(
    cursor: int | None = None, *, newer: bool = False, blocked: bool = False,
) -> UserPage:
    """Browse by registration time, not by when Telegram assigned the user's ID."""
    query = select(User)
    if blocked:
        query = query.where(User.is_blocked.is_(True))
    async with repo.session() as session:
        anchor = await session.get(User, cursor) if cursor is not None else None
        if anchor is None:
            cursor, newer = None, False
        else:
            key = tuple_(User.created_at, User.id)
            point = (anchor.created_at, anchor.id)
            query = query.where(key > point if newer else key < point)
        ordering = (User.created_at.asc(), User.id.asc()) if newer else (User.created_at.desc(), User.id.desc())
        rows = list(await session.scalars(query.order_by(*ordering).limit(PAGE_SIZE + 1)))
    page = rows[:PAGE_SIZE]
    extra = len(rows) > PAGE_SIZE
    if newer:
        return UserPage(list(reversed(page)), has_newer=extra, has_older=cursor is not None)
    return UserPage(page, has_newer=cursor is not None, has_older=extra)


async def find_user(query: str) -> User | None:
    if query.isascii() and query.isdecimal():
        user_id = int(query) if len(query) <= 19 else 0
        return await repo.get_user(user_id) if 0 < user_id < 2**63 else None
    username = query.removeprefix("@").lower()
    if not username or len(username) > 64:
        return None
    async with repo.session() as session:
        return await session.scalar(select(User).where(func.lower(User.username) == username)
                                    .order_by(User.last_seen_at.desc()).limit(1))


async def search_users(query: str) -> list[User]:
    query = query.strip()
    if not query or len(query) > 64:
        return []
    exact = await find_user(query)
    if exact is not None:
        return [exact]
    if query.startswith("@") or query.isdecimal() or len(query) < 2:
        return []
    async with repo.session() as session:
        return list(await session.scalars(
            select(User).where(User.first_name.icontains(query, autoescape=True))
            .order_by(User.last_seen_at.desc(), User.id.desc()).limit(PAGE_SIZE)
        ))


@dataclass(frozen=True)
class UserActivity:
    done: int
    active: int
    failed: int
    payments: int
    rub: int
    stars: int
    last_paid_at: datetime | None
    jobs: list[Job]


# Admin summaries don't load file paths, raw errors, transcripts or render plans.
_JOB_FIELDS = load_only(
    Job.id, Job.user_id, Job.kind, Job.version, Job.status, Job.stage, Job.progress,
    Job.error_code, Job.delivered, Job.created_at, Job.started_at, Job.finished_at,
    raiseload=True,
)


async def user_activity(user_id: int) -> UserActivity:
    async with repo.session() as session:
        counts = (await session.execute(select(
            func.count(Job.id).filter(Job.status == JobStatus.DONE),
            func.count(Job.id).filter(Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING])),
            func.count(Job.id).filter(Job.status == JobStatus.FAILED),
        ).where(Job.user_id == user_id))).one()
        payments = (await session.execute(select(
            func.count(Payment.id), func.coalesce(func.sum(Payment.rub), 0),
            func.coalesce(func.sum(Payment.stars), 0), func.max(Payment.created_at),
        ).where(Payment.user_id == user_id))).one()
        jobs = list(await session.scalars(
            select(Job).options(_JOB_FIELDS).where(Job.user_id == user_id)
            .order_by(Job.created_at.desc(), Job.id.desc()).limit(3)
        ))
    return UserActivity(*counts, *payments, jobs)


async def queue_jobs(status: JobStatus, now: datetime) -> list[Job]:
    query = select(Job).options(
        _JOB_FIELDS, joinedload(Job.user).load_only(User.id, User.first_name, User.username, raiseload=True),
    ).where(Job.status == status)
    if status == JobStatus.FAILED:
        failed_at = func.coalesce(Job.finished_at, Job.created_at)
        query = query.where(failed_at >= now - timedelta(hours=24)).order_by(failed_at.desc(), Job.id.desc())
    else:
        query = query.order_by(Job.created_at, Job.id)
    async with repo.session() as session:
        return list(await session.scalars(query.limit(6)))


async def counters() -> tuple[int, int]:
    async with repo.session() as session:
        blocked = await session.scalar(select(func.count(User.id)).where(User.is_blocked.is_(True)))
        granted = await session.scalar(select(func.coalesce(func.sum(AdminAction.tokens), 0))
                                       .where(AdminAction.action == "grant"))
        return blocked or 0, granted or 0


async def recent_actions() -> list[AdminAction]:
    async with repo.session() as session:
        return list(await session.scalars(select(AdminAction)
                                          .order_by(AdminAction.created_at.desc(), AdminAction.request_id)
                                          .limit(10)))


async def _record(
    session: AsyncSession, request_id: str, actor_id: int, user_id: int,
    action: str, *, tokens: int | None = None, outcome: str | None = None,
) -> bool:
    added = await session.scalar(insert(AdminAction).values(
        request_id=request_id, actor_id=actor_id, user_id=user_id, action=action,
        tokens=tokens, outcome=outcome,
    ).on_conflict_do_nothing(index_elements=[AdminAction.request_id]).returning(AdminAction.request_id))
    if added is not None:
        return True
    previous = await session.get(AdminAction, request_id)
    if previous is None or (previous.actor_id, previous.user_id, previous.action, previous.tokens) != (
        actor_id, user_id, action, tokens,
    ):
        raise ValueError("Admin action ID was already used for another action")
    return False


async def grant_tokens(
    user_id: int, amount: int, *, actor_id: int, request_id: str, create_missing: bool = False,
) -> GrantResult:
    if not 0 < amount <= MAX_BALANCE:
        raise BalanceLimit
    async with repo.session() as session:
        if not await _record(session, request_id, actor_id, user_id, "grant", tokens=amount):
            previous = await session.get(AdminAction, request_id)
            assert previous is not None and previous.balance_after is not None
            return GrantResult(previous.balance_after, False)
        if create_missing:
            # A pre-registered recipient receives exactly the amount granted, without a trial bonus.
            await session.execute(insert(User).values(id=user_id, balance=0)
                                  .on_conflict_do_nothing(index_elements=[User.id]))
        balance = await session.scalar(update(User).where(
            User.id == user_id, User.balance <= MAX_BALANCE - amount,
        ).values(balance=User.balance + amount).returning(User.balance))
        if balance is None:
            if await session.get(User, user_id) is None:
                raise UserNotFound
            raise BalanceLimit
        await session.execute(update(AdminAction).where(AdminAction.request_id == request_id)
                              .values(balance_after=balance))
        return GrantResult(balance, True)


async def set_blocked(user_id: int, blocked: bool, *, actor_id: int, request_id: str) -> bool:
    async with repo.session() as session:
        action = "block" if blocked else "unblock"
        if await _record(session, request_id, actor_id, user_id, action):
            result = await session.scalar(update(User).where(User.id == user_id)
                                         .values(is_blocked=blocked).returning(User.is_blocked))
        else:
            result = await session.scalar(select(User.is_blocked).where(User.id == user_id))
        if result is None:
            raise UserNotFound
        return result


async def reserve_message(user_id: int, *, actor_id: int, request_id: str) -> bool:
    async with repo.session() as session:
        if await session.get(User, user_id) is None:
            raise UserNotFound
        return await _record(session, request_id, actor_id, user_id, "message", outcome="pending")


async def message_outcome(request_id: str, outcome: Literal["sent", "rejected", "unconfirmed"]) -> None:
    async with repo.session() as session:
        await session.execute(update(AdminAction).where(
            AdminAction.request_id == request_id, AdminAction.action == "message",
        ).values(outcome=outcome))
