"""Synthetic membership verification; PostgreSQL runs with isolated schema in CI."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Chat, Message

from src.core.config import Settings
from src.db import audit, channel_rewards, repo
from src.services import channel_reward


def cfg(**extra):
    return Settings(_env_file=None, channel_reward_enabled=True,
                    channel_url="https://t.me/Example_Channel", **extra)


def user(uid=42, balance=0):
    return SimpleNamespace(id=uid, balance=balance, is_blocked=False)


def member(status, **kw):
    return SimpleNamespace(status=status, **kw)


@pytest.fixture
def ledger(monkeypatch):
    checked = AsyncMock(return_value=False)
    grant = AsyncMock(return_value=(True, 23))
    monkeypatch.setattr(channel_rewards, "claimed", checked)
    monkeypatch.setattr(channel_rewards, "grant_verified", grant)
    monkeypatch.setattr(audit, "record", AsyncMock())
    return checked, grant


def test_config_is_default_off_and_checks_public_or_numeric_channel():
    assert Settings(_env_file=None).channel_reward_enabled is False
    assert cfg().channel_reward_chat == "@Example_Channel"
    assert cfg(channel_reward_chat_id="-1001234567890").channel_reward_chat == -1001234567890
    with pytest.raises(ValueError):
        Settings(_env_file=None, channel_reward_enabled=True, channel_url="https://evil.example/channel")
    with pytest.raises(ValueError):
        Settings(_env_file=None, channel_reward_enabled=True, channel_url="https://t.me/+invite")


@pytest.mark.parametrize("status,extra,accepted", [
    ("member", {}, True), ("administrator", {}, True), ("creator", {}, True),
    ("left", {}, False), ("kicked", {}, False),
    ("restricted", {"is_member": True}, True), ("restricted", {"is_member": False}, False),
])
async def test_claim_checks_only_bot_and_claiming_user(ledger, status, extra, accepted):
    _, grant = ledger
    bot = SimpleNamespace(id=123, get_chat_member=AsyncMock(side_effect=[
        member("administrator"), member(status, **extra)]))
    got = await channel_reward.claim(bot, cfg(), user())
    assert [c.kwargs for c in bot.get_chat_member.await_args_list] == [
        {"chat_id":"@Example_Channel","user_id":123},
        {"chat_id":"@Example_Channel","user_id":42},
    ]
    if accepted:
        assert got == {"status":"granted","balance":23}
        grant.assert_awaited_once_with(42)
    else:
        assert got["status"] == "not_member"
        grant.assert_not_awaited()


async def test_non_admin_or_failed_provider_never_grants(ledger):
    _, grant = ledger
    bot = SimpleNamespace(id=123, get_chat_member=AsyncMock(return_value=member("member")))
    assert (await channel_reward.claim(bot, cfg(), user()))["status"] == "unavailable"
    assert bot.get_chat_member.await_count == 1
    grant.assert_not_awaited()
    bot.get_chat_member.side_effect = TimeoutError()
    assert (await channel_reward.claim(bot, cfg(), user()))["status"] == "unavailable"
    grant.assert_not_awaited()


async def test_disabled_or_already_claimed_no_telegram_calls(ledger):
    checked, grant = ledger
    bot = SimpleNamespace(id=123, get_chat_member=AsyncMock())
    disabled = Settings(_env_file=None, channel_reward_enabled=False)
    assert (await channel_reward.claim(bot, disabled, user()))["status"] == "unavailable"
    checked.assert_not_awaited()
    checked.return_value = True
    assert (await channel_reward.claim(bot, cfg(), user(balance=46))) == {
        "status": "already_claimed", "balance": 46,
    }
    bot.get_chat_member.assert_not_awaited()
    grant.assert_not_awaited()


async def test_existing_balance_and_new_trial_gate_and_concurrent_grant(db, monkeypatch):
    settings = repo.default_settings
    monkeypatch.setattr(settings, "channel_reward_enabled", False)
    monkeypatch.setattr(settings, "trial_videos", 1)
    old = await repo.upsert_user(42)
    assert old.balance == 23
    await repo.credit_payment(42, charge_id="test-paid", stars=879, tokens=240, payload="tokens:240")
    monkeypatch.setattr(settings, "channel_reward_enabled", True)
    assert (await repo.upsert_user(42)).balance == 263
    assert (await repo.upsert_user(43)).balance == 0
    results = await asyncio.gather(*(channel_rewards.grant_verified(43) for _ in range(10)))
    assert sum(bool(r and r[0]) for r in results) == 1
    assert (await repo.get_user(43)).balance == 23
    assert await channel_rewards.claimed(43)
    assert (await repo.upsert_user(43)).balance == 23
    assert await channel_rewards.grant_verified(43) == (False, 23)
    assert await channel_rewards.grant_verified(42) == (True, 286)
    assert (await repo.get_user(42)).balance == 286
    monkeypatch.setattr(settings, "channel_reward_enabled", False)
    assert (await repo.upsert_user(43)).balance == 23


async def test_reward_and_payment_can_credit_concurrently(db, monkeypatch):
    monkeypatch.setattr(repo.default_settings, "channel_reward_enabled", True)
    await repo.upsert_user(42)
    result, paid = await asyncio.gather(
        channel_rewards.grant_verified(42),
        repo.credit_payment(42, charge_id="test-paid-race", stars=136, tokens=23, payload="tokens:23"),
    )
    assert result[0] and paid and (await repo.get_user(42)).balance == 46
    assert await channel_rewards.grant_verified(42) == (False, 46)


def test_gated_signup_sql_never_updates_balance(monkeypatch):
    from datetime import datetime, timezone
    from sqlalchemy.dialects.postgresql import dialect
    monkeypatch.setattr(repo.default_settings, "channel_reward_enabled", True)
    stmt = repo.upsert_user_stmt(1, username=None, first_name=None, language_code="ru",
                                is_admin=False, now=datetime.now(timezone.utc), trial=23)
    compiled = stmt.compile(dialect=dialect())
    assert compiled.params["balance"] == 0
    assert "balance" not in str(compiled).split("DO UPDATE SET", 1)[1].split("RETURNING", 1)[0]


async def test_private_bot_claim_not_group(monkeypatch):
    from src.bot.handlers import common
    from datetime import datetime, timezone
    from aiogram.types import User
    caller = User(id=42, is_bot=False, first_name="Synthetic")
    claim = AsyncMock(return_value={"status":"granted","balance":23})
    upsert = AsyncMock(return_value=SimpleNamespace(id=42, lang="ru"))
    monkeypatch.setattr(common, "_upsert", upsert)
    monkeypatch.setattr(common.channel_reward, "claim", claim)
    callback = SimpleNamespace(from_user=caller, data="channel_reward:claim", answer=AsyncMock())
    callback.message = Message(message_id=1, date=datetime.now(timezone.utc),
                               chat=Chat(id=-100, type="supergroup"))
    await common.on_channel_reward_claim(callback, bot=None)
    claim.assert_not_awaited()
    callback.message = Message(message_id=1, date=datetime.now(timezone.utc),
                               chat=Chat(id=42, type="private"))
    await common.on_channel_reward_claim(callback, bot=None)
    claim.assert_awaited_once()


@pytest.mark.parametrize("fault,code", [
    ("not_admin", "bot_not_admin"), ("forbidden", "membership_forbidden"),
    ("inaccessible", "membership_forbidden"), ("missing", "chat_not_found"),
    ("bad_request", "telegram_bad_request"), ("retry_after", "rate_limited"),
    ("network", "network"), ("timeout", "network"), ("os_error", "network"),
    ("server", "network"), ("generic", "unavailable"),
])
async def test_provider_diagnostics_are_coarse_and_never_grant(ledger, fault, code):
    from aiogram.exceptions import (
        TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError,
        TelegramRetryAfter, TelegramServerError,
    )
    from aiogram.methods import GetChatMember

    method = GetChatMember(chat_id="@Example_Channel", user_id=42)
    private_marker = "PRIVATE_TOKEN_DO_NOT_LOG"
    exception = {
        "forbidden": TelegramForbiddenError(method=method, message=private_marker),
        "inaccessible": TelegramBadRequest(method=method, message="Bad Request: member list is inaccessible"),
        "missing": TelegramBadRequest(method=method, message="Bad Request: chat not found"),
        "bad_request": TelegramBadRequest(method=method, message=private_marker),
        "retry_after": TelegramRetryAfter(method=method, message=private_marker, retry_after=4),
        "network": TelegramNetworkError(method=method, message=private_marker),
        "timeout": TimeoutError(private_marker),
        "os_error": OSError(private_marker),
        "server": TelegramServerError(method=method, message=private_marker),
        "generic": TelegramAPIError(method=method, message=private_marker),
    }.get(fault)
    side_effect = [member("member")] if fault == "not_admin" else [
        member("administrator"), exception,
    ]
    bot = SimpleNamespace(id=123, get_chat_member=AsyncMock(side_effect=side_effect))
    result = await channel_reward.claim(bot, cfg(), user(), source="webapp")
    assert result == {"status": "unavailable"}
    audit.record.assert_awaited_once_with(
        user_id=42, source="webapp", action="channel_reward", outcome="failed", error_code=code,
    )
    assert private_marker not in repr(audit.record.await_args)
    ledger[1].assert_not_awaited()


async def test_diagnostics_distinguish_rejected_granted_repeat_and_disabled(ledger):
    checked, grant = ledger
    bot = SimpleNamespace(id=123, get_chat_member=AsyncMock(side_effect=[
        member("administrator"), member("left"), member("administrator"), member("member"),
    ]))
    disabled = Settings(_env_file=None, channel_reward_enabled=False)
    assert (await channel_reward.claim(bot, disabled, user())) == {"status":"unavailable"}
    checked.assert_not_awaited()
    bot.get_chat_member.assert_not_awaited()
    assert (await channel_reward.claim(bot, cfg(), user())) == {"status":"not_member"}
    grant.assert_not_awaited()
    assert (await channel_reward.claim(bot, cfg(), user())) == {"status":"granted","balance":23}
    checked.return_value = True
    assert (await channel_reward.claim(bot, cfg(), user(balance=23), source="webapp")) == {
        "status":"already_claimed", "balance":23,
    }
    assert [(c.kwargs["source"], c.kwargs["outcome"], c.kwargs["error_code"])
            for c in audit.record.await_args_list] == [
        ("bot", "rejected", "disabled"), ("bot", "rejected", "not_member"),
        ("bot", "accepted", "granted"), ("webapp", "accepted", "already_claimed"),
    ]
    grant.assert_awaited_once_with(42)
    assert bot.get_chat_member.await_count == 4


async def test_audit_failure_does_not_change_grant_or_expose_details(ledger, caplog):
    audit.record.side_effect = RuntimeError("PRIVATE_TOKEN_DO_NOT_LOG")
    bot = SimpleNamespace(id=123, get_chat_member=AsyncMock(side_effect=[
        member("administrator"), member("member"),
    ]))
    assert await channel_reward.claim(bot, cfg(), user()) == {"status":"granted","balance":23}
    ledger[1].assert_awaited_once_with(42)
    assert "PRIVATE_TOKEN_DO_NOT_LOG" not in caplog.text


async def test_reward_outcomes_persist_in_real_database(db, monkeypatch):
    from sqlalchemy import select
    from src.db.models import ActivityEvent
    monkeypatch.setattr(repo.default_settings, "channel_reward_enabled", True)
    owner = await repo.upsert_user(42)
    bot = SimpleNamespace(id=123, get_chat_member=AsyncMock(side_effect=[
        member("administrator"), member("left"), member("administrator"), member("member"),
    ]))
    assert (await channel_reward.claim(bot, cfg(), owner))["status"] == "not_member"
    assert (await channel_reward.claim(bot, cfg(), owner, source="webapp"))["status"] == "granted"
    owner = await repo.get_user(42)
    assert (await channel_reward.claim(bot, cfg(), owner))["status"] == "already_claimed"
    async with repo.session() as session:
        rows = list((await session.scalars(select(ActivityEvent).where(
            ActivityEvent.user_id == 42, ActivityEvent.action == "channel_reward"
        ))).all())
    assert sorted((r.source, r.outcome, r.error_code) for r in rows) == sorted([
        ("bot", "rejected", "not_member"), ("webapp", "accepted", "granted"),
        ("bot", "accepted", "already_claimed"),
    ])
    assert owner.balance == 23
