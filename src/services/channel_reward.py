"""Explicit channel check for one claiming user, not a subscriber list."""
from __future__ import annotations

import logging

from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError,
    TelegramRetryAfter, TelegramServerError,
)
from sqlalchemy.exc import SQLAlchemyError

from src.db import audit, channel_rewards

log = logging.getLogger(__name__)


def provider_code(exc: Exception) -> str:
    # Match known Bot API descriptions, never copy any provider text into audit.
    if isinstance(exc, TelegramRetryAfter):
        return "rate_limited"
    if isinstance(exc, TelegramForbiddenError):
        return "membership_forbidden"
    if isinstance(exc, TelegramBadRequest):
        message = exc.message.casefold().removeprefix("bad request: ").strip()
        if message == "chat not found":
            return "chat_not_found"
        if message in {"member list is inaccessible", "chat_admin_required", "not enough rights to manage chat"}:
            return "membership_forbidden"
        return "telegram_bad_request"
    if isinstance(exc, (TelegramNetworkError, TelegramServerError, TimeoutError, OSError)):
        return "network"
    return "unavailable"


async def record_outcome(user_id: int, source: str, code: str) -> None:
    # Same typed metadata and retention rules as other operational events.
    # Audit is best-effort even if its own implementation is replaced/fails.
    outcome = ("accepted" if code in {"granted", "already_claimed"} else
               "rejected" if code in {"not_member", "disabled"} else "failed")
    try:
        await audit.record(user_id=user_id, source=source, action="channel_reward",
                           outcome=outcome, error_code=code)
    except Exception:
        log.warning("channel reward audit unavailable")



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


async def _claim(bot, cfg, user) -> tuple[dict, str]:
    if not cfg.channel_reward_enabled:
        return {"status": "unavailable"}, "disabled"
    if cfg.channel_reward_chat is None or user.is_blocked:
        return {"status": "unavailable"}, "unavailable"
    if await channel_rewards.claimed(user.id):
        return {"status": "already_claimed", "balance": user.balance}, "already_claimed"
    chat = cfg.channel_reward_chat
    try:
        bot_member = await bot.get_chat_member(chat_id=chat, user_id=bot.id)
        if getattr(bot_member.status, "value", bot_member.status) not in {"administrator", "creator"}:
            return {"status": "unavailable"}, "bot_not_admin"
        member = await bot.get_chat_member(chat_id=chat, user_id=user.id)
    except (TelegramAPIError, TimeoutError, OSError, ValueError) as exc:
        # Never grant on provider errors or unverifiable membership.
        return {"status": "unavailable"}, provider_code(exc)
    if not eligible_member(member):
        return {"status": "not_member"}, "not_member"
    grant = await channel_rewards.grant_verified(user.id)
    if grant is None:
        return {"status": "unavailable"}, "unavailable"
    added, balance = grant
    status = "granted" if added else "already_claimed"
    return {"status": status, "balance": balance}, status


async def claim(bot, cfg, user, *, source: str = "bot") -> dict:
    """Read membership only for the requesting user and the bot itself."""
    try:
        result, code = await _claim(bot, cfg, user)
    except (SQLAlchemyError, TimeoutError, OSError):
        result, code = {"status": "unavailable"}, "unavailable"
    await record_outcome(user.id, source, code)
    return result
