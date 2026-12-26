"""Цифры для группы уведомлений: сколько зарегистрировалось, оплатило, смонтировало.

Считается по тем же таблицам, по которым идут сами уведомления: `users`,
`payments`, `jobs`. Отдельных счётчиков нет — число за любой день всегда
сходится с тем, что лежит в базе.

Сутки московские: владелец смотрит «сегодня» и «вчера» по своим часам, а не по
UTC, где день кончается в три ночи.

Ролик здесь — готовая задача `kind == "video"` без `root_id`, то есть первый
монтаж присланного видео. Пересборки из редактора сцен считаются отдельно:
человек получил тот же ролик ещё раз, а не смонтировал новый.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.i18n import t
from src.db import repo
from src.db.models import Job, JobStatus, Payment, User

MSK = timezone(timedelta(hours=3))
FUNNEL_DAYS = 30
log = logging.getLogger(__name__)
# Команда в группе → раздел. `/stats` — всё сразу, остальные — один раздел подробно.
COMMANDS = {
    "stats": "Сводка: регистрации, оплаты, ролики",
    "regs": "Сколько зарегистрировалось",
    "pays": "Сколько оплатили",
    "videos": "Сколько роликов смонтировано",
}


@dataclass(frozen=True)
class Period:
    label: str
    since: datetime | None = None
    until: datetime | None = None


@dataclass(frozen=True)
class Regs:
    total: int = 0
    with_reel: int = 0  # из пришедших за период уже получили хотя бы один ролик
    invited: int = 0


@dataclass(frozen=True)
class Pays:
    count: int = 0
    payers: int = 0
    stars: int = 0
    rub: int = 0
    tokens: int = 0


@dataclass(frozen=True)
class Videos:
    done: int = 0
    makers: int = 0  # сколько разных людей получили ролик
    rebuilds: int = 0
    failed: int = 0


@dataclass(frozen=True)
class Row:
    period: Period
    regs: Regs
    pays: Pays
    videos: Videos


def periods(now: datetime) -> list[Period]:
    """«7 дней» и «30 дней» — календарные, вместе с сегодняшним."""
    today = now.astimezone(MSK).replace(hour=0, minute=0, second=0, microsecond=0)
    return [
        Period("Сегодня", today),
        Period("Вчера", today - timedelta(days=1), today),
        Period("7 дней", today - timedelta(days=6)),
        Period("30 дней", today - timedelta(days=29)),
        Period("Всё время"),
    ]


# ------------------------------------------------------------------ выборка


def _within(column, period: Period) -> list:
    conditions = []
    if period.since is not None:
        conditions.append(column >= period.since)
    if period.until is not None:
        conditions.append(column < period.until)
    return conditions


async def _regs(s: AsyncSession, period: Period) -> Regs:
    row = (await s.execute(
        select(
            func.count(User.id),
            func.count(User.id).filter(User.videos_done >= 1),
            func.count(User.id).filter(User.referrer_id.is_not(None)),
        ).where(*_within(User.created_at, period))
    )).one()
    return Regs(*(int(v) for v in row))


async def _pays(s: AsyncSession, period: Period) -> Pays:
    row = (await s.execute(
        select(
            func.count(Payment.id),
            func.count(func.distinct(Payment.user_id)),
            func.coalesce(func.sum(Payment.stars), 0),
            func.coalesce(func.sum(Payment.rub), 0),
            func.coalesce(func.sum(Payment.tokens), 0),
        ).where(*_within(Payment.created_at, period))
    )).one()
    return Pays(*(int(v) for v in row))


async def _videos(s: AsyncSession, period: Period) -> Videos:
    done = Job.status == JobStatus.DONE
    first = Job.root_id.is_(None)
    row = (await s.execute(
        select(
            func.count(Job.id).filter(done, first),
            func.count(func.distinct(Job.user_id)).filter(done, first),
            func.count(Job.id).filter(done, Job.root_id.is_not(None)),
            func.count(Job.id).filter(Job.status == JobStatus.FAILED),
        ).where(
            Job.kind == "video",
            # У задачи, упавшей до старта, времени конца может не быть.
            *_within(func.coalesce(Job.finished_at, Job.created_at), period),
        )
    )).one()
    return Videos(*(int(v) for v in row))


async def today_totals(now: datetime) -> Row:
    period = periods(now)[0]
    async with repo.session() as s:
        return Row(period, await _regs(s, period), await _pays(s, period), await _videos(s, period))


async def collect(now: datetime) -> list[Row]:
    async with repo.session() as s:
        return [
            Row(p, await _regs(s, p), await _pays(s, p), await _videos(s, p))
            for p in periods(now)
        ]


async def in_work(*, all_tasks: bool = False) -> tuple[int, int]:
    """Текущая очередь; групповые отчёты по умолчанию считают только ролики."""
    query = select(
        func.count(Job.id).filter(Job.status == JobStatus.RUNNING),
        func.count(Job.id).filter(Job.status == JobStatus.QUEUED),
    ).where(Job.status.in_((JobStatus.RUNNING, JobStatus.QUEUED)))
    if not all_tasks:
        query = query.where(Job.kind == "video")
    async with repo.session() as s:
        row = (await s.execute(query)).one()
    return int(row[0]), int(row[1])


# ------------------------------------------------------------------ тексты


def num(n: int) -> str:
    # Неразрывный пробел: «1 498 ⭐» не должно рваться на границе строки.
    return f"{n:,}".replace(",", " ")


def _head(title: str, now: datetime) -> str:
    return f"{title} · {now.astimezone(MSK):%d.%m %H:%M} МСК"


def money(pays: Pays) -> str:
    parts = []
    if pays.stars:
        parts.append(f"{num(pays.stars)} ⭐")
    if pays.rub:
        parts.append(f"{num(pays.rub)} ₽")
    return " · ".join(parts)


def summary_text(rows: list[Row], now: datetime, *, with_commands: bool = True) -> str:
    lines = [_head("📊 <b>Сводка</b>", now)]
    for row in rows:
        paid = f"💰 Оплат: {num(row.pays.count)}"
        if row.pays.count:
            paid += f" · {money(row.pays)}"
        lines += [
            "",
            f"<b>{row.period.label}</b>",
            f"🆕 Регистраций: {num(row.regs.total)}",
            paid,
            f"🎬 Роликов: {num(row.videos.done)}",
        ]
    if with_commands:
        lines += ["", "Подробнее: /regs · /pays · /videos"]
    return "\n".join(lines)


def regs_text(rows: list[Row], now: datetime) -> str:
    lines = [_head("🆕 <b>Регистрации</b>", now), ""]
    for row in rows:
        r = row.regs
        line = f"<b>{row.period.label}</b>: {num(r.total)}"
        if r.total:
            line += f" · с роликом {num(r.with_reel)} · по приглашению {num(r.invited)}"
        lines.append(line)
    lines += ["", "«С роликом» показывает, сколько новых пользователей уже получили хотя бы один ролик."]
    return "\n".join(lines)


def pays_text(rows: list[Row], now: datetime) -> str:
    lines = [_head("💰 <b>Оплаты</b>", now)]
    for row in rows:
        p = row.pays
        lines += ["", f"<b>{row.period.label}</b>: {num(p.count)}"]
        if p.count:
            lines[-1] += f" · платили {num(p.payers)} чел."
            lines.append(f"{money(p)} → {num(p.tokens)} токенов")
    return "\n".join(lines)


def videos_text(rows: list[Row], now: datetime, running: int, queued: int) -> str:
    lines = [
        _head("🎬 <b>Ролики</b>", now),
        "",
        f"Сейчас: монтируется {num(running)}, в очереди {num(queued)}",
        "",
    ]
    for row in rows:
        v = row.videos
        line = f"<b>{row.period.label}</b>: {num(v.done)}"
        if v.done:
            line += f" · у {num(v.makers)} чел."
        if v.rebuilds:
            line += f" · пересборок {num(v.rebuilds)}"
        if v.failed:
            line += f" · не вышло {num(v.failed)}"
        lines.append(line)
    lines += ["", "Повторная сборка того же ролика из редактора сцен не входит в число новых роликов."]
    return "\n".join(lines)


async def report(command: str, now: datetime | None = None, *, with_commands: bool = True) -> str:
    now = now or datetime.now(timezone.utc)
    rows = await collect(now)
    if command == "regs":
        return regs_text(rows, now)
    if command == "pays":
        return pays_text(rows, now)
    if command == "videos":
        return videos_text(rows, now, *await in_work())
    return summary_text(rows, now, with_commands=with_commands)


def _share(part: int, whole: int) -> str:
    return f"{round(100 * part / whole)}%" if whole else "–"


async def funnel_lines(lang: str) -> list[str]:
    """Воронка: кто получил ролик, кто вернулся, кто заплатил."""
    try:
        f = await repo.funnel_report(days=FUNNEL_DAYS)
    except Exception as e:  # noqa: BLE001 — остальная сводка доступна без воронки
        log.warning("воронка не посчиталась: %s", e)
        return []
    users = f["users"]
    return [
        t("stats.funnel_head", lang, days=FUNNEL_DAYS),
        t("stats.funnel_users", lang, n=users),
        t("stats.funnel_got", lang, n=f["got_reel"], share=_share(f["got_reel"], users)),
        t("stats.funnel_second", lang, n=f["second_reel"], share=_share(f["second_reel"], f["got_reel"])),
        t("stats.funnel_paid", lang, n=f["paid"], share=_share(f["paid"], f["got_reel"])),
        t("stats.funnel_again", lang, n=f["paid_again"], share=_share(f["paid_again"], f["paid"])),
        t("stats.funnel_stars", lang, n=f["stars"]),
    ]
