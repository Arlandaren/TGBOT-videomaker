"""User administration and transactional audit records."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db import repo
from src.db.models import AdminAction, Job, JobStatus, Payment, User

MAX_BALANCE = 2**31 - 1  # PostgreSQL integer
PAGE_SIZE = 10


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


async def list_users(cursor: int | None = None, *, newer: bool = False) -> UserPage:
    """Cursor navigation stays stable when new users join between button clicks."""
    query = select(User)
    if cursor is not None:
        query = query.where(User.id > cursor if newer else User.id < cursor)
    query = query.order_by(User.id.asc() if newer else User.id.desc()).limit(PAGE_SIZE + 1)
    async with repo.session() as session:
        rows = list(await session.scalars(query))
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


async def user_activity(user_id: int) -> tuple[int, int, int]:
    async with repo.session() as session:
        job_counts = (await session.execute(select(
            func.count(Job.id).filter(Job.status == JobStatus.DONE),
            func.count(Job.id).filter(Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING])),
        ).where(Job.user_id == user_id))).one()
        payments = await session.scalar(select(func.count(Payment.id)).where(Payment.user_id == user_id))
        return job_counts[0], job_counts[1], payments or 0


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
