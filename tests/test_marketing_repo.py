"""Opt-in cohort and delivery-claim rules, with synthetic local PostgreSQL rows."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from src.db import marketing, repo
from src.db.models import Job, JobStatus, MarketingAttempt, Payment, User


NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


def cfg(**kw):
    return SimpleNamespace(**({
        "marketing_dispatch_allowed": True, "admin_ids": [], "tokens_per_video": 23,
        "storage_retention_days": 7, "token_packages": [SimpleNamespace(tokens=240, stars=879, rub=1290)],
    } | kw))


async def user(uid, *, seen=NOW - timedelta(days=8), balance=50, consent=True,
               offset=0, blocked=False, admin=False):
    async with repo.session() as s:
        s.add(User(id=uid, balance=balance, last_seen_at=seen, is_blocked=blocked,
                   is_admin=admin, language_code="en"))
    if consent:
        await marketing.set_consent(uid, True, offset)


async def render(uid, *, ago=2, purged=False, kind="video", status=JobStatus.DONE):
    import uuid
    job_id = uuid.uuid4()
    async with repo.session() as s:
        s.add(Job(id=job_id, user_id=uid, status=status, kind=kind,
                  result_key="synthetic/result.mp4", finished_at=NOW - timedelta(days=ago),
                  files_purged_at=NOW if purged else None))
    return job_id


async def payment(uid, *, ago=1, stars=123, rub=0, tokens=20):
    async with repo.session() as s:
        s.add(Payment(user_id=uid, telegram_charge_id=f"fixture-{uid}-{ago}-{stars}",
                      stars=stars, rub=rub, tokens=tokens, payload="synthetic",
                      created_at=NOW - timedelta(days=ago)))


async def candidates(scenarios, at=NOW, **kw):
    return await marketing.eligible_candidates(cfg(**kw), now=at, scenarios=set(scenarios))


@pytest.mark.asyncio
async def test_defaults_and_explicit_consent(db):
    await user(1, consent=False)
    assert await marketing.get_consent(1) is None
    assert await marketing.get_enabled_scenarios() == set()
    assert await candidates(["balance"]) == []
    with pytest.raises(ValueError):
        await marketing.set_consent(1, True)
    for bad in (-721, 841, True, 1.4, "60"):
        with pytest.raises(ValueError):
            await marketing.set_consent(1, True, bad)
    await marketing.set_consent(1, True, 60)
    assert (await marketing.get_consent(1)).enabled
    assert await marketing.preview_counts(cfg(), now=NOW, scenarios={"balance"}) == {"balance": 1}
    assert await candidates(["balance"]) == []
    await marketing.set_enabled_scenarios({"balance"})
    assert await candidates(["balance"], marketing_dispatch_allowed=False) == []
    assert [c.user_id for c in await candidates(["balance"])] == [1]
    await marketing.set_consent(1, False)
    assert await candidates(["balance"]) == []
    assert (await marketing.get_consent(1)).offset_minutes == 60


@pytest.mark.asyncio
async def test_balance_quiet_hours_and_actual_admin_exclusions(db):
    await marketing.set_enabled_scenarios({"balance", "inactivity"})
    for uid, args in {
        1: {"balance": 23}, 2: {"balance": 22}, 3: {"blocked": True}, 4: {"admin": True},
        5: {"offset": 480},  # 20:00, excluded
        6: {"offset": -121},  # 09:59, excluded
        7: {"offset": -120},  # 10:00, included
        8: {},  # configured admin, database not yet updated
        9: {"seen": NOW - timedelta(hours=47)},
    }.items():
        await user(uid, **args)
    rows = await candidates(["balance"], admin_ids=[8])
    assert {c.user_id for c in rows} == {1, 7}
    assert {c.balance for c in rows} == {23, 50}
    assert {c.lang for c in rows} == {"en"}
    assert {c.user_id for c in await candidates(["inactivity"], admin_ids=[8])} == {1, 2, 7}
    assert await marketing.preview_counts(cfg(admin_ids=[8]), now=NOW, scenarios={"balance"}) == {"balance": 2}


@pytest.mark.asyncio
async def test_retained_results_trial_offer_and_clean_entitlement(db):
    await marketing.set_enabled_scenarios({"trial_offer", "clean_trial"})
    for uid in range(1, 10):
        await user(uid, seen=NOW - timedelta(hours=25), balance=0)
    job = await render(1)
    await payment(1)
    unpaid = await render(2)
    await render(3, purged=True)
    await render(4, ago=8)  # expired
    await render(5, kind="cover")
    await render(6, status=JobStatus.FAILED)
    await render(7)
    await payment(7, ago=3)  # paid before the job, no clean reminder
    zero = await render(8)
    await payment(8, stars=0, tokens=23)  # gift/not a real payment
    await render(9)
    await payment(9, stars=23, tokens=0)  # not a qualifying credit
    rows = await candidates(["trial_offer", "clean_trial"])
    by_id = {c.user_id: c for c in rows}
    assert set(by_id) == {1, 2, 8, 9}
    assert (by_id[1].scenario, by_id[1].job_id) == ("clean_trial", job)
    assert (by_id[2].scenario, by_id[2].job_id) == ("trial_offer", unpaid)
    assert by_id[8].job_id == zero
    assert await candidates(["trial_offer"], token_packages=[]) == []
    counts = await marketing.preview_counts(cfg(), now=NOW, scenarios={"clean_trial", "trial_offer"})
    assert counts == {"clean_trial": 1, "trial_offer": 3}
    # New payment invalidates a stale unpaid offer before delivery.
    await payment(2)
    assert not await marketing.claim(by_id[2], cfg(), NOW)
    # Purge or lost entitlement also invalidates a provisional clean candidate.
    async with repo.session() as s:
        await s.execute(update(Job).where(Job.id == job).values(result_key=None))
    assert not await marketing.claim(by_id[1], cfg(), NOW)


@pytest.mark.asyncio
async def test_concurrent_claims_and_no_repeat_even_after_cooldown(db):
    await user(1)
    await marketing.set_enabled_scenarios({"balance", "inactivity"})
    a = (await candidates(["balance"]))[0]
    b = (await candidates(["inactivity"]))[0]
    outcomes = await asyncio.gather(marketing.claim(a, cfg(), NOW), marketing.claim(b, cfg(), NOW),
                                    marketing.claim(a, cfg(), NOW))
    assert sum(outcomes) == 1
    claimed = a if outcomes[0] or outcomes[2] else b
    assert await marketing.still_eligible(claimed, cfg(), NOW)
    assert await marketing.finish(claimed, "uncertain", NOW)
    assert not await marketing.finish(claimed, "sent", NOW)
    assert not await marketing.still_eligible(claimed, cfg(), NOW)
    assert not await marketing.claim(claimed, cfg(), NOW + timedelta(days=10))
    assert await candidates(["balance", "inactivity"], at=NOW+timedelta(hours=71)) == []
    async with repo.session() as s:
        record = await s.get(MarketingAttempt, (claimed.user_id, claimed.scenario, claimed.trigger_key))
        assert record.state == "uncertain"


@pytest.mark.asyncio
async def test_weekly_cap_even_after_three_days_and_new_trigger(db):
    await user(1)
    await marketing.set_enabled_scenarios({"balance"})
    for at in (NOW, NOW+timedelta(days=3)):
        async with repo.session() as s:
            await s.execute(update(User).where(User.id == 1).values(last_seen_at=at-timedelta(days=2)))
        a = (await candidates(["balance"], at=at))[0]
        assert await marketing.claim(a, cfg(), at)
        assert await marketing.finish(a, "failed", at)
    at = NOW + timedelta(days=6)
    async with repo.session() as s:
        await s.execute(update(User).where(User.id == 1).values(last_seen_at=at-timedelta(days=2)))
    assert await candidates(["balance"], at=at) == []
    assert len(await candidates(["balance"], at=NOW+timedelta(days=7))) == 1


@pytest.mark.asyncio
async def test_recheck_current_consent_control_balance_and_language(db):
    await user(1)
    await marketing.set_enabled_scenarios({"balance"})
    a = (await candidates(["balance"]))[0]
    async with repo.session() as s:
        await s.execute(update(User).where(User.id == 1).values(balance=23))
    assert not await marketing.claim(a, cfg(), NOW)
    a = (await candidates(["balance"]))[0]
    assert await marketing.claim(a, cfg(), NOW)
    assert await marketing.still_eligible(a, cfg(), NOW)
    await marketing.set_enabled_scenarios(set())
    assert not await marketing.still_eligible(a, cfg(), NOW)
    await marketing.set_enabled_scenarios({"balance"})
    await marketing.set_consent(1, False)
    assert not await marketing.still_eligible(a, cfg(), NOW)
    await marketing.set_consent(1, True, 0)
    assert not await marketing.still_eligible(a, cfg(), NOW+timedelta(minutes=16))
    assert not await marketing.still_eligible(a, cfg(marketing_dispatch_allowed=False), NOW)
    assert await marketing.finish(a, "cancelled", NOW)


@pytest.mark.asyncio
async def test_refused_terminal_state_opt_out_and_one_candidate_per_cohort(db):
    await user(1)
    await render(1)
    latest = await render(1, ago=1)
    await marketing.set_enabled_scenarios({"trial_offer", "balance", "inactivity"})
    rows = await candidates(["trial_offer", "balance", "inactivity"])
    assert len(rows) == 1 and rows[0].job_id == latest
    assert await marketing.claim(rows[0], cfg(), NOW)
    assert await marketing.finish(rows[0], "refused", NOW)
    assert not (await marketing.get_consent(1)).enabled
    assert await candidates(["trial_offer", "balance", "inactivity"], at=NOW+timedelta(days=4)) == []



@pytest.mark.asyncio
async def test_latest_job_only_and_ttl_even_without_storage_retention(db):
    await user(1, seen=NOW-timedelta(days=8))
    await render(1, ago=2)
    recent = await render(1, ago=1)
    await user(2)
    await render(2, ago=31)
    await user(3, seen=NOW-timedelta(days=31))
    await marketing.set_enabled_scenarios({"trial_offer", "balance", "inactivity"})
    rows = await candidates(["trial_offer"], storage_retention_days=0)
    assert [(c.user_id, c.job_id) for c in rows] == [(1, recent)]
    assert await marketing.claim(rows[0], cfg(storage_retention_days=0), NOW)
    assert await marketing.finish(rows[0], "sent", NOW)
    assert not await candidates(["trial_offer"], at=NOW+timedelta(days=3), storage_retention_days=0)
    assert not await candidates(["balance"], free_videos=True)
    assert 3 not in {c.user_id for c in await candidates(["inactivity"])}
    count = await marketing.purge_expired_attempts(NOW+timedelta(days=91))
    assert count == 1
