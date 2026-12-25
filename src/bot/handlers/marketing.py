"""Explicit private opt-in and aggregate-only promotional reminder controls."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.core.config import settings
from src.core.i18n import lang_of, t
from src.db import marketing, repo

router = Router(name="marketing")
_PREVIEW_LIMIT = 1000
_OPT_OUT_CALLBACK = "promo:off"
_OFFSET = re.compile(r"([+-])([0-9]{2}):([0-5][0-9])")


def parse_offset(value: str) -> int | None:
    """A user-entered UTC offset, not a location or time zone lookup."""
    match = _OFFSET.fullmatch(value)
    if match is None:
        return None
    sign, hours, minutes = match.groups()
    result = (int(hours) * 60 + int(minutes)) * (-1 if sign == "-" else 1)
    return result if -12 * 60 <= result <= 14 * 60 else None


def format_offset(minutes: int) -> str:
    absolute = abs(minutes)
    return f"{'+' if minutes >= 0 else '-'}{absolute // 60:02}:{absolute % 60:02}"


def promo_optout_button(lang: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=t("promo.button_off", lang), callback_data=_OPT_OUT_CALLBACK)


def promo_optout_markup(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[promo_optout_button(lang)]])


def _own_private(message: Message | None, user: object | None) -> bool:
    """Do not change consent or reveal settings in groups or forwarded inline use."""
    if message is None or user is None:
        return False
    chat = getattr(message, "chat", None)
    return (
        chat is not None
        and chat.type == ChatType.PRIVATE
        and getattr(chat, "id", None) == getattr(user, "id", None)
    )


def _args(command: CommandObject | None) -> list[str]:
    return (getattr(command, "args", None) or "").strip().split(maxsplit=1)


def _scenario_order() -> tuple[str, ...]:
    return tuple(sorted(marketing.SCENARIOS))


def _scenario_label(scenario: str, lang: str) -> str:
    return t(f"promo.scenario.{scenario}", lang)


def _enabled_labels(scenarios: set[str], lang: str) -> str:
    return ", ".join(_scenario_label(s, lang) for s in _scenario_order() if s in scenarios) or t("marketing.none", lang)


def _consent_markup(lang: str, enabled: bool) -> InlineKeyboardMarkup:
    first = InlineKeyboardButton(
        text=t("promo.button_change_timezone" if enabled else "promo.button_yes", lang),
        callback_data="promo:yes",
    )
    rows = [[first]]
    if enabled:
        rows.append([promo_optout_button(lang)])
    rows.append([InlineKeyboardButton(text=t("promo.button_skip", lang), callback_data="promo:skip")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _timezone_markup(lang: str) -> InlineKeyboardMarkup:
    # No inferred/default option. A labelled timezone button is the final
    # explicit consent action; uncommon offsets remain available via command.
    zones = ("+00:00", "+01:00", "+02:00", "+03:00", "+05:30", "+08:00", "-05:00", "-08:00")
    rows = [[InlineKeyboardButton(
        text=t("promo.button_activate_zone", lang, offset=zone),
        callback_data=f"promo:tz:{zone}",
    )] for zone in zones]
    rows.extend([
        [InlineKeyboardButton(text=t("promo.button_other_timezone", lang), callback_data="promo:other")],
        [InlineKeyboardButton(text=t("promo.button_skip", lang), callback_data="promo:skip")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _enroll(message: Message, user, db_user, offset: int) -> None:
    """One final explicit activation path for both the command and the button."""
    lang = lang_of(db_user or user)
    if getattr(db_user, "is_blocked", False):
        await message.answer(t("promo.blocked", lang))
        return
    db_user = await repo.upsert_user(
        user.id,
        username=getattr(user, "username", None),
        first_name=getattr(user, "first_name", None),
        language_code=getattr(user, "language_code", None),
        is_admin=user.id in settings.admin_ids,
    )
    lang = lang_of(db_user or user)
    if getattr(db_user, "is_blocked", False):
        await message.answer(t("promo.blocked", lang))
        return
    await marketing.set_consent(user.id, enabled=True, offset_minutes=offset)
    await message.answer(t("promo.enabled", lang, offset=format_offset(offset)), reply_markup=promo_optout_markup(lang))


@router.callback_query(F.data.in_({"promo:show", "promo:yes", "promo:skip", "promo:other"}) | F.data.startswith("promo:tz:"))
async def on_promo_inline(callback: CallbackQuery) -> None:
    user = callback.from_user
    message = callback.message
    data = callback.data or ""
    if not _own_private(message, user) or not callable(getattr(message, "answer", None)):
        await callback.answer()
        return
    db_user = await repo.get_user(user.id)
    lang = lang_of(db_user or user)
    if data == "promo:skip":
        await callback.answer(t("promo.no_change", lang))
        return
    if data == "promo:show":
        consent = await marketing.get_consent(user.id)
        enabled = bool(consent is not None and consent.enabled)
        status = (t("promo.status_on", lang, offset=format_offset(consent.offset_minutes))
                  if enabled else t("promo.status_off", lang))
        await callback.answer()
        await message.answer(f"{status}\n\n{t('promo.inline_info', lang)}",
                             reply_markup=_consent_markup(lang, enabled))
        return
    if data == "promo:yes":
        await callback.answer()
        await message.answer(t("promo.choose_timezone", lang), reply_markup=_timezone_markup(lang))
        return
    if data == "promo:other":
        await callback.answer()
        await message.answer(t("promo.other_timezone", lang))
        return
    if data.startswith("promo:tz:"):
        offset = parse_offset(data[len("promo:tz:"):])
        if offset is None:
            await callback.answer(t("promo.invalid_offset", lang), show_alert=True)
            return
        # Final button explicitly says Enable and carries the chosen offset.
        await callback.answer()
        await _enroll(message, user, db_user, offset)
        return
    await callback.answer()


@router.message(Command("promo", "notifications"))
async def on_promo(message: Message, command: CommandObject | None = None) -> None:
    user = message.from_user
    if not _own_private(message, user):
        return
    assert user is not None
    db_user = await repo.get_user(user.id)
    lang = lang_of(db_user or user)
    args = _args(command)
    if not args:
        consent = await marketing.get_consent(user.id)
        if consent is not None and consent.enabled:
            status = t("promo.status_on", lang, offset=format_offset(consent.offset_minutes))
            markup = promo_optout_markup(lang)
        else:
            status = t("promo.status_off", lang)
            markup = None
        await message.answer(f"{status}\n\n{t('promo.help', lang)}", reply_markup=markup)
        return
    if args == ["off"]:
        # Also works when dispatch is disabled. No account creation just to decline.
        if db_user is not None:
            await marketing.set_consent(user.id, enabled=False)
        await message.answer(t("promo.disabled", lang))
        return
    if len(args) == 2 and args[0] == "on":
        offset = parse_offset(args[1])
        if offset is None:
            await message.answer(t("promo.invalid_offset", lang))
            return
        await _enroll(message, user, db_user, offset)
        return
    await message.answer(t("promo.help", lang))


@router.callback_query(F.data == _OPT_OUT_CALLBACK)
async def on_promo_optout(callback: CallbackQuery) -> None:
    user = callback.from_user
    if callback.data != _OPT_OUT_CALLBACK or not _own_private(callback.message, user):
        await callback.answer()
        return
    db_user = await repo.get_user(user.id)
    if db_user is not None:
        await marketing.set_consent(user.id, enabled=False)
    await callback.answer(t("promo.disabled", lang_of(db_user or user)), show_alert=True)


@router.message(Command("marketing"))
async def on_marketing(message: Message, command: CommandObject | None = None) -> None:
    user = message.from_user
    if not _own_private(message, user):
        return
    assert user is not None
    # Never trust the database's cached admin bit or a caller-supplied ID.
    if user.id not in settings.admin_ids:
        await message.answer(t("marketing.denied", lang_of(user)))
        return
    lang = lang_of(await repo.get_user(user.id) or user)
    args = _args(command)
    if args == ["disable"]:
        # Emergency stop is independent of the dispatch environment flag.
        await marketing.set_enabled_scenarios(set())
        await message.answer(t("marketing.disabled", lang))
        return
    if len(args) == 2 and args[0] == "enable":
        parts = [part.strip() for part in args[1].split(",")]
        requested = set(parts)
        if not all(parts) or len(parts) != len(requested) or not requested <= set(marketing.SCENARIOS):
            await message.answer(t("marketing.bad_scenarios", lang))
            return
        if not settings.marketing_dispatch_allowed:
            await message.answer(t("marketing.gate_closed", lang))
            return
        await marketing.set_enabled_scenarios(requested)
        await message.answer(t("marketing.enabled", lang, scenarios=_enabled_labels(requested, lang)))
        return
    enabled = set(await marketing.get_enabled_scenarios())
    dispatch = t("marketing.gate_on" if settings.marketing_dispatch_allowed else "marketing.gate_off", lang)
    status = t("marketing.status", lang, dispatch=dispatch, scenarios=_enabled_labels(enabled, lang))
    discount = t("marketing.discount_disabled", lang)
    if args == ["preview"]:
        # Counts only, no names/profile data or message texts even for an admin.
        counts = await marketing.preview_counts(
            settings, now=datetime.now(timezone.utc), scenarios=set(marketing.SCENARIOS), limit=_PREVIEW_LIMIT,
        )
        rows = []
        for scenario in _scenario_order():
            count = counts.get(scenario, 0)
            rendered = f"{_PREVIEW_LIMIT}+" if count >= _PREVIEW_LIMIT else str(count)
            rows.append(f"• {_scenario_label(scenario, lang)}: {rendered}")
        await message.answer("\n".join([status, "", t("marketing.preview", lang), *rows, "", discount]))
        return
    await message.answer("\n".join([status, "", t("marketing.help", lang), "", discount]))
