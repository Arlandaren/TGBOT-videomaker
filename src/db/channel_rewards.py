"""Database side of a one-time +23 channel reward; credit and ledger are atomic."""
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from src.db import repo
from src.db.models import ChannelReward, User

REWARD_TOKENS = 23


async def claimed(user_id: int) -> bool:
    async with repo.session() as s:
        return bool(await s.scalar(select(ChannelReward.user_id).where(ChannelReward.user_id == user_id)))


async def grant_verified(user_id: int) -> tuple[bool, int] | None:
    """Called only after verified membership. Return (new grant, current balance).

    The user row lock and primary key serialize concurrent verified requests from
    bot, web app and future replicas. No rejoin or retries can duplicate credit.
    """
    async with repo.session() as s:
        owner = (await s.execute(select(User).where(User.id == user_id).with_for_update())).scalar_one_or_none()
        if owner is None or owner.is_blocked:
            return None
        added = (await s.execute(insert(ChannelReward).values(
            user_id=user_id, tokens=REWARD_TOKENS, granted_at=datetime.now(timezone.utc),
        ).on_conflict_do_nothing(index_elements=[ChannelReward.user_id]).returning(ChannelReward.user_id))).scalar_one_or_none()
        if added is None:
            return False, owner.balance
        balance = (await s.execute(update(User).where(User.id == user_id)
                                   .values(balance=User.balance + REWARD_TOKENS)
                                   .returning(User.balance))).scalar_one()
        return True, balance
