"""Consent-first lifecycle marketing eligibility and durable delivery claims.

No sender or external request here. Both deployment and persisted scenario
switches must be on, and consent must be explicit. Failed/uncertain attempts
are never retried and count towards the recipient's frequency cap.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, String, and_, cast, delete, false, func, literal, or_, select, text, update
from sqlalchemy.orm import aliased
from sqlalchemy.dialects.postgresql import insert

from src.core.i18n import lang_of
from src.db import repo
from src.db.models import (
    Job, JobStatus, MarketingAttempt, MarketingControl, MarketingPreference, Payment, User,
)

ORDER = ("clean_trial", "trial_offer", "balance", "inactivity")
SCENARIOS = frozenset(ORDER)
TERMINAL_STATES = frozenset({"sent", "failed", "uncertain", "refused", "cancelled"})
COOLDOWN = timedelta(hours=72)
WEEKLY_WINDOW = timedelta(days=7)
CLAIM_WINDOW = timedelta(minutes=15)
ELIGIBILITY_WINDOW = timedelta(days=30)
ATTEMPT_RETENTION = timedelta(days=90)
CANDIDATE_LIMIT = 100


@dataclass(frozen=True, slots=True)
class Candidate:
    user_id: int
    scenario: str
    trigger_key: str
    lang: str
    balance: int | None = None
    job_id: UUID | None = None


def _utc(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("marketing time must be timezone aware")
    return now.astimezone(timezone.utc)


def _valid_scenarios(scenarios: set[str]) -> set[str]:
    values = set(scenarios)
    if not values <= SCENARIOS:
        raise ValueError("unknown marketing scenario")
    return values


def _enabled(control: MarketingControl | None) -> set[str]:
    return (set(control.enabled_scenarios) & SCENARIOS) if control is not None else set()


def _dispatch(cfg) -> bool:
    return getattr(cfg, "marketing_dispatch_allowed", False) is True


def _paid_package_available(cfg) -> bool:
    # Telegram Stars has a built-in invoice path; WATA needs its configured
    # credential. No promises about discounts or absent packages.
    return any(
        p.tokens > 0 and (p.stars > 0 or (p.rub > 0 and bool(getattr(cfg, "wata_token", ""))))
        for p in getattr(cfg, "token_packages", ())
    )


async def set_consent(user_id: int, enabled: bool, offset_minutes: int | None = None) -> MarketingPreference:
    """Explicit opt-in, with a chosen timezone. Off retains an existing offset."""
    if type(enabled) is not bool:
        raise ValueError("enabled must be boolean")
    if offset_minutes is not None and (type(offset_minutes) is not int or not -720 <= offset_minutes <= 840):
        raise ValueError("offset_minutes must be an integer from -720 to 840")
    async with repo.session() as s:
        if (await s.execute(select(User.id).where(User.id == user_id).with_for_update())).scalar_one_or_none() is None:
            raise ValueError("unknown marketing user")
        pref = await s.get(MarketingPreference, user_id)
        offset = offset_minutes if offset_minutes is not None else (pref.offset_minutes if pref else None)
        if enabled and offset is None:
            raise ValueError("opt-in requires an explicit timezone offset")
        if pref is None:
            pref = MarketingPreference(user_id=user_id, enabled=enabled, offset_minutes=offset,
                                       updated_at=datetime.now(timezone.utc))
            s.add(pref)
        else:
            pref.enabled, pref.offset_minutes = enabled, offset
            pref.updated_at = datetime.now(timezone.utc)
        await s.flush()
        return pref


async def get_consent(user_id: int) -> MarketingPreference | None:
    async with repo.session() as s:
        return await s.get(MarketingPreference, user_id)


async def get_enabled_scenarios() -> set[str]:
    async with repo.session() as s:
        return _enabled(await s.get(MarketingControl, 1))


async def set_enabled_scenarios(scenarios: set[str]) -> set[str]:
    values = _valid_scenarios(scenarios)
    now = datetime.now(timezone.utc)
    async with repo.session() as s:
        statement = insert(MarketingControl).values(id=1, enabled_scenarios=sorted(values), updated_at=now)
        await s.execute(statement.on_conflict_do_update(
            index_elements=[MarketingControl.id],
            set_={"enabled_scenarios": sorted(values), "updated_at": now},
        ))
    return values


def _retained_rules(job, cfg, now: datetime):
    days = cfg.storage_retention_days
    retention = min(days, 30) if days > 0 else 30
    return [
        job.kind == "video", job.status == JobStatus.DONE,
        job.result_key.is_not(None), job.result_key != "",
        job.files_purged_at.is_(None), job.finished_at.is_not(None),
        job.finished_at <= now, job.finished_at >= now - timedelta(days=retention),
    ]


def _candidate_query(cfg, now: datetime, scenario: str, *, include_attempted: bool = False):
    """Single SQL eligibility predicate reused by preview, claim and send."""
    local_hour = func.extract(
        "hour", func.timezone("UTC", literal(now, type_=DateTime(timezone=True)))
        + MarketingPreference.offset_minutes * text("interval '1 minute'")
    )
    # Integer epoch microseconds instead of a locale-specific timestamp.
    trigger = cast(cast(func.extract("epoch", User.last_seen_at) * 1_000_000, BigInteger), String)
    job_id = literal(None, type_=Job.id.type)
    delay = timedelta(hours=48) if scenario == "balance" else timedelta(days=7)
    q = select(User.id.label("user_id"), User.lang, User.language_code, User.balance, User.last_seen_at)
    rules = [
        MarketingPreference.enabled.is_(True), MarketingPreference.offset_minutes.is_not(None),
        User.is_blocked.is_(False), User.is_admin.is_(False), local_hour >= 10, local_hour < 20,
    ]
    if getattr(cfg, "admin_ids", None):
        rules.append(User.id.not_in(cfg.admin_ids))

    if scenario in ("clean_trial", "trial_offer"):
        # Matching actual confirmed positive-payment criterion used by
        # clean_export_unlocked, not merely a token grant.
        paid = select(Payment.id).where(
            Payment.user_id == User.id, Payment.tokens > 0,
            or_(Payment.stars > 0, Payment.rub > 0), Payment.created_at <= now,
        )
        q = q.select_from(User).join(Job, Job.user_id == User.id)
        trigger, job_id = cast(Job.id, String), Job.id
        rules.extend(_retained_rules(Job, cfg, now))
        # Identify latest matching result BEFORE excluding attempted triggers.
        # Never rotate to older jobs after reminding about the latest result.
        newer = aliased(Job)
        newer_q = select(newer.id).where(
            newer.user_id == User.id, *_retained_rules(newer, cfg, now),
            or_(newer.finished_at > Job.finished_at,
                and_(newer.finished_at == Job.finished_at, newer.id < Job.id)),
        )
        if scenario == "clean_trial":
            delay = timedelta(hours=24)
            # A positive payment AFTER this result allows clean retrieval.
            rules.append(paid.where(Payment.created_at > Job.finished_at).correlate(User, Job).exists())
            newer_q = newer_q.where(
                paid.where(Payment.created_at > newer.finished_at).correlate(User, newer).exists()
            )
        else:
            delay = timedelta(hours=12)
            rules.append(~paid.correlate(User).exists())
            if not _paid_package_available(cfg):
                rules.append(false())
        rules.append(~newer_q.correlate(User, Job).exists())
    elif scenario == "balance":
        if getattr(cfg, "free_videos", False) or cfg.tokens_per_video <= 0:
            rules.append(false())
        rules.append(User.balance >= cfg.tokens_per_video)
    elif scenario != "inactivity":
        raise ValueError("unknown marketing scenario")

    rules.extend([User.last_seen_at <= now - delay, User.last_seen_at >= now - ELIGIBILITY_WINDOW])
    if not include_attempted:
        weekly_count = select(func.count()).select_from(MarketingAttempt).where(
            MarketingAttempt.user_id == User.id, MarketingAttempt.attempted_at > now - WEEKLY_WINDOW,
        ).correlate(User).scalar_subquery()
        rules.extend([
            weekly_count < 2,
            ~select(MarketingAttempt.user_id).where(
                MarketingAttempt.user_id == User.id, MarketingAttempt.attempted_at > now - COOLDOWN,
            ).correlate(User).exists(),
            ~select(MarketingAttempt.user_id).where(
                MarketingAttempt.user_id == User.id, MarketingAttempt.scenario == scenario,
                MarketingAttempt.trigger_key == trigger,
            ).correlate(User, Job).exists(),
        ])

    return q.add_columns(trigger.label("trigger_key"), job_id.label("job_id")).join(
        MarketingPreference, MarketingPreference.user_id == User.id
    ).where(*rules)


def _result(row, scenario: str) -> Candidate:
    return Candidate(
        user_id=row.user_id, scenario=scenario, trigger_key=row.trigger_key,
        lang=lang_of(row), balance=row.balance if scenario == "balance" else None,
        job_id=row.job_id if scenario in ("clean_trial", "trial_offer") else None,
    )


async def eligible_candidates(cfg, *, now: datetime, scenarios: set[str], limit: int = 20) -> list[Candidate]:
    """Provisional candidates only; claim and recheck are required to send."""
    now = _utc(now)
    scenarios = _valid_scenarios(scenarios)
    if not _dispatch(cfg) or limit <= 0:
        return []
    limit = min(limit, CANDIDATE_LIMIT)
    async with repo.session() as s:
        allowed = scenarios & _enabled(await s.get(MarketingControl, 1))
        result, seen = [], set()
        for scenario in ORDER:
            if scenario not in allowed or len(result) >= limit:
                continue
            q = _candidate_query(cfg, now, scenario)
            if seen:
                q = q.where(User.id.not_in(seen))
            if scenario in ("clean_trial", "trial_offer"):
                q = q.distinct(User.id).order_by(User.id, Job.finished_at.desc(), Job.id)
            sub = q.subquery()
            rows = (await s.execute(
                select(sub).order_by(sub.c.last_seen_at, sub.c.user_id).limit(limit - len(result))
            )).all()
            for row in rows:
                result.append(_result(row, scenario))
                seen.add(row.user_id)
        return result


async def preview_counts(cfg, *, now: datetime, scenarios: set[str], limit: int | None = None) -> dict[str, int]:
    """Distinct eligible opt-in counts, even while dispatch is disabled."""
    now = _utc(now)
    scenarios = _valid_scenarios(scenarios)
    async with repo.session() as s:
        counts = {}
        for scenario in ORDER:
            if scenario in scenarios:
                sub = _candidate_query(cfg, now, scenario).subquery()
                count = (await s.execute(select(func.count(func.distinct(sub.c.user_id))))).scalar_one()
                counts[scenario] = min(int(count), max(0, limit)) if limit is not None else int(count)
        return counts


async def _allowed(s, candidate: Candidate, cfg, *, now: datetime, locked: bool = False,
                   include_attempted: bool = False) -> bool:
    if not _dispatch(cfg) or candidate.scenario not in SCENARIOS:
        return False
    ctl_query = select(MarketingControl).where(MarketingControl.id == 1)
    if locked:
        ctl_query = ctl_query.with_for_update()
    control = (await s.execute(ctl_query)).scalar_one_or_none()
    if candidate.scenario not in _enabled(control):
        return False
    if locked:
        # Serialize per-user claims and consent changes; query fresh AFTER lock.
        row = (await s.execute(select(User.id).where(User.id == candidate.user_id)
                               .with_for_update())).scalar_one_or_none()
        if row is None:
            return False
    q = _candidate_query(cfg, now, candidate.scenario, include_attempted=include_attempted).where(
        User.id == candidate.user_id,
    ).subquery()
    row = (await s.execute(select(q).where(q.c.trigger_key == candidate.trigger_key))).one_or_none()
    # Reject stale balance, job, language, or last_seen snapshots.
    return row is not None and _result(row, candidate.scenario) == candidate


async def claim(candidate: Candidate, cfg, now: datetime) -> bool:
    """Atomic claim before an external side effect."""
    now = _utc(now)
    async with repo.session() as s:
        if not await _allowed(s, candidate, cfg, now=now, locked=True):
            return False
        statement = insert(MarketingAttempt).values(
            user_id=candidate.user_id, scenario=candidate.scenario, trigger_key=candidate.trigger_key,
            state="claimed", attempted_at=now,
        ).on_conflict_do_nothing().returning(MarketingAttempt.user_id)
        return (await s.execute(statement)).scalar_one_or_none() is not None


async def still_eligible(candidate: Candidate, cfg, now: datetime) -> bool:
    """Recheck immediately before send; expired/crashed claims cannot send."""
    now = _utc(now)
    async with repo.session() as s:
        attempt = await s.get(MarketingAttempt, (candidate.user_id, candidate.scenario, candidate.trigger_key))
        if attempt is None or attempt.state != "claimed" or not now - CLAIM_WINDOW <= attempt.attempted_at <= now:
            return False
        return await _allowed(s, candidate, cfg, now=now, include_attempted=True)


async def finish(candidate: Candidate, state: str, now: datetime) -> bool:
    """Close a claim; failure/unknown/blocked delivery likewise counts."""
    now = _utc(now)
    if state not in TERMINAL_STATES:
        raise ValueError("unknown marketing attempt state")
    async with repo.session() as s:
        if state == "refused":
            await s.execute(select(User.id).where(User.id == candidate.user_id).with_for_update())
        done = await s.execute(
            update(MarketingAttempt).where(
                MarketingAttempt.user_id == candidate.user_id,
                MarketingAttempt.scenario == candidate.scenario,
                MarketingAttempt.trigger_key == candidate.trigger_key,
                MarketingAttempt.state == "claimed",
            ).values(state=state, finished_at=now).returning(MarketingAttempt.user_id)
        )
        if done.scalar_one_or_none() is None:
            return False
        if state == "refused":
            # Explicit refusal ends optional marketing, not service access.
            await s.execute(update(MarketingPreference).where(
                MarketingPreference.user_id == candidate.user_id,
            ).values(enabled=False, updated_at=now))
        return True



async def purge_expired_attempts(now: datetime) -> int:
    """Bound attempt metadata retention. Triggers expire well before this horizon."""
    cutoff = _utc(now) - ATTEMPT_RETENTION
    async with repo.session() as s:
        result = await s.execute(delete(MarketingAttempt).where(MarketingAttempt.attempted_at < cutoff))
        return int(result.rowcount or 0)
