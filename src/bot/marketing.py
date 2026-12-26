"""Opt-in lifecycle reminders, separate from transactional messages.

Claim every trigger durably before calling Telegram. An ambiguous result or
crash is terminal for that trigger: retrying risks duplicate messages.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup

from src.bot.handlers.marketing import promo_optout_markup
from src.bot.keyboards import app_keyboard
from src.core.config import Settings, settings
from src.core.i18n import tokens_text
from src.db import marketing as db

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def reminder(candidate: db.Candidate) -> tuple[str, InlineKeyboardMarkup]:
    """Render only verified facts, never customer content."""
    lang = "en" if candidate.lang == "en" else "ru"
    sections = {"balance": "studio", "trial_offer": "videos", "clean_trial": "videos", "inactivity": "studio"}
    if candidate.scenario == "balance":
        if candidate.balance is None or candidate.balance <= 0:
            raise ValueError("balance reminder requires available tokens")
        balance = tokens_text(candidate.balance, lang)
        message = (
            f"У тебя ещё {balance} на балансе. Хочешь собрать новый ролик? Открой ClipLy."
            if lang == "ru" else f"You still have {balance} on your balance. Ready to make another reel? Open ClipLy."
        )
    elif candidate.scenario == "trial_offer":
        if candidate.job_id is None:
            raise ValueError("ready video required")
        message = (
            "Твой ролик готов. Первая оплата доступного пакета откроет скачивание без водяного знака. Посмотри ролик в ClipLy."
            if lang == "ru" else "Your reel is ready. Your first paid package unlocks a watermark-free download. View the reel in ClipLy."
        )
    elif candidate.scenario == "clean_trial":
        if candidate.job_id is None:
            raise ValueError("retained video required")
        message = (
            "После пополнения твой готовый ролик доступен без водяного знака. Открой «Мои ролики», чтобы скачать оригинал."
            if lang == "ru" else "After topping up, your finished reel is available without a watermark. Open My reels to download it."
        )
    elif candidate.scenario == "inactivity":
        message = (
            "Пора за новым роликом? Открой студию ClipLy и преврати ещё одно видео в готовый клип."
            if lang == "ru" else "Ready for your next reel? Open ClipLy studio and turn another video into a finished clip."
        )
    else:
        raise ValueError("unconfigured marketing scenario")

    message += (
        "\n\nНапоминание по твоему согласию. Отключить можно кнопкой ниже."
        if lang == "ru" else "\n\nYou opted in to these reminders. You can unsubscribe below."
    )
    app = app_keyboard(sections[candidate.scenario], lang)
    stop = promo_optout_markup(lang)
    return message, InlineKeyboardMarkup(inline_keyboard=[
        *(app.inline_keyboard if app is not None else []), *stop.inline_keyboard,
    ])


async def dispatch_once(bot: Bot, cfg: Settings = settings, *, now: datetime | None = None,
                        sleeper=asyncio.sleep) -> int:
    """Send at most one bounded batch, serially. Return confirmed sends."""
    if not cfg.marketing_dispatch_allowed:
        return 0
    scenarios = await db.get_enabled_scenarios()
    if not scenarios:
        return 0
    clock = (lambda: now) if now is not None else _now
    candidates = await db.eligible_candidates(
        cfg, now=clock(), scenarios=scenarios, limit=cfg.marketing_batch_size,
    )
    sent = 0
    for candidate in candidates[:cfg.marketing_batch_size]:
        from src.core import erasure_gate
        with erasure_gate.request(candidate.user_id) as allowed:
            if not allowed:
                continue
            if not await db.claim(candidate, cfg, clock()):
                continue
            status = "cancelled"
            stop_batch = False
            try:
                # Consent can change while a claimed event is waiting.
                if await db.still_eligible(candidate, cfg, clock()):
                    text, keyboard = reminder(candidate)
                    try:
                        await asyncio.wait_for(
                            bot.send_message(candidate.user_id, text, reply_markup=keyboard,
                                             disable_notification=True, parse_mode=None),
                            timeout=20,
                        )
                    except TelegramForbiddenError:
                        status = "refused"
                    except TelegramRetryAfter:
                        status, stop_batch = "failed", True
                    except TelegramBadRequest:
                        status = "failed"
                    except Exception as exc:
                        # Network error may be AFTER actual delivery. Never resend.
                        status, stop_batch = "uncertain", True
                        log.warning("marketing delivery not confirmed: %s", type(exc).__name__)
                    else:
                        status = "sent"
                        sent += 1
            except asyncio.CancelledError:
                status = None
                await asyncio.shield(db.finish(candidate, "uncertain", clock()))
                raise
            except Exception as exc:
                status, stop_batch = "uncertain", True
                log.warning("marketing operation failed: %s", type(exc).__name__)
            finally:
                # Claim was committed before sending, even if finalization fails.
                if status is not None:
                    try:
                        await db.finish(candidate, status, clock())
                    except Exception as exc:
                        log.warning("marketing status write failed: %s", type(exc).__name__)
            if stop_batch:
                break
            await sleeper(1.0)
    return sent


async def run(bot: Bot, cfg: Settings = settings) -> None:
    """Prune expired attempts independently of the optional sending gate."""
    await asyncio.sleep(10)
    while True:
        try:
            await db.purge_expired_attempts(_now())
            await dispatch_once(bot, cfg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("marketing scheduler stopped batch: %s", type(exc).__name__)
        await asyncio.sleep(cfg.marketing_check_seconds)
