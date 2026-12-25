"""Подтверждение оплаты заказа WATA и зачисление токенов — ровно один раз.

Статусы заказов двигает фоновый опрос в боте (`webapp.server.wata_poll_once`):
он берёт ОДИН список транзакций WATA на все открытые заказы и отдаёт сюда
каждый заказ вместе с этим списком. Проход может повториться или совпасть с
соседним (рестарт бота посреди прохода), поэтому опора — уникальный
`payments.telegram_charge_id = "wata:<id заказа>"` в `repo.credit_payment`:
выигрывает ровно одна вставка, второй вызов получает False и не зачисляет.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from src.db import audit, repo
from src.payments.wata import Transaction

log = logging.getLogger(__name__)

PAID = "paid"
PENDING = "pending"  # человек нажал «Оплатить», банк ещё не ответил
DECLINED = "declined"  # попытка не прошла, но ссылка жива — можно ещё раз
EXPIRED = "expired"  # ссылка истекла, а оплаты так и не было
MISMATCH = "mismatch"  # оплачено не то, что заказано
# Ссылка истекла, но транзакция, начатая в её последние секунды, могла ещё не
# попасть в список: столько ждём, прежде чем сказать человеку «не оплачено».
EXPIRY_GRACE = timedelta(minutes=10)
# Конец ожидания в приложении. `expired` — конец лишь «на сейчас»: заказ
# остаётся в фоновом опросе, и поздняя оплата всё равно приходит токенами.
FINAL = (PAID, MISMATCH, EXPIRED)


@dataclass(frozen=True)
class Settled:
    status: str
    credited: bool  # зачислено ИМЕННО этим вызовом
    final: bool
    tokens: int = 0
    user_id: int = 0


def is_final(order: Any) -> bool:
    return bool(order.credited) or order.status in FINAL


async def settle(order: Any, transactions: Sequence[Transaction], *,
                 now: datetime | None = None) -> Settled:
    """Заказ и транзакции терминала → новый статус заказа; оплачен — зачислить."""
    def done(status: str, credited: bool = False) -> Settled:
        return Settled(status, credited, status in FINAL, order.tokens, order.user_id)

    if order.credited or order.status in repo.WATA_CLOSED:
        return done(order.status)
    mine = [t for t in transactions if t.order_id == str(order.id) and t.kind == "Payment"]
    # One durable operational event per rejected attempt, even if the order
    # remains declined across polls or the user retries the same live link.
    # Neither payment processing nor the number of WATA requests changes.
    for tx in mine:
        if tx.status == "Declined":
            digest = hashlib.sha256(tx.id.encode("utf-8")).hexdigest()
            await audit.record(user_id=order.user_id, source="payment", action="wata_decline",
                               outcome="rejected", reference_id=order.id,
                               error_code=tx.error_code or "declined",
                               event_key=f"wata:decline:{order.id}:{digest}")
    paid = [t for t in mine if t.status == "Paid"]
    if paid:
        tx = paid[0]
        if len(paid) > 1:
            # Ссылка одноразовая — второй оплаты быть не должно. Зачисляется
            # одна, остальное — возврат руками.
            log.error("wata: заказ %s оплачен %d раза: %s — лишнее вернуть", order.id, len(paid),
                      ", ".join(t.id for t in paid))
        if tx.amount_minor != order.amount_minor or tx.currency != "RUB":
            # Оплачено не то, что заказано. Токены не выдаём: это либо подмена
            # суммы, либо ошибка, которую должен разобрать человек.
            log.error("wata: заказ %s оплачен на %s %s вместо %s RUB (транзакция %s) — на сверку",
                      order.id, tx.amount_minor, tx.currency, order.amount_minor, tx.id)
            await repo.set_wata_status(order.id, MISMATCH, transaction_id=tx.id)
            return done(MISMATCH)
        credited = await repo.credit_payment(
            order.user_id,
            charge_id=f"wata:{order.id}",
            stars=0,
            tokens=order.tokens,
            rub=order.rub,
            payload=f"wata:sbp:tokens:{order.tokens}",
        )
        await repo.set_wata_status(order.id, PAID, credited=True, transaction_id=tx.id)
        if credited:
            log.info("wata: заказ %s оплачен — +%d токенов пользователю %s",
                     order.id, order.tokens, order.user_id)
        return done(PAID, credited)

    now = now or datetime.now(timezone.utc)
    if any(t.status in ("Created", "Pending") for t in mine):
        status = PENDING
    elif order.expires_at is not None and now > order.expires_at + EXPIRY_GRACE:
        status = EXPIRED
    elif mine:
        status = DECLINED
    else:
        status = order.status
    if status != order.status:
        await repo.set_wata_status(order.id, status)
    return done(status)
