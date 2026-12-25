"""Scheduler tests: synthetic users and fake Telegram only."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage
from sqlalchemy import update

from src.bot import marketing as sender
from src.core.config import Settings
from src.db import marketing, repo
from src.db.models import User

NOW = datetime(2026, 12, 26, 13, tzinfo=timezone.utc)


async def no_sleep(_seconds):
    pass


class FakeBot:
    def __init__(self, error=None):
        self.error = error
        self.sent = []

    async def send_message(self, user_id, text, **kw):
        self.sent.append((user_id, text, kw))
        if self.error:
            raise self.error
        return SimpleNamespace(message_id=1)


def enabled_cfg():
    return Settings(_env_file=None, marketing_dispatch_allowed=True, tokens_per_video=23, free_videos=False)


def test_receipt_has_real_balance_and_unsubscribe_in_both_languages(monkeypatch):
    from src.bot import keyboards
    monkeypatch.setattr(keyboards, "_webapp_url", "https://example.test")
    for lang in ("ru", "en"):
        for scenario in marketing.SCENARIOS:
            candidate = marketing.Candidate(42, scenario, "trigger", lang, balance=48, job_id=uuid4())
            text, markup = sender.reminder(candidate)
            buttons = [button for row in markup.inline_keyboard for button in row]
            assert [button.callback_data for button in buttons if button.callback_data] == ["promo:off"]
            assert any(button.web_app and button.web_app.url.startswith("https://example.test") for button in buttons)
            assert "48" in text if scenario == "balance" else "48" not in text
            assert str(candidate.job_id) not in text and "discount" not in text.lower()


async def test_master_gate_never_queries_or_sends(monkeypatch):
    async def never(*a, **k):
        pytest.fail("disabled scheduler must not even select recipients")
    monkeypatch.setattr(marketing, "get_enabled_scenarios", never)
    bot = FakeBot()
    assert await sender.dispatch_once(bot, Settings(_env_file=None), now=NOW, sleeper=no_sleep) == 0
    assert bot.sent == []


async def test_no_enabled_scenario_has_no_candidates(monkeypatch):
    async def none():
        return set()

    async def never(*a, **k):
        pytest.fail("disabled campaign must not select recipients")
    monkeypatch.setattr(marketing, "get_enabled_scenarios", none)
    monkeypatch.setattr(marketing, "eligible_candidates", never)
    bot = FakeBot()
    assert await sender.dispatch_once(bot, enabled_cfg(), now=NOW, sleeper=no_sleep) == 0
    assert bot.sent == []


@pytest.mark.parametrize("error,final_state", [
    (None, "sent"), (ConnectionError("synthetic network uncertainty"), "uncertain"),
    (TelegramForbiddenError(method=SendMessage(chat_id=42, text="test"), message="synthetic blocked"), "refused"),
])
async def test_sender_claims_and_rechecks_before_telegram_then_does_not_redeliver(monkeypatch, error, final_state):
    candidate = marketing.Candidate(42, "balance", "t", "ru", balance=48)
    steps = []
    claimed = False

    async def enabled():
        return {"balance"}

    async def candidates(*args, **kwargs):
        return [candidate]

    async def claim(*args):
        nonlocal claimed
        steps.append("claim")
        old = claimed
        claimed = True
        return not old

    async def still(*args):
        steps.append("recheck")
        return True

    async def finish(c, state, now):
        steps.append(state)
        assert c == candidate

    monkeypatch.setattr(marketing, "get_enabled_scenarios", enabled)
    monkeypatch.setattr(marketing, "eligible_candidates", candidates)
    monkeypatch.setattr(marketing, "claim", claim)
    monkeypatch.setattr(marketing, "still_eligible", still)
    monkeypatch.setattr(marketing, "finish", finish)
    monkeypatch.setattr(marketing, "purge_expired_attempts", no_sleep, raising=False)
    bot = FakeBot(error)
    ret = await sender.dispatch_once(bot, enabled_cfg(), now=NOW, sleeper=no_sleep)
    assert ret == int(error is None)
    assert steps == ["claim", "recheck", final_state]
    assert len(bot.sent) == 1
    assert bot.sent[0][0] == 42 and bot.sent[0][2]["disable_notification"]
    assert await sender.dispatch_once(bot, enabled_cfg(), now=NOW, sleeper=no_sleep) == 0
    assert len(bot.sent) == 1


async def test_optout_between_claim_and_send_cancels_without_telegram(monkeypatch):
    candidate = marketing.Candidate(42, "inactivity", "t", "en")
    async def enabled():
        return {"inactivity"}

    async def claim(*args):
        return True

    async def due(*args, **kwargs):
        return [candidate]

    async def revoked(*args):
        return False

    outcomes = []
    async def finish(c, state, now):
        outcomes.append(state)

    monkeypatch.setattr(marketing, "get_enabled_scenarios", enabled)
    monkeypatch.setattr(marketing, "eligible_candidates", due)
    monkeypatch.setattr(marketing, "claim", claim)
    monkeypatch.setattr(marketing, "still_eligible", revoked)
    monkeypatch.setattr(marketing, "finish", finish)
    monkeypatch.setattr(marketing, "purge_expired_attempts", no_sleep, raising=False)
    bot = FakeBot()
    assert await sender.dispatch_once(bot, enabled_cfg(), now=NOW, sleeper=no_sleep) == 0
    assert bot.sent == [] and outcomes == ["cancelled"]


async def test_full_sender_consent_and_dedup_in_real_synthetic_db(db):
    cfg = enabled_cfg()
    for uid in (2001, 2002):
        await repo.upsert_user(uid, language_code="ru")
    # Exactly same profile, but only one opted in.
    async with repo.session() as s:
        await s.execute(update(User).where(User.id.in_([2001, 2002])).values(
            balance=48, last_seen_at=NOW - timedelta(days=3),
        ))
    await marketing.set_consent(2001, True, 0)
    await marketing.set_enabled_scenarios({"balance"})
    bot = FakeBot()
    assert await sender.dispatch_once(bot, cfg, now=NOW, sleeper=no_sleep) == 1
    assert [row[0] for row in bot.sent] == [2001]
    assert await sender.dispatch_once(bot, cfg, now=NOW, sleeper=no_sleep) == 0
    await marketing.set_consent(2001, False)
    # A new activity trigger must not bypass revoked consent.
    async with repo.session() as s:
        await s.execute(update(User).where(User.id == 2001).values(last_seen_at=NOW))
    assert await sender.dispatch_once(bot, cfg, now=NOW + timedelta(days=4), sleeper=no_sleep) == 0
    assert len(bot.sent) == 1
