"""Приглашения: код в ссылке, правила привязки и бонус с оплаты.

Привязка и бонус — на настоящем Postgres, как и остальные денежные пути
(`test_money.py`): бонус — это ролики на балансе, а держится он на условиях
UPDATE и на транзакции оплаты, которых двойником не изобразить.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text, update

from src.bot.handlers.payments import share_text
from src.core.referral import code_of, parse_code
from src.db import repo
from src.db.models import User

# ------------------------------------------------------------------ код


@pytest.mark.parametrize("user_id", [1, 35, 36, 777000, 5_123_456_789, 2**62])
def test_a_code_reads_back_as_the_same_user(user_id: int):
    code = code_of(user_id)
    assert code.startswith("r") and len(code) <= 14
    assert parse_code(code) == user_id
    assert parse_code(code.upper()) == user_id, "Telegram не меняет регистр, но человек может"


@pytest.mark.parametrize("junk", [None, "", "r", "abc", "r-1", "r" + "z" * 14, "ref_12", " r ", "r0"])
def test_anything_that_is_not_a_code_is_ignored(junk):
    assert parse_code(junk) is None


def test_a_bonus_reads_like_a_person_wrote_it():
    assert share_text(50, "ru") == "0,5 токена"
    assert share_text(2400, "ru") == "24 токена"
    assert share_text(100, "ru") == "1 токен"
    assert share_text(500, "ru") == "5 токенов"
    assert share_text(10, "en") == "0.1 of a token"
    assert share_text(150, "en") == "1.5 tokens"


# ------------------------------------------------------------------ база


@pytest.fixture
async def people(db):
    """Пригласивший 1, друг 2, посторонний 3."""
    for uid in (1, 2, 3):
        await repo.upsert_user(uid, first_name=f"U{uid}", language_code="ru")


async def balance(uid: int) -> tuple[int, int]:
    u = await repo.get_user(uid)
    assert u is not None
    return u.balance, u.ref_credit


async def pay(uid: int, tokens: int, charge: str, percent: int = 10) -> bool:
    """Оплата пакета; суммы в тестах ниже — в токенах, бонус — в сотых токена."""
    return await repo.credit_payment(
        uid, charge_id=charge, stars=tokens * 3, tokens=tokens, payload=f"tokens:{tokens}",
        referral_percent=percent,
    )


async def test_a_friend_is_attached_once(people):
    assert await repo.attach_referrer(2, 1) is True
    assert await repo.attach_referrer(2, 3) is False, "приглашение переписали на другого"
    assert (await repo.get_user(2)).referrer_id == 1


async def test_nobody_invites_themselves(people):
    assert await repo.attach_referrer(1, 1) is False


async def test_two_accounts_cannot_invite_each_other(people):
    assert await repo.attach_referrer(2, 1) is True
    assert await repo.attach_referrer(1, 2) is False, "кольцо из двух аккаунтов"


async def test_a_code_of_a_stranger_who_never_came_attaches_nothing(people):
    assert await repo.attach_referrer(2, 999) is False


async def test_someone_who_already_paid_cannot_be_invited(people):
    await pay(2, 1, "early")
    assert await repo.attach_referrer(2, 1) is False


async def test_an_old_user_cannot_be_invited(people):
    """Был в боте до ссылки — значит, пришёл сам, даже если ещё ничего не купил."""
    async with repo.session() as s:
        await s.execute(update(User).where(User.id == 2).values(created_at=datetime.now(timezone.utc) - timedelta(days=3)))
    assert await repo.attach_referrer(2, 1) is False
    assert (await repo.get_user(2)).referrer_id is None


async def test_a_bonus_builds_up_in_hundredths_and_lands_as_whole_videos(people):
    await repo.attach_referrer(2, 1)
    await pay(2, 5, "a")  # 50 сотых
    assert await balance(1) == (0, 50)
    await pay(2, 5, "b")  # ещё 50 — целый ролик
    assert await balance(1) == (1, 0)
    await pay(2, 20, "c")  # 200 сотых — два ролика
    assert await balance(1) == (3, 0)
    assert await balance(2) == (30, 0), "сам покупатель получил не свой пакет"


async def test_a_repeated_payment_update_pays_no_second_bonus(people):
    await repo.attach_referrer(2, 1)
    assert await pay(2, 20, "same") is True
    assert await pay(2, 20, "same") is False
    assert await balance(1) == (2, 0)


async def test_payments_without_an_inviter_give_nobody_anything(people):
    await pay(2, 20, "solo")
    assert await balance(1) == (0, 0)
    assert await balance(3) == (0, 0)


async def test_two_friends_paying_at_once_lose_no_share(people):
    """Копилка считается одним UPDATE из старого значения: доли не теряются."""
    await repo.attach_referrer(2, 1)
    await repo.attach_referrer(3, 1)
    await asyncio.gather(*(pay(2 + i % 2, 5, f"x{i}") for i in range(6)))
    # 6 × 50 сотых = 3 ролика ровно
    assert await balance(1) == (3, 0)


async def test_stats_split_today_from_before(people):
    await repo.attach_referrer(2, 1)
    await repo.attach_referrer(3, 1)
    async with repo.session() as s:
        await s.execute(text("update users set referred_at = now() - interval '3 days' where id = 3"))
    await pay(2, 5, "today")
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    stats = await repo.referral_stats(1, since=since)
    assert stats == {
        "invited": 2, "invited_today": 1, "paid": 1, "paid_today": 1, "earned": 50, "earned_today": 50,
        "earned_kopecks": 0, "earned_kopecks_today": 0,
        "second_invited": 0, "second_paid": 0, "second_earned": 0, "second_earned_kopecks": 0,
    }
    friends = await repo.referral_friends(1)
    assert [f["name"] for f in friends] == ["U2", "U3"]
    assert friends[0]["paid"] and friends[0]["earned"] == 50
    assert not friends[1]["paid"]
    assert [f["name"] for f in await repo.referral_friends(1, since=since)] == ["U2"]


async def test_the_inviter_sees_the_bonus_in_their_history(people):
    await repo.attach_referrer(2, 1)
    await pay(2, 5, "h")
    assert [b[1:] for b in await repo.referral_bonuses(1)] == [(50, 1)]
    assert await repo.payment_bonuses("h") == [(1, 50, 0, 1)]
    assert await repo.user_payments(1) == []


# ------------------------------------------------------------------ партнёры


async def pay_rub(uid: int, tokens: int, rub: int, charge: str, percent: int = 30) -> bool:
    """Оплата рублями (WATA): звёзд нет, сумма в рублях — цена пакета."""
    return await repo.credit_payment(
        uid, charge_id=charge, stars=0, tokens=tokens, rub=rub,
        payload=f"wata:sbp:tokens:{tokens}", referral_percent=percent,
    )


async def test_becoming_a_partner_is_immediate_and_keeps_its_date(people):
    first = await repo.become_partner(1)
    assert first is not None
    assert await repo.become_partner(1) == first, "второе нажатие сдвинуло дату"
    assert (await repo.get_user(1)).partner_since == first
    assert await repo.become_partner(999) is None


async def test_a_partner_earns_money_from_the_price_not_tokens(people):
    """Просьба владельца 14.12.2026: партнёру — деньги вместо токенов, 30 %."""
    await repo.attach_referrer(2, 1)
    await repo.become_partner(1)
    await pay_rub(2, 240, 1099, "w1")
    assert await balance(1) == (0, 0), "партнёру пришли токены"
    assert await balance(2) == (240, 0)
    assert await repo.payment_bonuses("w1") == [(1, 0, 32970, 1)]  # 30 % от 1099 ₽ = 329,70 ₽
    stats = await repo.referral_stats(1, since=datetime.now(timezone.utc) - timedelta(hours=1))
    assert (stats["earned"], stats["earned_kopecks"], stats["earned_kopecks_today"]) == (0, 32970, 32970)
    assert (await repo.referral_friends(1))[0]["earned_kopecks"] == 32970
    assert await repo.referral_bonuses(1) == [], "деньги не попадают в историю токенов"


async def test_a_stars_payment_earns_the_partner_a_share_of_the_package_price(people):
    """У звёздной оплаты рублей нет — база та же, цена пакета из «Тарифов»."""
    await repo.attach_referrer(2, 1)
    await repo.become_partner(1)
    await repo.credit_payment(2, charge_id="s1", stars=749, tokens=240, payload="tokens:240",
                              referral_percent=30)
    assert await repo.payment_bonuses("s1") == [(1, 0, 38700, 1)]  # 30 % от 1290 ₽
    assert await balance(1) == (0, 0)


async def test_tokens_earned_before_the_partner_status_stay(people):
    await repo.attach_referrer(2, 1)
    await pay(2, 20, "before", percent=30)  # 600 сотых — 6 токенов
    await repo.become_partner(1)
    await pay_rub(2, 590, 2799, "after")
    assert await balance(1) == (6, 0)
    stats = await repo.referral_stats(1, since=datetime.now(timezone.utc) - timedelta(hours=1))
    assert (stats["earned"], stats["earned_kopecks"]) == (600, 83970)


# ------------------------------------------------------------------ второй круг


@pytest.fixture
async def chain(db):
    """Цепочка приглашений 1 → 2 → 3 → 4: 1 пригласил 2, 2 — 3, 3 — 4."""
    for uid in (1, 2, 3, 4):
        await repo.upsert_user(uid, first_name=f"U{uid}", language_code="ru")
    for friend, inviter in ((2, 1), (3, 2), (4, 3)):
        assert await repo.attach_referrer(friend, inviter)


async def pay30(uid: int, tokens: int, charge: str, *, rub: int = 0, second: int | None = 10) -> bool:
    """Оплата по нынешним условиям: 30 % пригласившему, 10 % тому, кто пригласил его."""
    return await repo.credit_payment(
        uid, charge_id=charge, stars=0 if rub else tokens * 3, tokens=tokens, rub=rub,
        payload=f"tokens:{tokens}", referral_percent=30, referral_second_percent=second,
    )


async def test_a_friend_of_a_friend_brings_the_second_circle_ten_percent(chain):
    """Просьба владельца 15.12.2026: я пригласил тебя — мне 30 %, ты пригласил
    друга — тебе 30 %, а мне с его оплат 10 %."""
    assert await pay30(3, 20, "c1")
    assert await balance(3) == (20, 0)
    assert await balance(2) == (6, 0), "пригласившему 30 % от 20 токенов"
    assert await balance(1) == (2, 0), "второму кругу 10 % от 20 токенов"
    assert await repo.payment_bonuses("c1") == [(2, 600, 0, 1), (1, 200, 0, 2)]
    assert await pay30(3, 20, "c1") is False
    assert (await balance(2), await balance(1)) == ((6, 0), (2, 0)), "повтор апдейта начислил второй раз"


async def test_the_chain_stops_after_the_second_circle(chain):
    await pay30(4, 20, "d1")
    assert await balance(3) == (6, 0)
    assert await balance(2) == (2, 0)
    assert await balance(1) == (0, 0), "третий круг что-то получил"
    assert [b[0] for b in await repo.payment_bonuses("d1")] == [3, 2]


async def test_a_partner_in_the_second_circle_earns_ten_percent_in_money(chain):
    await repo.become_partner(1)
    await pay30(3, 240, "w1", rub=1099)
    assert await balance(1) == (0, 0), "партнёру пришли токены"
    assert await balance(2) == (72, 0), "обычному пригласившему — токены, как раньше"
    assert await repo.payment_bonuses("w1") == [(2, 7200, 0, 1), (1, 0, 10990, 2)]  # 10 % от 1099 ₽


async def test_each_circle_is_paid_in_its_own_currency(chain):
    await repo.become_partner(2)
    await pay30(3, 240, "s1")  # звёзды: база партнёра — цена пакета, 1290 ₽
    assert await repo.payment_bonuses("s1") == [(2, 0, 38700, 1), (1, 2400, 0, 2)]
    assert await balance(2) == (0, 0)
    assert await balance(1) == (24, 0)
    await repo.become_partner(1)
    await pay30(3, 240, "s2")
    assert await repo.payment_bonuses("s2") == [(2, 0, 38700, 1), (1, 0, 12900, 2)]
    assert await balance(1) == (24, 0), "токены второго круга до партнёрства остались"


async def test_the_second_circle_is_in_the_stats_and_in_the_total(chain):
    assert not await repo.attach_referrer(4, 1), "уже приглашённого переписало на другого"
    await pay30(2, 20, "b1")  # первый круг для 1: 600 сотых
    await pay30(3, 5, "c1")  # второй круг для 1: 50 сотых
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    stats = await repo.referral_stats(1, since=since)
    assert (stats["invited"], stats["paid"]) == (1, 1), "друзья друзей попали в «Пришли»"
    assert (stats["second_invited"], stats["second_paid"], stats["second_earned"]) == (1, 1, 50)
    assert (stats["earned"], stats["earned_today"]) == (650, 650), "«Заработано» — с обоих кругов"
    assert [f["name"] for f in await repo.referral_friends(1)] == ["U2"], "в списке только свои приглашённые"
    history = await repo.referral_bonuses(1)
    assert sorted(b[1:] for b in history) == [(50, 2), (600, 1)]
    mid = await repo.referral_stats(2, since=since)
    assert (mid["invited"], mid["second_invited"], mid["earned"]) == (1, 1, 150)


async def test_the_second_circle_counts_money_for_a_partner(chain):
    await repo.become_partner(1)
    await pay30(3, 240, "w1", rub=1099)
    await pay30(2, 240, "w2", rub=1099)
    stats = await repo.referral_stats(1, since=datetime.now(timezone.utc) - timedelta(hours=1))
    assert (stats["earned_kopecks"], stats["second_earned_kopecks"]) == (32970 + 10990, 10990)
    assert stats["earned_kopecks_today"] == 43960


async def test_switching_the_second_circle_off_pays_only_the_inviter(chain):
    await pay30(3, 20, "off", second=0)
    assert (await balance(2), await balance(1)) == ((6, 0), (0, 0))
    assert await repo.payment_bonuses("off") == [(2, 600, 0, 1)]


async def test_switching_the_programme_off_pays_neither_circle(chain):
    await repo.credit_payment(3, charge_id="none", stars=60, tokens=20, payload="tokens:20",
                              referral_percent=0, referral_second_percent=10)
    assert (await balance(2), await balance(1)) == ((0, 0), (0, 0))
    assert await repo.payment_bonuses("none") == []


async def test_nobody_earns_from_their_own_payment_even_in_a_ring(chain):
    """Кольцо из двух `attach_referrer` не пускает, но если бы оно возникло
    (гонка двух привязок), своя оплата второму кругу ничего не даёт."""
    async with repo.session() as s:
        await s.execute(update(User).where(User.id == 1).values(referrer_id=2))
    await pay30(1, 20, "ring")
    assert await balance(2) == (6, 0)
    assert await balance(1) == (20, 0), "человек получил процент со своей же оплаты"
    assert await repo.payment_bonuses("ring") == [(2, 600, 0, 1)]


async def test_payments_around_a_ring_at_once_neither_hang_nor_lose_a_share(chain):
    """Три аккаунта по кругу (1 → 2 → 3 → 1) платят одновременно: каждая оплата
    трогает троих, и без общего порядка блокировок транзакции ждали бы друг
    друга по кругу, пока Postgres не убьёт одну из них вместе с оплатой."""
    async with repo.session() as s:
        await s.execute(update(User).where(User.id == 1).values(referrer_id=3))
    rounds = 8
    done = await asyncio.wait_for(
        asyncio.gather(*(pay30(uid, 10, f"r{uid}-{i}") for i in range(rounds) for uid in (1, 2, 3))),
        timeout=60,
    )
    assert all(done)
    # Каждый платит 10 × 8 и получает 3 токена (30 %) и 1 токен (10 %) с оплат двух других.
    for uid in (1, 2, 3):
        assert await balance(uid) == (10 * rounds + 3 * rounds + 1 * rounds, 0), uid


async def test_payments_that_brought_the_second_circle_nothing_do_not_count_as_paid(chain):
    """Оплаты до второго круга (или пока он выключен) ему ничего не дали и задним
    числом не пересчитываются: строка «Друзья друзей» не пишет «1 оплатили · +0»."""
    await pay30(3, 20, "before", second=0)
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    stats = await repo.referral_stats(1, since=since)
    assert (stats["second_invited"], stats["second_paid"], stats["second_earned"]) == (1, 0, 0)
    await pay30(3, 20, "after")
    stats = await repo.referral_stats(1, since=since)
    assert (stats["second_invited"], stats["second_paid"], stats["second_earned"]) == (1, 1, 200)


async def test_the_summary_above_the_list_counts_every_friend_not_only_the_shown(db):
    """Список «Приглашённые» — последние 50, а сводка над ним — по всем за период:
    у блогера с 60 друзьями она не пишет «50 пришли»."""
    await repo.upsert_user(1, first_name="Блогер", language_code="ru")
    for uid in range(100, 160):
        await repo.upsert_user(uid, first_name=f"F{uid}", language_code="ru")
        assert await repo.attach_referrer(uid, 1)
    for uid in range(100, 145):
        await pay(uid, 10, f"p{uid}", percent=30)
    async with repo.session() as s:
        await s.execute(text("update users set referred_at = now() - interval '40 days' where id < 110"))
    assert len(await repo.referral_friends(1)) == 50
    assert await repo.referral_summary(1) == {"came": 60, "paid": 45, "earned": 45 * 300, "earned_kopecks": 0}
    month = await repo.referral_summary(1, since=datetime.now(timezone.utc) - timedelta(days=30))
    assert (month["came"], month["paid"]) == (50, 35)
