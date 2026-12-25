"""Explicit channel check for one claiming user, not a subscriber list."""
from __future__ import annotations

from aiogram.exceptions import TelegramAPIError

from src.db import channel_rewards


def eligible_member(member) -> bool:
    status = getattr(member.status, "value", member.status)
    return status in {"creator", "administrator", "member"} or (
        status == "restricted" and getattr(member, "is_member", False) is True
    )


async def offer(cfg, user) -> dict:
    enabled = bool(cfg.channel_reward_enabled and cfg.channel_reward_chat and not user.is_blocked)
    return {"enabled": enabled,
            "claimed": await channel_rewards.claimed(user.id) if enabled else False,
            "tokens": channel_rewards.REWARD_TOKENS,
            "url": cfg.channel_url.strip() if enabled else ""}


async def claim(bot, cfg, user) -> dict:
    """Read membership only for the requesting user and the bot itself."""
    if not cfg.channel_reward_enabled or cfg.channel_reward_chat is None or user.is_blocked:
        return {"status": "unavailable"}
    if await channel_rewards.claimed(user.id):
        return {"status": "already_claimed", "balance": user.balance}
    chat = cfg.channel_reward_chat
    try:
        bot_member = await bot.get_chat_member(chat_id=chat, user_id=bot.id)
        if getattr(bot_member.status, "value", bot_member.status) not in {"administrator", "creator"}:
            return {"status": "unavailable"}
        member = await bot.get_chat_member(chat_id=chat, user_id=user.id)
    except (TelegramAPIError, TimeoutError, OSError, ValueError):
        # Never grant on provider errors or unverifiable membership.
        return {"status": "unavailable"}
    if not eligible_member(member):
        return {"status": "not_member"}
    grant = await channel_rewards.grant_verified(user.id)
    if grant is None:
        return {"status": "unavailable"}
    added, balance = grant
    return {"status": "granted" if added else "already_claimed", "balance": balance}
