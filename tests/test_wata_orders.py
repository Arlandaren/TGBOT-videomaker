"""Заказы WATA на настоящем Postgres: подтверждение оплаты и ровно одно зачисление.

Деньги приходят ТОЛЬКО по транзакции `Paid` из API WATA с номером нашего
заказа, и только если сумма и валюта совпали с заказом. Проход опроса может
повториться (рестарт бота посреди прохода), поэтому зачисление обязано быть
ровно одним при любом числе и порядке вызовов.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from src.db import repo
from src.payments import orders
from src.payments.wata import Transaction


@pytest.fixture
async def user(db):
    u = await repo.upsert_user(1001, username="t", first_name="Т", language_code="ru")
    async with repo.session() as s:  # без пробных токенов: считаем только зачисленное
        await s.execute(text("update users set balance = 0 where id = 1001"))
    return u


async def balance_of(uid: int = 1001) -> int:
    return (await repo.get_user(uid)).balance


async def new_order(link_id: str = "link-1", *, expires_in: timedelta = timedelta(hours=1), **over):
    args = dict(user_id=1001, tokens=240, rub=1099, amount_minor=109900)
    args.update(over)
    order = await repo.create_wata_order(**args)
    await repo.set_wata_link(order.id, link_id, datetime.now(timezone.utc) + expires_in)
    return await repo.get_wata_order(order.id)


def tx(order, status: str = "Paid", *, tid: str = "t-1", amount: int = 109900, currency: str = "RUB",
       kind: str = "Payment", error_code: str | None = None) -> Transaction:
    return Transaction(id=tid, order_id=str(order.id), status=status, kind=kind,
                       amount_minor=amount, currency=currency, error_code=error_code)


async def test_a_paid_order_credits_its_tokens_once(user):
    order = await new_order()
    got = await orders.settle(order, [tx(order)])
    assert got.credited is True and got.status == "paid" and got.final is True
    assert await balance_of() == 240
    again = await orders.settle(await repo.get_wata_order(order.id), [tx(order)])
    assert again.credited is False and again.status == "paid"
    # Устаревший снимок заказа (проход начался до зачисления) — тоже не второй раз.
    stale = await orders.settle(order, [tx(order)])
    assert stale.credited is False
    assert await balance_of() == 240, "второе зачисление за одну оплату"


async def test_two_passes_at_once_credit_once(user):
    order = await new_order()
    got = await asyncio.gather(orders.settle(order, [tx(order)]), orders.settle(order, [tx(order)]))
    assert sorted(g.credited for g in got) == [False, True]
    assert await balance_of() == 240


async def test_the_payment_is_recorded_with_its_rubles_and_transaction(user):
    order = await new_order()
    await orders.settle(order, [tx(order, tid="wata-tx-9")])
    [p] = await repo.user_payments(1001)
    assert (p.tokens, p.stars, p.rub) == (240, 0, 1099)
    assert p.telegram_charge_id == f"wata:{order.id}"
    assert p.payload == "wata:sbp:tokens:240"
    fresh = await repo.get_wata_order(order.id)
    assert (fresh.status, fresh.credited, fresh.transaction_id) == ("paid", True, "wata-tx-9")


async def test_a_paid_retry_after_a_decline_is_credited(user):
    """Банк отказал, человек нажал «Оплатить» ещё раз — у заказа две транзакции."""
    order = await new_order()
    got = await orders.settle(order, [tx(order, "Declined", tid="t-1"), tx(order, "Paid", tid="t-2")])
    assert got.credited is True and await balance_of() == 240


@pytest.mark.parametrize("status", ["Created", "Pending"])
async def test_an_unfinished_payment_credits_nothing(user, status):
    order = await new_order()
    got = await orders.settle(order, [tx(order, status)])
    assert got.credited is False and got.final is False and got.status == "pending"
    assert await balance_of() == 0


async def test_a_decline_with_a_live_link_is_not_final(user):
    """Ссылка жива — на странице WATA можно попробовать ещё раз."""
    order = await new_order()
    got = await orders.settle(order, [tx(order, "Declined")])
    assert (got.status, got.final, got.credited) == ("declined", False, False)


async def test_no_attempt_yet_changes_nothing(user):
    order = await new_order()
    got = await orders.settle(order, [])
    assert (got.status, got.final) == ("created", False)
    assert (await repo.get_wata_order(order.id)).status == "created"


async def test_an_expired_link_without_payment_ends_the_wait(user):
    order = await new_order(expires_in=-orders.EXPIRY_GRACE - timedelta(minutes=1))
    got = await orders.settle(order, [tx(order, "Declined")])
    assert (got.status, got.final, got.credited) == ("expired", True, False)
    # Только что истёкшая ссылка ещё ждёт: попытка последних секунд могла не
    # попасть в список.
    late = await new_order("link-2", expires_in=-timedelta(minutes=1))
    assert (await orders.settle(late, [])).status == "created"


async def test_a_pending_payment_outlives_the_link(user):
    """Банк думает дольше, чем живёт ссылка, — заказ ждёт, а не закрывается."""
    order = await new_order(expires_in=-timedelta(hours=2))
    got = await orders.settle(order, [tx(order, "Pending")])
    assert (got.status, got.final) == ("pending", False)


async def test_a_late_payment_of_an_expired_order_is_still_credited(user):
    order = await new_order(expires_in=-timedelta(hours=2))
    await orders.settle(order, [])
    assert (await repo.get_wata_order(order.id)).status == "expired"
    got = await orders.settle(await repo.get_wata_order(order.id), [tx(order)])
    assert got.credited is True and await balance_of() == 240


@pytest.mark.parametrize("over", [{"amount": 100}, {"currency": "USD"}])
async def test_a_payment_for_another_amount_credits_nothing(user, over):
    """Оплачено не то, что заказано, — токены не выдаются, заказ на сверку."""
    order = await new_order()
    got = await orders.settle(order, [tx(order, **over)])
    assert got.credited is False and got.final is True
    assert (await repo.get_wata_order(order.id)).status == "mismatch"
    assert await balance_of() == 0


async def test_refunds_and_other_orders_are_not_payments(user):
    order = await new_order()
    other = await new_order("link-2")
    got = await orders.settle(order, [tx(other), tx(order, kind="Refund")])
    assert got.credited is False and await balance_of() == 0


async def test_a_stale_status_never_overwrites_a_credited_order(user):
    """Проход прочитал «pending», а соседний тем временем зачислил: запись
    первого не имеет права превратить зачисленный заказ обратно в незавершённый."""
    order = await new_order()
    await orders.settle(order, [tx(order)])
    await repo.set_wata_status(order.id, "pending")
    fresh = await repo.get_wata_order(order.id)
    assert (fresh.status, fresh.credited) == ("paid", True)


async def test_the_poll_sees_open_recent_orders_with_a_link(user):
    fresh = await new_order("link-a")
    done = await new_order("link-b")
    await orders.settle(done, [tx(done)])
    odd = await new_order("link-c")
    await orders.settle(odd, [tx(odd, amount=1)])
    expired = await new_order("link-d", expires_in=-timedelta(hours=2))
    await orders.settle(expired, [])
    old = await new_order("link-e")
    no_link = await repo.create_wata_order(user_id=1001, tokens=240, rub=1099, amount_minor=109900)
    assert no_link.link_id is None
    async with repo.session() as s:
        await s.execute(text("update wata_orders set created_at = now() - interval '5 hours' where id = :i"),
                        {"i": old.id})
    ids = {o.id for o in await repo.wata_orders_to_check(
        since=datetime.now(timezone.utc) - timedelta(hours=3))}
    # Истёкший остаётся: поздняя оплата должна дойти. Сверка — дело человека.
    assert ids == {fresh.id, expired.id}


async def test_orders_are_counted_per_user(user):
    for i in range(3):
        await new_order(f"link-{i}")
    since = datetime.now(timezone.utc) - timedelta(minutes=10)
    assert await repo.count_wata_orders(1001, since=since) == 3
    assert await repo.count_wata_orders(1002, since=since) == 0

async def test_each_declined_attempt_is_audited_once_even_when_order_stays_declined(user):
    from sqlalchemy import select
    from src.db.models import ActivityEvent
    order = await new_order()
    attempt = tx(order, "Declined", tid="declined-one", error_code="wata.payment.tra_2999")
    await orders.settle(order, [attempt])
    await orders.settle(await repo.get_wata_order(order.id), [attempt])
    second = tx(order, "Declined", tid="declined-two", error_code="wata.payment.tra_2002")
    await orders.settle(await repo.get_wata_order(order.id), [attempt, second])
    async with repo.session() as session:
        codes = (await session.execute(select(ActivityEvent.error_code).where(
            ActivityEvent.reference_id == order.id, ActivityEvent.action == "wata_decline"))).scalars().all()
    assert sorted(codes) == ["wata.payment.tra_2002", "wata.payment.tra_2999"]
    assert await balance_of() == 0
