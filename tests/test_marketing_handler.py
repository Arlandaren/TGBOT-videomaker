"""Private explicit consent and aggregate-only admin command contracts."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.bot.handlers import marketing as h
from src.core.i18n import t

pytestmark = pytest.mark.anyio


class FakeMessage:
    def __init__(self, uid=42, *, chat_type="private", chat_id=None, lang="ru"):
        self.from_user = SimpleNamespace(id=uid, language_code=lang, username=None, first_name="Test")
        self.chat = SimpleNamespace(id=uid if chat_id is None else chat_id, type=chat_type)
        self.answer = AsyncMock()


def command(args=None):
    return SimpleNamespace(args=args)


@pytest.fixture
def wired(monkeypatch):
    db_user = SimpleNamespace(id=42, lang="en", is_blocked=False)
    db = {
        "get_user": AsyncMock(return_value=db_user),
        "upsert_user": AsyncMock(return_value=db_user),
    }
    calls = {
        "get_consent": AsyncMock(return_value=None),
        "set_consent": AsyncMock(),
        "get_enabled_scenarios": AsyncMock(return_value=set()),
        "set_enabled_scenarios": AsyncMock(),
        "preview_counts": AsyncMock(return_value={s: 0 for s in h.marketing.SCENARIOS}),
    }
    for key, mock in calls.items():
        monkeypatch.setattr(h.marketing, key, mock)
    for key, mock in db.items():
        monkeypatch.setattr(h.repo, key, mock)
    monkeypatch.setattr(h.settings, "admin_ids", [7])
    monkeypatch.setattr(h.settings, "marketing_dispatch_allowed", False)
    return SimpleNamespace(**db, **calls)


@pytest.mark.parametrize("raw,minutes", [
    ("+03:00", 180), ("-05:30", -330), ("+00:00", 0),
    ("-12:00", -720), ("+14:00", 840), ("+05:45", 345),
])
def test_offset_range_and_format(raw, minutes):
    assert h.parse_offset(raw) == minutes
    assert h.format_offset(minutes) == raw


@pytest.mark.parametrize("raw", ["", "+15:00", "-12:01", "+14:01", "+01:60", "03:00", "+3:00", "+03:00 extra", "UTC+03:00"])
def test_invalid_offsets(raw):
    assert h.parse_offset(raw) is None


async def test_status_defaults_off_and_does_not_enroll(wired):
    msg = FakeMessage()
    await h.on_promo(msg, command())
    wired.set_consent.assert_not_awaited()
    wired.upsert_user.assert_not_awaited()
    text = msg.answer.await_args.args[0]
    assert "off" in text and "/promo on" in text and "/promo off" in text
    assert msg.answer.await_args.kwargs["reply_markup"] is None


async def test_consent_requires_explicit_on_and_chosen_utc_offset(wired):
    msg = FakeMessage()
    await h.on_promo(msg, command("on"))
    await h.on_promo(msg, command("on +14:01"))
    wired.set_consent.assert_not_awaited()
    await h.on_promo(msg, command("on -05:30"))
    wired.set_consent.assert_awaited_once_with(42, enabled=True, offset_minutes=-330)
    wired.upsert_user.assert_awaited_once()  # reset last_seen before opt-in
    text = msg.answer.await_args.args[0]
    assert "UTC-05:30" in text
    assert msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "promo:off"


async def test_new_user_created_only_on_explicit_valid_consent(wired):
    msg = FakeMessage()
    wired.get_user.return_value = None
    await h.on_promo(msg, command())
    await h.on_promo(msg, command("off"))
    wired.upsert_user.assert_not_awaited()
    await h.on_promo(msg, command("on +00:00"))
    wired.upsert_user.assert_awaited_once()
    wired.set_consent.assert_awaited_once_with(42, enabled=True, offset_minutes=0)


async def test_blocked_account_can_decline_but_cannot_enroll(wired):
    wired.get_user.return_value.is_blocked = True
    msg = FakeMessage()
    await h.on_promo(msg, command("on +03:00"))
    wired.set_consent.assert_not_awaited()
    await h.on_promo(msg, command("off"))
    wired.set_consent.assert_awaited_once_with(42, enabled=False)


async def test_any_private_user_can_turn_off_promotions_even_when_globally_disabled(wired):
    msg = FakeMessage()
    await h.on_promo(msg, command("off"))
    wired.set_consent.assert_awaited_once_with(42, enabled=False)
    assert msg.answer.await_args.args[0] == t("promo.disabled", "en")


async def test_opt_out_callback_never_accepts_target_id_or_changes_foreign_consent(wired):
    msg = FakeMessage()
    cb = SimpleNamespace(from_user=msg.from_user, message=msg, data="promo:off:99", answer=AsyncMock())
    await h.on_promo_optout(cb)
    wired.set_consent.assert_not_awaited()
    cb.data = "promo:off"
    cb.message.chat.id = 99
    await h.on_promo_optout(cb)
    wired.set_consent.assert_not_awaited()
    cb.message.chat.id = 42
    await h.on_promo_optout(cb)
    wired.set_consent.assert_awaited_once_with(42, enabled=False)
    assert cb.answer.await_args.kwargs["show_alert"] is True


@pytest.mark.parametrize("kind,chat_id", [("group", 42), ("private", 99)])
async def test_non_private_or_other_chat_cannot_operate_any_controls(wired, kind, chat_id):
    msg = FakeMessage(chat_type=kind, chat_id=chat_id)
    await h.on_promo(msg, command("on +03:00"))
    await h.on_promo(msg, command("off"))
    await h.on_marketing(msg, command("enable balance"))
    wired.get_user.assert_not_awaited()
    wired.set_consent.assert_not_awaited()
    wired.get_enabled_scenarios.assert_not_awaited()
    msg.answer.assert_not_awaited()


async def test_admin_access_configured_ids_only(wired):
    wired.get_user.return_value.is_admin = True
    msg = FakeMessage(uid=42)
    await h.on_marketing(msg, command("preview"))
    await h.on_marketing(msg, command("enable balance"))
    await h.on_marketing(msg, command("disable"))
    wired.get_user.assert_not_awaited()
    wired.preview_counts.assert_not_awaited()
    wired.set_enabled_scenarios.assert_not_awaited()


async def test_admin_preview_is_aggregate_only_even_without_dispatch_permission(wired):
    msg = FakeMessage(uid=7)
    wired.preview_counts.return_value = {"balance": 1000, "inactivity": 12, "trial_offer": 3, "clean_trial": 7}
    await h.on_marketing(msg, command("preview"))
    wired.preview_counts.assert_awaited_once()
    assert wired.preview_counts.await_args.kwargs["scenarios"] == set(h.marketing.SCENARIOS)
    assert wired.preview_counts.await_args.kwargs["now"].tzinfo is not None
    wired.set_enabled_scenarios.assert_not_awaited()
    out = msg.answer.await_args.args[0]
    assert "1000+" in out and "12" in out and "3" in out and "7" in out
    assert "no actual offer" in out and "Nothing was sent" in out


async def test_enable_cannot_bypass_dispatch_gate_or_accept_unconfigured_scenarios(wired, monkeypatch):
    msg = FakeMessage(uid=7)
    await h.on_marketing(msg, command("enable balance"))
    wired.set_enabled_scenarios.assert_not_awaited()
    monkeypatch.setattr(h.settings, "marketing_dispatch_allowed", True)
    for args in ("enable balance,discount", "enable balance,", "enable balance,balance", "enable"):
        await h.on_marketing(msg, command(args))
    wired.set_enabled_scenarios.assert_not_awaited()
    await h.on_marketing(msg, command("enable balance, trial_offer"))
    wired.set_enabled_scenarios.assert_awaited_once_with({"balance", "trial_offer"})


async def test_disable_always_works_for_configured_private_admin(wired):
    msg = FakeMessage(uid=7)
    await h.on_marketing(msg, command("disable"))
    wired.set_enabled_scenarios.assert_awaited_once_with(set())


def test_optout_markup_and_help_both_languages():
    for lang in ("ru", "en"):
        button = h.promo_optout_markup(lang).inline_keyboard[0][0]
        assert button.callback_data == "promo:off"
        assert button.text == t("promo.button_off", lang)
        assert "/promo:" in t("help.text", lang)


async def test_enabled_status_reports_the_explicit_offset_and_optout(wired):
    msg = FakeMessage()
    wired.get_consent.return_value = SimpleNamespace(enabled=True, offset_minutes=345)
    await h.on_promo(msg, command())
    assert "UTC+05:45" in msg.answer.await_args.args[0]
    assert msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "promo:off"
    wired.set_consent.assert_not_awaited()


async def test_even_configured_admin_cannot_enable_in_group_or_foreign_chat(wired, monkeypatch):
    monkeypatch.setattr(h.settings, "marketing_dispatch_allowed", True)
    for msg in (FakeMessage(uid=7, chat_type="supergroup"), FakeMessage(uid=7, chat_id=8)):
        await h.on_marketing(msg, command("enable balance"))
        await h.on_marketing(msg, command("preview"))
        msg.answer.assert_not_awaited()
    wired.set_enabled_scenarios.assert_not_awaited()
    wired.preview_counts.assert_not_awaited()


def _callback(msg, data):
    return SimpleNamespace(from_user=msg.from_user, message=msg, data=data, answer=AsyncMock())


def _callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def test_optional_promo_is_discoverable_without_blocking_start_or_support():
    from src.bot.keyboards import welcome_inline_keyboard, support_keyboard
    for lang in ("ru", "en"):
        welcome = welcome_inline_keyboard(lang)
        assert _callbacks(welcome)[0] == "menu:start"
        assert _callbacks(welcome)[-1] == "promo:show"
        assert _callbacks(support_keyboard(lang))[-1] == "promo:show"


async def test_inline_disclosure_then_yes_and_skip_never_enroll(wired):
    msg = FakeMessage()
    wired.get_user.return_value = None
    await h.on_promo_inline(_callback(msg, "promo:show"))
    text = msg.answer.await_args.args[0]
    assert "promotional offers" not in text  # no persisted user; client language Russian
    assert "рекламные предложения" in text and "оплате и готовых роликах" in text
    assert _callbacks(msg.answer.await_args.kwargs["reply_markup"]) == ["promo:yes", "promo:skip"]
    await h.on_promo_inline(_callback(msg, "promo:yes"))
    zones = _callbacks(msg.answer.await_args.kwargs["reply_markup"])
    assert "promo:tz:+03:00" in zones and "promo:tz:+08:00" in zones
    assert "promo:skip" in zones and "promo:other" in zones
    await h.on_promo_inline(_callback(msg, "promo:skip"))
    wired.set_consent.assert_not_awaited()
    wired.upsert_user.assert_not_awaited()


async def test_inline_only_final_valid_timezone_explicitly_enrolls(wired):
    msg = FakeMessage()
    await h.on_promo_inline(_callback(msg, "promo:show"))
    await h.on_promo_inline(_callback(msg, "promo:yes"))
    wired.set_consent.assert_not_awaited()
    await h.on_promo_inline(_callback(msg, "promo:tz:+15:00"))
    wired.set_consent.assert_not_awaited()
    await h.on_promo_inline(_callback(msg, "promo:tz:+08:00"))
    wired.upsert_user.assert_awaited_once()
    wired.set_consent.assert_awaited_once_with(42, enabled=True, offset_minutes=480)
    assert "UTC+08:00" in msg.answer.await_args.args[0]
    assert _callbacks(msg.answer.await_args.kwargs["reply_markup"]) == ["promo:off"]


async def test_inline_status_of_existing_opt_in_has_easy_off_and_skip(wired):
    msg = FakeMessage()
    wired.get_consent.return_value = SimpleNamespace(enabled=True, offset_minutes=180)
    await h.on_promo_inline(_callback(msg, "promo:show"))
    assert "UTC+03:00" in msg.answer.await_args.args[0]
    assert _callbacks(msg.answer.await_args.kwargs["reply_markup"]) == ["promo:yes", "promo:off", "promo:skip"]
    await h.on_promo_inline(_callback(msg, "promo:skip"))
    wired.set_consent.assert_not_awaited()


@pytest.mark.parametrize("kind,chat_id", [("group", 42), ("private", 99)])
async def test_inline_consent_cannot_be_changed_for_another_user_or_group(wired, kind, chat_id):
    msg = FakeMessage(chat_type=kind, chat_id=chat_id)
    await h.on_promo_inline(_callback(msg, "promo:tz:+03:00"))
    wired.get_user.assert_not_awaited()
    wired.set_consent.assert_not_awaited()


async def test_inline_alternate_offset_instructions_and_blocked_user_do_not_enroll(wired):
    msg = FakeMessage()
    await h.on_promo_inline(_callback(msg, "promo:other"))
    assert "/promo on +05:30" in msg.answer.await_args.args[0]
    wired.get_user.return_value.is_blocked = True
    await h.on_promo_inline(_callback(msg, "promo:tz:+03:00"))
    wired.set_consent.assert_not_awaited()
    wired.upsert_user.assert_not_awaited()


async def test_real_aiogram_callback_dispatch_keeps_optin_explicit(wired, monkeypatch):
    from datetime import datetime, timezone
    from aiogram import Bot, Dispatcher
    from aiogram.types import CallbackQuery, Chat, Message, Update, User

    answers = []
    notices = []

    async def answer_message(self, text, **kw):
        notices.append((text, kw))

    async def answer_callback(self, *args, **kwargs):
        answers.append((self.data, args, kwargs))

    monkeypatch.setattr(Message, "answer", answer_message)
    monkeypatch.setattr(CallbackQuery, "answer", answer_callback)
    dp = Dispatcher()
    h.router._parent_router = None
    dp.include_router(h.router)
    bot = Bot("1:test")
    user = User(id=42, is_bot=False, first_name="Synthetic", language_code="en")
    try:
        for i, data in enumerate(("promo:show", "promo:yes", "promo:skip", "promo:tz:+03:00", "promo:off"), 1):
            message = Message(message_id=i, date=datetime.now(timezone.utc), chat=Chat(id=42, type="private"),
                              text="settings", from_user=user)
            callback = CallbackQuery(id=f"cb{i}", from_user=user, chat_instance="test", data=data, message=message)
            await dp.feed_update(bot, Update(update_id=i, callback_query=callback))
            if i <= 3:
                wired.set_consent.assert_not_awaited()
    finally:
        await bot.session.close()
        h.router._parent_router = None
    assert wired.set_consent.await_count == 2
    assert wired.set_consent.await_args_list[0].kwargs == {"enabled": True, "offset_minutes": 180}
    assert wired.set_consent.await_args_list[1].kwargs == {"enabled": False}
    assert [a[0] for a in answers] == ["promo:show", "promo:yes", "promo:skip", "promo:tz:+03:00", "promo:off"]
    assert len(notices) == 3
