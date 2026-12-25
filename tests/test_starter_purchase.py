"""One-time first purchase: provider confirmation is still always credited.

DB scenarios use the existing isolated PostgreSQL fixture (required in CI).
No real provider requests.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.bot.handlers import payments
from src.db import repo
from src.payments import orders
from src.payments.wata import Transaction


async def make_user(uid=42, **kw):
    return await repo.upsert_user(uid, username="synthetic", first_name="Test", language_code="ru", **kw)


async def starter(uid=42):
    return await repo.create_starter_wata_order(user_id=uid, tokens=23, rub=199, amount_minor=19900)


async def test_first_offer_not_consumed_by_tokens_or_referrals(db):
    await make_user()
    async with repo.session() as s:
        from sqlalchemy import update
        from src.db.models import User
        await s.execute(update(User).where(User.id == 42).values(balance=999))
    assert await repo.starter_checkout_reason(42) is None
    await repo.credit_payment(42, charge_id="test-first", stars=879, tokens=240, payload="tokens:240")
    assert await repo.starter_checkout_reason(42) == "pay.starter_used"
    with pytest.raises(repo.StarterUnavailable):
        await starter()


async def test_two_starter_wata_attempts_are_serialized(db):
    await make_user()
    results = await asyncio.gather(starter(), starter(), return_exceptions=True)
    assert sum(isinstance(x, repo.StarterUnavailable) for x in results) == 1
    assert await repo.starter_checkout_reason(42, checkout_id="stars-attempt", reserve=True) == "pay.starter_pending"


async def test_stars_reservation_prevents_competing_checkout_and_can_expire(db):
    await make_user()
    assert await repo.starter_checkout_reason(42, checkout_id="a", reserve=True) is None
    assert await repo.starter_checkout_reason(42, checkout_id="a", reserve=True) is None
    assert await repo.starter_checkout_reason(42, checkout_id="b", reserve=True) == "pay.starter_pending"
    with pytest.raises(repo.StarterUnavailable):
        await starter()
    await repo.set_user_settings(42, _starter_checkout_v1={"id": "a", "until": 1})
    order = await starter()
    assert order.rub == 199 and order.tokens == 23


async def test_late_confirmed_wata_credits_even_after_paid_stars(db):
    await make_user()
    order = await starter()
    await repo.set_wata_link(order.id, "synthetic-link", datetime.now(timezone.utc)-timedelta(minutes=5))
    await repo.credit_payment(42, charge_id="star-paid", stars=136, tokens=23, payload="tokens:23")
    assert await repo.starter_checkout_reason(42) == "pay.starter_used"
    tx = Transaction(id="test-tx", order_id=str(order.id), status="Paid", kind="Payment",
                     amount_minor=19900, currency="RUB")
    got = await orders.settle(await repo.get_wata_order(order.id), [tx])
    assert got.credited and (await repo.get_user(42)).balance == 46
    assert not (await orders.settle(await repo.get_wata_order(order.id), [tx])).credited


async def test_admin_never_gets_first_purchase_discount(db):
    await make_user(is_admin=True)
    assert await repo.starter_checkout_reason(42) == "pay.starter_used"


async def test_provider_precheckout_starter_revalidates(monkeypatch):
    lookup = AsyncMock(return_value=SimpleNamespace(is_blocked=False, lang="ru"))
    monkeypatch.setattr(repo, "get_user", lookup)
    reason = AsyncMock(return_value="pay.starter_used")
    monkeypatch.setattr(repo, "starter_checkout_reason", reason)
    query = SimpleNamespace(id="star-query", from_user=SimpleNamespace(id=42),
                            invoice_payload="tokens:23", currency="XTR", total_amount=136, answer=AsyncMock())
    await payments.on_pre_checkout(query)
    reason.assert_awaited_once_with(42, checkout_id="star-query", reserve=True)
    assert query.answer.await_args.kwargs["ok"] is False
    reason.return_value = None
    query.answer.reset_mock()
    await payments.on_pre_checkout(query)
    query.answer.assert_awaited_once_with(ok=True)
    reason.reset_mock()
    query.answer.reset_mock()
    query.total_amount = 1
    await payments.on_pre_checkout(query)
    reason.assert_not_awaited()
    assert query.answer.await_args.kwargs["ok"] is False
