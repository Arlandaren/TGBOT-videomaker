"""Доступ к БД. Сессия на операцию, никаких долгоживущих сессий в воркере."""

from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator

from sqlalchemy import and_, cast, func, literal, or_, select, text, union_all, update
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import aliased

from src.core.config import Settings, STARTER_RUB, STARTER_TOKENS, settings as default_settings
from src.core.i18n import DEFAULT_LANG, LANGS, lang_of
from src.db.models import Base, Job, JobStatus, LLMCall, Payment, User, WataOrder
from src.db import audit
from src.llm.client import Usage

log = logging.getLogger(__name__)

_engine = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def init_engine(cfg: Settings | None = None):
    global _engine, _sessionmaker
    cfg = cfg or default_settings
    if _engine is None:
        _engine = create_async_engine(
            cfg.postgres_dsn,
            echo=False,
            pool_size=5,
            max_overflow=10,
            pool_pre_ping=True,
        )
        _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _engine


async def dispose_engine() -> None:
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _sessionmaker = None


@asynccontextmanager
async def session() -> AsyncIterator[AsyncSession]:
    if _sessionmaker is None:
        init_engine()
    assert _sessionmaker is not None
    async with _sessionmaker() as s:
        try:
            yield s
            await s.commit()
        except Exception:
            await s.rollback()
            raise


async def create_all() -> None:
    """Только для тестов и первого локального запуска. В проде — alembic."""
    engine = init_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


# ------------------------------------------------------------------ пользователи


def upsert_user_stmt(
    user_id: int,
    *,
    username: str | None,
    first_name: str | None,
    language_code: str | None,
    is_admin: bool,
    now: datetime,
    preset: str | None = None,
    trial: int | None = None,
):
    """INSERT … ON CONFLICT для пользователя. Вынесен, чтобы проверяться без БД.

    `trial` — пробные ролики (`Settings.trial_videos`). Как и тема, они стоят в
    values и НЕ стоят в `set_`: баланс кладётся один раз, при первой записи о
    человеке. В `set_` он обнулял бы или пополнял баланс на каждом сообщении.

    `preset` стоит в values и НЕ стоит в `set_`, и это два разных требования.

    В values — потому что иначе новый пользователь получал тему из умолчания
    колонки, а не из `DEFAULT_PRESET` (дефект №5): настройку меняли, а первый
    ролик человек всё равно видел в glass.

    Не в `set_` — потому что `set_` выполняется на КАЖДОМ сообщении существующего
    пользователя, и тема из конфига затирала бы тему, выбранную руками.
    """
    preset = preset or default_settings.default_preset
    trial = default_settings.trial_tokens if trial is None else trial
    return (
        pg_insert(User)
        .values(
            id=user_id,
            username=username,
            first_name=first_name,
            language_code=language_code,
            is_admin=is_admin,
            preset=preset,
            balance=max(0, int(trial)),
            created_at=now,
            last_seen_at=now,
        )
        .on_conflict_do_update(
            index_elements=[User.id],
            set_={
                "username": username,
                "first_name": first_name,
                "language_code": language_code,
                "is_admin": is_admin,
                "last_seen_at": now,
            },
        )
        .returning(User)
    )


async def upsert_user(
    user_id: int,
    *,
    username: str | None = None,
    first_name: str | None = None,
    language_code: str | None = None,
    is_admin: bool = False,
) -> User:
    async with session() as s:
        stmt = upsert_user_stmt(
            user_id,
            username=username,
            first_name=first_name,
            language_code=language_code,
            is_admin=is_admin,
            now=datetime.now(timezone.utc),
        )
        return (await s.execute(stmt)).scalar_one()


async def get_user(user_id: int) -> User | None:
    async with session() as s:
        return await s.get(User, user_id)


async def set_user_lang(user_id: int, lang: str) -> None:
    async with session() as s:
        await s.execute(update(User).where(User.id == user_id).values(lang=lang))


async def user_ids_with_menu_lang() -> list[tuple[int, str]]:
    """Свои кнопки меню есть у пользователей с английским интерфейсом,
    в том числе определённым автоматически; явный русский сбрасывает копию.
    Для остальных русских достаточно общей кнопки бота.
    """
    async with session() as s:
        q = select(User.id, User.lang, User.language_code).where(
            or_(User.lang.isnot(None), User.language_code.isnot(None))
        )
        result = []
        for row in (await s.execute(q)).all():
            lang = lang_of(row)
            if row.lang in LANGS or lang != DEFAULT_LANG:
                result.append((row.id, lang))
        return result


async def set_user_preset(user_id: int, preset: str) -> None:
    async with session() as s:
        await s.execute(update(User).where(User.id == user_id).values(preset=preset))


async def set_user_settings(user_id: int, **values: Any) -> None:
    """Запоминает выбор пользователя между роликами: цвет выделения, шрифт.

    Слияние делает БАЗА (`settings || :patch`), а не Python. Прочитать-слить-
    записать значило бы потерять запись, если два ролика ставятся одновременно:
    из приложения и из чата. Один UPDATE такой гонки не имеет.

    Тема сюда не кладётся — у неё своя колонка `users.preset` с историей.
    """
    if not values:
        return
    async with session() as s:
        await s.execute(
            update(User)
            .where(User.id == user_id)
            .values(settings=func.coalesce(User.settings, text("'{}'::jsonb")).op("||")(
                cast(values, JSONB)
            ))
        )


async def bump_videos_done(user_id: int) -> None:
    async with session() as s:
        await s.execute(
            update(User).where(User.id == user_id).values(videos_done=User.videos_done + 1)
        )


# ------------------------------------------------------------------ задачи


class InsufficientBalance(Exception):
    """На балансе нет ни одного ролика — задачу не создаём."""


class QueueFull(Exception):
    """Все места в очереди заняты — задачу не создаём и ничего не списываем."""


# Общий для всех входов ключ транзакционного замка PostgreSQL (REEL).
_JOB_CAPACITY_LOCK = 0x5245454C


async def create_job(
    user_id: int,
    *,
    source_file_id: str | None,
    source_key: str | None,
    source_size: int | None,
    preset: str,
    chat_id: int | None = None,
    options: dict[str, Any] | None = None,
    charge: bool = False,
    cost: int | None = None,
    kind: str = "video",
    root_id: uuid.UUID | str | None = None,
    version: int | None = 1,
    edl: dict[str, Any] | None = None,
    source_duration: float | None = None,
    music_key: str | None = None,
    queue_limit: int | None = None,
) -> Job:
    """Создаёт задачу. С `charge=True` — списывает ролик в ТОЙ ЖЕ транзакции.

    `cost` — цена не ролика, а версии из редактора или обложки; без него
    списывается цена ролика. `kind`, `root_id`, `version`, `edl` — для них же:
    версия и обложка ссылаются на исходную задачу и несут свой лист.

    Списание и задача — одна транзакция намеренно: по отдельности обрыв между
    ними оставлял бы либо списанный ролик без задачи, либо задачу без оплаты.
    Проверка баланса и списание — один UPDATE с условием, поэтому две
    одновременные загрузки не уведут баланс в минус.
    """
    cost = (default_settings.tokens_per_video if cost is None else max(0, cost)) if charge else 0
    async with session() as s:
        if queue_limit is not None:
            # Две одновременные отправки не должны занять одно и то же место.
            await s.execute(select(func.pg_advisory_xact_lock(_JOB_CAPACITY_LOCK, 1)))
            if await _active_jobs_count(s) >= queue_limit:
                raise QueueFull
        if version is None:
            # Номер версии считается в ТОЙ ЖЕ транзакции, что и вставка, под
            # замком строки исходной задачи: два «Собрать» разом (двойной тап,
            # два устройства) иначе получили бы один номер на двоих.
            root = uuid.UUID(str(root_id))
            await s.execute(select(Job.id).where(Job.id == root).with_for_update())
            last = (
                await s.execute(
                    select(func.max(Job.version)).where(
                        or_(Job.id == root, Job.root_id == root), Job.kind == "video"
                    )
                )
            ).scalar_one_or_none()
            version = int(last or 1) + 1
        if charge:
            left = (
                await s.execute(
                    update(User)
                    .where(User.id == user_id, User.balance >= cost)
                    .values(balance=User.balance - cost)
                    .returning(User.balance)
                )
            ).scalar_one_or_none()
            if left is None:
                raise InsufficientBalance(user_id)
        job = Job(
            user_id=user_id,
            source_file_id=source_file_id,
            source_key=source_key,
            source_size=source_size,
            preset=preset,
            chat_id=chat_id,
            status=JobStatus.QUEUED,
            options=options,
            charged=charge,
            cost=cost,
            kind=kind,
            root_id=uuid.UUID(str(root_id)) if root_id else None,
            version=version,
            edl=edl,
            source_duration=source_duration,
            music_key=music_key,
        )
        s.add(job)
        await s.flush()
        await s.refresh(job)
        await audit.job_event(s, job, "job_created", "accepted")
        return job


async def get_job(job_id: uuid.UUID | str) -> Job | None:
    async with session() as s:
        return await s.get(Job, uuid.UUID(str(job_id)))


async def update_job(job_id: uuid.UUID | str, **values: Any) -> None:
    async with session() as s:
        stmt = update(Job).where(Job.id == uuid.UUID(str(job_id))).values(**values)
        events = []
        if values.get("source_key"):
            events.append(("source_stored", "accepted"))
        if values.get("delivered"):
            events.append(("job_delivered", "done"))
        terminal = {
            JobStatus.DONE: ("job_done", "done"),
            JobStatus.FAILED: ("job_failed", "failed"),
            JobStatus.CANCELLED: ("job_cancelled", "cancelled"),
        }.get(values.get("status"))
        if terminal:
            events.append(terminal)
        if not events:
            await s.execute(stmt)
            return
        job = (await s.execute(stmt.returning(Job))).scalar_one_or_none()
        if job is not None:
            for action, outcome in events:
                await audit.job_event(s, job, action, outcome)


async def mark_running(job_id: uuid.UUID | str, *, resume: bool = False) -> bool:
    """Берёт задачу в работу. False — её там быть не должно.

    Переход разрешён только из очереди. arq возвращает задачу в очередь, если
    воркер умер, не доработав: ключ `in-progress` живёт `job_timeout`, а после
    него задача снова на виду. Если сторож её к тому времени освободил и вернул
    ролик на баланс, второй прогон отдал бы видео бесплатно. Условие в WHERE —
    единственное место, где это можно отсечь без гонки.

    `resume` — повтор arq после отмены (выкладка перезапустила воркер): прошлая
    попытка оставила задачу RUNNING, и подхватить её можно оттуда же. FAILED и
    DONE не подхватываются и так.
    """
    allowed = [JobStatus.QUEUED, JobStatus.RUNNING] if resume else [JobStatus.QUEUED]
    async with session() as s:
        got = (
            await s.execute(
                update(Job)
                .where(Job.id == uuid.UUID(str(job_id)), Job.status.in_(allowed))
                .values(
                    status=JobStatus.RUNNING,
                    started_at=datetime.now(timezone.utc),
                    progress=0.0,
                )
                .returning(Job)
            )
        ).scalar_one_or_none()
        if got is not None:
            await audit.job_event(s, got, "job_running", "started")
        return got is not None


async def mark_failed(job_id: uuid.UUID | str, error: str, *, code: str = "failed") -> None:
    await update_job(
        job_id,
        status=JobStatus.FAILED,
        error=error[:4000],
        error_code=code[:32],
        finished_at=datetime.now(timezone.utc),
    )


async def fail_if_still(
    job_id: uuid.UUID | str, error: str, *, code: str = "failed", expect: JobStatus,
    refund: bool = False,
) -> bool:
    """Помечает задачу упавшей, но только если её статус всё ещё `expect`.

    Нужно сторожу (`worker.tasks.reap_stuck_jobs`): между выборкой кандидатов и
    приговором задача успевает доделаться — пульс как раз и снимается в конце
    прогона. Без условия в WHERE сторож переписал бы DONE на FAILED и вернул
    ролик на баланс за видео, которое пользователь уже получил.

    Обратную сторону гонки (сторож успел раньше воркера) закрывает
    `finish_if_running`: итог пишется с тем же условием, так что из двоих
    успевает ровно один. При `refund=True` статус и возврат пишутся вместе.
    """
    async with session() as s:
        got = (
            await s.execute(
                update(Job)
                .where(Job.id == uuid.UUID(str(job_id)), Job.status == expect)
                .values(
                    status=JobStatus.FAILED,
                    error=error[:4000],
                    error_code=code[:32],
                    finished_at=datetime.now(timezone.utc),
                )
                .returning(Job)
            )
        ).scalar_one_or_none()
        if got is None:
            return False
        await audit.job_event(s, got, "job_failed", "failed")
        if refund:
            await _refund_job(s, got.id)
        return True


async def finish_if_running(job_id: uuid.UUID | str, **values: Any) -> bool:
    """Записывает готовый ролик, но только если задача всё ещё в работе.

    False — задачу уже сняли: сторож не дождался пульса, вернул ролик на
    баланс, и пользователю сказано, что монтаж не получился. Писать DONE поверх
    такого приговора значило бы отдать видео вдобавок к возврату. Раньше это
    была гонка на доли секунды, со вторым воркером на другом сервере — минуты:
    связь между серверами пропадает, пульс не доходит, а монтаж идёт.

    Вызов можно повторять: воркер зовёт его снова, когда не дождался ответа
    (связь оборвалась уже после записи). Тогда строки RUNNING нет, но в базе
    лежит наш же итог — это тоже «записано».
    """
    jid = uuid.UUID(str(job_id))
    async with session() as s:
        got = (
            await s.execute(
                update(Job)
                .where(Job.id == jid, Job.status == JobStatus.RUNNING)
                .values(
                    status=JobStatus.DONE,
                    progress=1.0,
                    finished_at=datetime.now(timezone.utc),
                    **values,
                )
                .returning(Job)
            )
        ).scalar_one_or_none()
        if got is not None:
            await audit.job_event(s, got, "job_done", "done")
            return True
        now = (
            await s.execute(select(Job.status, Job.result_key).where(Job.id == jid))
        ).one_or_none()
        return (
            now is not None
            and now[0] == JobStatus.DONE
            and values.get("result_key") is not None
            and now[1] == values.get("result_key")
        )


async def mark_done(job_id: uuid.UUID | str, **values: Any) -> None:
    await update_job(
        job_id,
        status=JobStatus.DONE,
        progress=1.0,
        finished_at=datetime.now(timezone.utc),
        **values,
    )


async def _active_jobs_count(s: AsyncSession, user_id: int | None = None) -> int:
    q = select(func.count(Job.id)).where(Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]))
    if user_id is not None:
        q = q.where(Job.user_id == user_id)
    return int((await s.execute(q)).scalar_one())


async def active_jobs_count(user_id: int | None = None) -> int:
    async with session() as s:
        return await _active_jobs_count(s, user_id)


async def jobs_in_flight() -> list[Job]:
    """Задачи, за которыми кто-то ждёт ответа.

    Нужны при старте бота: наблюдатели живут в памяти процесса, и после
    рестарта пользователь иначе никогда не дождётся своего ролика.

    Сюда же попадают УЖЕ ГОТОВЫЕ, но не отданные. Если монтаж доделался, пока
    бот лежал, задача больше не «в работе» — и без этой ветки файл так и
    остался бы лежать в хранилище. Проверено на живом ролике.
    """
    async with session() as s:
        q = (
            select(Job)
            .where(
                Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.DONE]),
                Job.delivered.is_(False),
                Job.chat_id.isnot(None),
                Job.status_message_id.isnot(None),
            )
            .order_by(Job.created_at)
        )
        return list((await s.execute(q)).scalars())


async def ready_queued_job_ids(queued_since: datetime) -> list[uuid.UUID]:
    """Задачи с сохранёнными входными данными, которые ещё можно взять в работу."""
    async with session() as s:
        q = (
            select(Job.id)
            .where(
                Job.status == JobStatus.QUEUED,
                Job.created_at >= queued_since,
                Job.files_purged_at.is_(None),
                or_(
                    Job.source_key != "",
                    # Версия берёт видео у исходной задачи, а сама хранит EDL.
                    and_(Job.root_id.is_not(None), func.jsonb_typeof(Job.edl) == "object"),
                    # Обложке достаточно данных заказа, в том числе без ролика.
                    and_(Job.kind == "cover", or_(
                        Job.root_id.is_not(None), func.jsonb_typeof(Job.options["cover"]) == "object",
                    )),
                ),
            )
            .order_by(Job.created_at, Job.id)
        )
        return list(await s.scalars(q))


async def jobs_to_reap(running_before: datetime, queued_before: datetime) -> list[Job]:
    """Задачи, за которыми, судя по времени, уже некому следить.

    Две разные беды одним запросом, потому что и лечатся они одинаково:

    * RUNNING с давним `started_at` — воркер взял задачу и не отчитался. Жив он
      или нет, по базе не видно: это решает пульс в Redis, и отсечка здесь
      только отбирает кандидатов, которым пульс вообще пора было поставить.
    * QUEUED с давним `created_at` — задачу никто не взял. Пульса у неё нет и
      быть не может, поэтому отсечка здесь — единственная проверка, и она
      длинная: за ней не авария, а честный простой в очереди.
    """
    async with session() as s:
        q = (
            select(Job)
            .where(
                or_(
                    and_(
                        Job.status == JobStatus.RUNNING,
                        func.coalesce(Job.started_at, Job.created_at) < running_before,
                    ),
                    and_(Job.status == JobStatus.QUEUED, Job.created_at < queued_before),
                )
            )
            .order_by(Job.created_at)
        )
        return list((await s.execute(q)).scalars())


async def mark_delivered(job_id: uuid.UUID | str) -> None:
    """Ролик ушёл пользователю — второй раз слать не нужно."""
    await update_job(job_id, delivered=True)


async def refund_job(job_id: uuid.UUID | str) -> bool:
    """Возвращает списанные за задачу токены (`Job.cost`). Ровно один раз; без списания — ничего.

    Флаг снимается и баланс растёт в одной транзакции: повторный вызов (воркер
    упал и задачу разбирают снова) находит `charged = false` и ничего не делает.
    """
    async with session() as s:
        return await _refund_job(s, job_id)


async def _refund_job(s: AsyncSession, job_id: uuid.UUID | str) -> bool:
    row = (
        await s.execute(
            update(Job)
            .where(Job.id == uuid.UUID(str(job_id)), Job.charged.is_(True))
            .values(charged=False)
            .returning(Job.user_id, Job.cost)
        )
    ).one_or_none()
    if row is None:
        return False
    owner, cost = row
    await s.execute(update(User).where(User.id == owner).values(balance=User.balance + cost))
    await audit.add_safely(s, user_id=owner, source="job", action="job_refund", outcome="refunded",
                    reference_id=job_id, event_key=f"job:{job_id}:refund")
    return True


async def credit_payment(
    user_id: int,
    *,
    charge_id: str,
    stars: int,
    tokens: int,
    payload: str,
    referral_percent: int | None = None,
    rub: int = 0,
    referral_second_percent: int | None = None,
) -> bool:
    """Зачисляет оплату. False — этот платёж уже зачислен (повторный апдейт).

    Бонус пригласившему — в той же транзакции и под той же защитой от повтора:
    повторный апдейт об оплате не зачисляет ни пакет, ни бонус. Бонус копится в
    сотых токена (`users.ref_credit`), а на баланс переходят целые токены —
    оба поля считаются одним UPDATE из старого значения копилки, так что
    одновременные оплаты двух приглашённых не теряют долю друг друга.

    Пригласившему-партнёру вместо токенов записываются деньги: процент от цены
    пакета в копейках (`payments.ref_kopecks`). На баланс они не идут —
    выплачивает их владелец.

    Второй круг: тому, кто пригласил пригласившего, — `referral_second_percent`
    по тем же правилам (токены или, партнёру, деньги). Третьему кругу — ничего.
    """
    from src.core.referral import share_of

    percent = default_settings.referral_percent if referral_percent is None else referral_percent
    second = (
        default_settings.referral_second_percent if referral_second_percent is None else referral_second_percent
    )
    if percent <= 0:
        second = 0  # программа выключена целиком — и второй круг с ней
    inviter = aliased(User)
    grand = aliased(User)
    async with session() as s:
        row = (
            await s.execute(
                select(User.referrer_id, inviter.partner_since, inviter.referrer_id, grand.partner_since)
                .outerjoin(inviter, inviter.id == User.referrer_id)
                .outerjoin(grand, grand.id == inviter.referrer_id)
                .where(User.id == user_id)
            )
        ).one_or_none()
        referrer, partner_since, grandparent, grand_since = row if row is not None else (None,) * 4
        # Кольцо из двух аккаунтов `attach_referrer` не пускает, но со своей же
        # оплаты бонус не положен ни при каком раскладе.
        if referrer == user_id:
            referrer = None
        if referrer is None or grandparent in (user_id, referrer):
            grandparent = None
        # Звёздная оплата рублей не знает — база дохода партнёра тогда цена пакета.
        base_rub = rub or package_rub(tokens)

        def share(who: int | None, since: datetime | None, pct: int) -> tuple[int, int]:
            """(сотые токена, копейки) одному получателю: партнёру — деньги, иначе токены."""
            if who is None:
                return 0, 0
            if since is not None:
                return 0, share_of(base_rub, pct)
            return share_of(tokens, pct), 0

        bonus, kopecks = share(referrer, partner_since, percent)
        bonus2, kopecks2 = share(grandparent, grand_since, second)
        inserted = (
            await s.execute(
                pg_insert(Payment)
                .values(
                    user_id=user_id,
                    telegram_charge_id=charge_id,
                    stars=stars,
                    tokens=tokens,
                    rub=rub,
                    payload=payload[:128],
                    ref_bonus=bonus,
                    ref_kopecks=kopecks,
                    ref2_bonus=bonus2,
                    ref2_kopecks=kopecks2,
                    created_at=datetime.now(timezone.utc),
                )
                .on_conflict_do_nothing(index_elements=[Payment.telegram_charge_id])
                .returning(Payment.id)
            )
        ).scalar_one_or_none()
        if inserted is None:
            return False
        pots = {who: got for who, got in ((referrer, bonus), (grandparent, bonus2)) if got}
        # Строки людей меняются по возрастанию id: оплаты в одной цепочке
        # трогают одних и тех же людей, и общий порядок блокировок не даёт двум
        # транзакциям ждать друг друга по кругу.
        for uid in sorted({user_id, *pots}):
            gain = tokens if uid == user_id else 0
            if uid in pots:
                pot = User.ref_credit + pots[uid]
                values = {"balance": User.balance + gain + pot // 100, "ref_credit": pot % 100}
            else:
                values = {"balance": User.balance + gain}
            await s.execute(update(User).where(User.id == uid).values(**values))
        return True


def package_rub(tokens: int) -> int:
    """Цена пакета в рублях по числу токенов; 0 — такого пакета больше нет."""
    return STARTER_RUB if tokens == STARTER_TOKENS else next((p.rub for p in default_settings.token_packages if p.tokens == tokens), 0)


# ------------------------------------------------------------------ приглашения


# Сколько после первого появления в боте человек ещё считается пришедшим по
# ссылке: /start по ней — первое же его сообщение, но Mini App, открытый
# раньше бота, заводит запись на минуты раньше.
NEW_USER_WINDOW = timedelta(minutes=10)


async def attach_referrer(user_id: int, referrer_id: int) -> bool:
    """Записывает, кто пригласил. True — записано сейчас.

    Пригласившим становятся один раз и только до первой покупки: иначе
    человек, давно платящий сам, мог бы отдать бонусы со своих покупок любой
    ссылке, по которой случайно нажал /start. Себя пригласить нельзя, и
    пригласить того, кто пригласил тебя, — тоже: кольцо из двух аккаунтов
    гоняло бы бонусы по кругу. Всё это — условия одного UPDATE, без окна между
    проверкой и записью.

    И только новичка: того, кого бот впервые увидел не раньше `NEW_USER_WINDOW`
    назад. Иначе старый пользователь, ещё ничего не купивший, «приходил» по любой
    ссылке, и пригласивший получал процент с человека, которого не приводил
    (03.12.2026: аккаунт из бота с 30.11 засчитался приглашённым).
    """
    if user_id == referrer_id:
        return False
    fresh_since = datetime.now(timezone.utc) - NEW_USER_WINDOW
    async with session() as s:
        paid = select(Payment.id).where(Payment.user_id == user_id).exists()
        referrer_ok = (
            select(User.id)
            .where(
                User.id == referrer_id,
                or_(User.referrer_id.is_(None), User.referrer_id != user_id),
            )
            .exists()
        )
        done = (
            await s.execute(
                update(User)
                .where(
                    User.id == user_id,
                    User.referrer_id.is_(None),
                    User.created_at >= fresh_since,
                    ~paid,
                    referrer_ok,
                )
                .values(referrer_id=referrer_id, referred_at=datetime.now(timezone.utc))
                .returning(User.id)
            )
        ).scalar_one_or_none()
        return done is not None


async def become_partner(user_id: int) -> datetime | None:
    """Делает человека партнёром; повторное нажатие дату не сдвигает.

    None — такого пользователя нет.
    """
    async with session() as s:
        return (
            await s.execute(
                update(User)
                .where(User.id == user_id)
                .values(partner_since=func.coalesce(User.partner_since, func.now()))
                .returning(User.partner_since)
            )
        ).scalar_one_or_none()


async def referral_stats(user_id: int, *, since: datetime) -> dict[str, int]:
    """Сводка для экрана «Приглашения»: всего и с `since` (начало суток).

    `paid` — сколько приглашённых купили хоть раз; `earned` — сколько сотых
    токена пришло пригласившему, `earned_kopecks` — сколько копеек (партнёру).
    «Сегодня» у оплат — по дате оплаты, а не по дате прихода друга.

    `earned*` — заработок с обоих кругов вместе: это то, что человек получил.
    Второй круг (те, кого привели его приглашённые) — ещё и отдельно, в
    `second_*`: пришли, оплатили (с бонусом этому человеку) и сколько принесли.
    """
    async with session() as s:
        friends = select(User.id).where(User.referrer_id == user_id)
        second = select(User.id).where(User.referrer_id.in_(friends))
        joined = (
            await s.execute(
                select(
                    func.count(User.id),
                    func.count(User.id).filter(User.referred_at >= since),
                ).where(User.referrer_id == user_id)
            )
        ).one()
        paid = (
            await s.execute(
                select(
                    func.count(func.distinct(Payment.user_id)),
                    func.count(func.distinct(Payment.user_id)).filter(Payment.created_at >= since),
                    func.coalesce(func.sum(Payment.ref_bonus), 0),
                    func.coalesce(func.sum(Payment.ref_bonus).filter(Payment.created_at >= since), 0),
                    func.coalesce(func.sum(Payment.ref_kopecks), 0),
                    func.coalesce(func.sum(Payment.ref_kopecks).filter(Payment.created_at >= since), 0),
                ).where(Payment.user_id.in_(friends))
            )
        ).one()
        joined2 = (await s.execute(select(func.count(User.id)).where(User.referrer_id.in_(friends)))).scalar_one()
        # «Оплатили» второго круга — только те, чьи оплаты что-то принесли: оплаты
        # до появления второго круга (15.12.2026) ему ничего не дали и задним
        # числом не пересчитываются — иначе строка гласила бы «оплатили · +0».
        brought = or_(Payment.ref2_bonus > 0, Payment.ref2_kopecks > 0)
        paid2 = (
            await s.execute(
                select(
                    func.count(func.distinct(Payment.user_id)).filter(brought),
                    func.coalesce(func.sum(Payment.ref2_bonus), 0),
                    func.coalesce(func.sum(Payment.ref2_bonus).filter(Payment.created_at >= since), 0),
                    func.coalesce(func.sum(Payment.ref2_kopecks), 0),
                    func.coalesce(func.sum(Payment.ref2_kopecks).filter(Payment.created_at >= since), 0),
                ).where(Payment.user_id.in_(second))
            )
        ).one()
    return {
        "invited": int(joined[0]),
        "invited_today": int(joined[1]),
        "paid": int(paid[0]),
        "paid_today": int(paid[1]),
        "earned": int(paid[2]) + int(paid2[1]),
        "earned_today": int(paid[3]) + int(paid2[2]),
        "earned_kopecks": int(paid[4]) + int(paid2[3]),
        "earned_kopecks_today": int(paid[5]) + int(paid2[4]),
        "second_invited": int(joined2),
        "second_paid": int(paid2[0]),
        "second_earned": int(paid2[1]),
        "second_earned_kopecks": int(paid2[3]),
    }


async def referral_friends(user_id: int, *, since: datetime | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """Приглашённые, свежие сверху: имя, когда пришёл, сколько принёс."""
    async with session() as s:
        bonus = (
            select(
                Payment.user_id,
                func.sum(Payment.ref_bonus).label("earned"),
                func.sum(Payment.ref_kopecks).label("kopecks"),
                func.count(Payment.id).label("payments"),
            )
            .group_by(Payment.user_id)
            .subquery()
        )
        q = (
            select(User.first_name, User.referred_at, bonus.c.earned, bonus.c.kopecks, bonus.c.payments)
            .outerjoin(bonus, bonus.c.user_id == User.id)
            .where(User.referrer_id == user_id)
            .order_by(User.referred_at.desc().nulls_last())
            .limit(limit)
        )
        if since is not None:
            q = q.where(User.referred_at >= since)
        rows = (await s.execute(q)).all()
    return [
        {
            "name": r.first_name,
            "joined_at": r.referred_at,
            "earned": int(r.earned or 0),
            "earned_kopecks": int(r.kopecks or 0),
            "paid": bool(r.payments),
        }
        for r in rows
    ]


async def referral_summary(user_id: int, *, since: datetime | None = None) -> dict[str, int]:
    """Сводка над списком «Приглашённые» за тот же период, что и список, — по
    всем приглашённым, а не по показанным: список ограничен последними
    (`referral_friends`), и у блогера с сотней друзей его сумма врала бы."""
    async with session() as s:
        friends = select(User.id).where(User.referrer_id == user_id)
        if since is not None:
            friends = friends.where(User.referred_at >= since)
        came = (await s.execute(select(func.count()).select_from(friends.subquery()))).scalar_one()
        paid = (
            await s.execute(
                select(
                    func.count(func.distinct(Payment.user_id)),
                    func.coalesce(func.sum(Payment.ref_bonus), 0),
                    func.coalesce(func.sum(Payment.ref_kopecks), 0),
                ).where(Payment.user_id.in_(friends))
            )
        ).one()
    return {"came": int(came), "paid": int(paid[0]), "earned": int(paid[1]), "earned_kopecks": int(paid[2])}


async def clean_export_unlocked(user_id: int) -> bool:
    """Only an actual positive, confirmed payment unlocks clean downloads.

    Trial, referral and administrator-granted tokens do not create Payment
    rows. Administrator accounts retain their existing owner access.
    """
    async with session() as s:
        paid = select(Payment.id).where(
            Payment.user_id == user_id, Payment.tokens > 0,
            or_(Payment.stars > 0, Payment.rub > 0),
        ).exists()
        row = (await s.execute(
            select(User.is_admin, paid.label("paid")).where(User.id == user_id)
        )).one_or_none()
        return bool(row and (row.is_admin or row.paid))


async def user_payments(user_id: int, limit: int = 50) -> list[Payment]:
    """Оплаты пользователя, свежие сверху — для истории в «Тарифах»."""
    async with session() as s:
        q = (
            select(Payment)
            .where(Payment.user_id == user_id)
            .order_by(Payment.created_at.desc())
            .limit(limit)
        )
        return list((await s.execute(q)).scalars())


async def referral_bonuses(user_id: int, limit: int = 50) -> list[tuple[datetime, int, int]]:
    """Бонусы токенами с оплат приглашённых: когда, сколько сотых и с какого круга
    (1 — сам приглашённый, 2 — тот, кого он привёл)."""
    async with session() as s:
        friends = select(User.id).where(User.referrer_id == user_id)
        second = select(User.id).where(User.referrer_id.in_(friends))
        first_q = select(Payment.created_at, Payment.ref_bonus.label("share"), literal(1).label("circle")).where(
            Payment.user_id.in_(friends), Payment.ref_bonus > 0
        )
        second_q = select(Payment.created_at, Payment.ref2_bonus, literal(2)).where(
            Payment.user_id.in_(second), Payment.ref2_bonus > 0
        )
        both = union_all(first_q, second_q).subquery()
        q = select(both.c.created_at, both.c.share, both.c.circle).order_by(both.c.created_at.desc()).limit(limit)
        return [(r[0], int(r[1]), int(r[2])) for r in (await s.execute(q)).all()]


async def payment_bonuses(charge_id: str) -> list[tuple[int, int, int, int]]:
    """Кому что пришло с оплаты — чтобы бот сказал спасибо: (кто, сотые токена,
    копейки, круг). Первым — пригласивший, за ним тот, кто пригласил его."""
    inviter = aliased(User)
    async with session() as s:
        row = (
            await s.execute(
                select(
                    User.referrer_id, Payment.ref_bonus, Payment.ref_kopecks,
                    inviter.referrer_id, Payment.ref2_bonus, Payment.ref2_kopecks,
                )
                .join(User, User.id == Payment.user_id)
                .outerjoin(inviter, inviter.id == User.referrer_id)
                .where(Payment.telegram_charge_id == charge_id)
            )
        ).one_or_none()
    if row is None:
        return []
    out = []
    for who, share, kopecks, circle in ((row[0], row[1], row[2], 1), (row[3], row[4], row[5], 2)):
        if who is not None and (share or kopecks):
            out.append((int(who), int(share), int(kopecks), circle))
    return out


async def jobs_with_expired_files(cutoff: datetime, limit: int = 500) -> list[Job]:
    """Законченные задачи старше `cutoff`, у которых файлы ещё не удалены.

    Только законченные: у задачи в работе исходник нужен воркеру прямо сейчас.
    Возраст — от окончания, а у задач, упавших до старта, — от создания.
    """
    async with session() as s:
        q = (
            select(Job)
            .where(
                Job.status.in_([JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED]),
                Job.files_purged_at.is_(None),
                func.coalesce(Job.finished_at, Job.created_at) < cutoff,
            )
            .order_by(Job.created_at)
            .limit(limit)
        )
        return list((await s.execute(q)).scalars())


async def mark_files_purged(job_id: uuid.UUID | str) -> None:
    await update_job(
        job_id,
        source_key=None,
        top_source_key=None,
        music_key=None,
        result_key=None,
        source_local_path=None,
        files_purged_at=datetime.now(timezone.utc),
    )


async def user_jobs(user_id: int, limit: int = 30) -> list[Job]:
    """Все задачи пользователя, свежие сверху — для экрана «Ролики»."""
    async with session() as s:
        q = (
            select(Job)
            .where(Job.user_id == user_id)
            .order_by(Job.created_at.desc())
            .limit(limit)
        )
        return list((await s.execute(q)).scalars())


async def recent_jobs(user_id: int, limit: int = 5) -> list[Job]:
    async with session() as s:
        q = (
            select(Job)
            .where(Job.user_id == user_id, Job.status == JobStatus.DONE)
            .order_by(Job.created_at.desc())
            .limit(limit)
        )
        return list((await s.execute(q)).scalars())


# ------------------------------------------------------------------ учёт токенов


async def record_llm_call(usage: Usage, job_id: uuid.UUID | str | None = None) -> None:
    async with session() as s:
        s.add(
            LLMCall(
                job_id=uuid.UUID(str(job_id)) if job_id else None,
                prompt=usage.prompt,
                tier=usage.tier,
                model=usage.model,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_tokens,
                cache_creation_tokens=usage.cache_creation_tokens,
                cost_usd=usage.cost_usd,
                seconds=usage.seconds,
                attempt=usage.attempt,
            )
        )


async def funnel_report(days: int = 30) -> dict[str, int]:
    """Воронка: не «сколько зарегистрировалось», а кто дошёл до чего.

    Регистрация сама ничего не значит — бота открывают из любопытства. Значат
    шаги после неё: получил ролик, вернулся за вторым, заплатил, заплатил ещё
    раз. Считается по пользователям, пришедшим за последние `days` дней, чтобы
    число отражало нынешний продукт, а не всю историю.

    Чего здесь нет и быть не может — «опубликовал»: что человек сделал с файлом
    после скачивания, бот не видит.
    """
    since = func.now() - func.make_interval(0, 0, 0, days)
    async with session() as s:
        users = (
            await s.execute(
                select(
                    func.count(User.id).label("users"),
                    func.count(User.id).filter(User.videos_done >= 1).label("got_reel"),
                    func.count(User.id).filter(User.videos_done >= 2).label("second_reel"),
                ).where(User.created_at > since)
            )
        ).one()
        per_user = (
            select(Payment.user_id, func.count(Payment.id).label("n"), func.sum(Payment.stars).label("stars"))
            .join(User, User.id == Payment.user_id)
            .where(User.created_at > since)
            .group_by(Payment.user_id)
            .subquery()
        )
        pays = (
            await s.execute(
                select(
                    func.count().label("paid"),
                    func.count().filter(per_user.c.n >= 2).label("paid_again"),
                    func.coalesce(func.sum(per_user.c.stars), 0).label("stars"),
                ).select_from(per_user)
            )
        ).one()
    return {
        "users": int(users.users),
        "got_reel": int(users.got_reel),
        "second_reel": int(users.second_reel),
        "paid": int(pays.paid),
        "paid_again": int(pays.paid_again),
        "stars": int(pays.stars),
    }


async def cost_report(days: int = 7) -> list[dict[str, Any]]:
    """Себестоимость по типам вызова — то, что надо мерить с первого дня (§7)."""
    async with session() as s:
        q = (
            select(
                LLMCall.prompt,
                LLMCall.model,
                func.count(LLMCall.id).label("calls"),
                func.sum(LLMCall.input_tokens).label("input_tokens"),
                func.sum(LLMCall.cache_read_tokens).label("cache_read_tokens"),
                func.sum(LLMCall.output_tokens).label("output_tokens"),
                func.sum(LLMCall.cost_usd).label("cost_usd"),
            )
            .where(LLMCall.created_at > func.now() - func.make_interval(0, 0, 0, days))
            .group_by(LLMCall.prompt, LLMCall.model)
            .order_by(func.sum(LLMCall.cost_usd).desc())
        )
        return [dict(row._mapping) for row in (await s.execute(q)).all()]


# ------------------------------------------------------------------ WATA


class StarterUnavailable(Exception):
    """A first-purchase offer cannot create another payable attempt."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


_STARTER_CHECKOUT = "_starter_checkout_v1"


async def _starter_reason(s: AsyncSession, user_id: int, *, checkout_id: str | None = None,
                          reserve: bool = False) -> str | None:
    """Serialize starter checkout across both payment methods under the owner row lock.

    A successfully paid order always credits via the existing settlement path,
    irrespective of any later purchase/expiration. These checks only issue new
    payment attempts and never withhold already-confirmed money.
    """
    now = datetime.now(timezone.utc)
    user = (await s.execute(select(User).where(User.id == user_id).with_for_update())).scalar_one_or_none()
    if user is None or user.is_admin or user.is_blocked:
        return "pay.starter_used"
    paid = select(Payment.id).where(
        Payment.user_id == user_id, Payment.tokens > 0,
        or_(Payment.stars > 0, Payment.rub > 0),
    ).exists()
    if (await s.execute(select(paid))).scalar_one():
        return "pay.starter_used"
    # A live WATA link (including declined-but-retryable bank attempts) is still
    # payable. A short hold protects the gap between order and link creation.
    active_wata = select(WataOrder.id).where(
        WataOrder.user_id == user_id, WataOrder.tokens == STARTER_TOKENS,
        WataOrder.credited.is_(False), WataOrder.status.not_in(("mismatch", "link_failed")),
        or_(WataOrder.expires_at > now - timedelta(minutes=2),
            and_(WataOrder.link_id.is_(None), WataOrder.status == "created",
                 WataOrder.created_at > now - timedelta(minutes=3))),
    ).exists()
    if (await s.execute(select(active_wata))).scalar_one():
        return "pay.starter_pending"
    # Telegram invoices can be created but not paid until pre-checkout. Reserve
    # the successful pre-checkout for ten minutes, allowing identical retries
    # of the provider query and avoiding permanent lockout if the user cancels.
    options = dict(user.settings or {})
    pending = options.get(_STARTER_CHECKOUT) or {}
    if isinstance(pending, dict) and isinstance(pending.get("until"), int) and pending["until"] > int(now.timestamp()):
        if not checkout_id or pending.get("id") != checkout_id:
            return "pay.starter_pending"
    if reserve and checkout_id:
        options[_STARTER_CHECKOUT] = {"id": checkout_id[:128], "until": int(now.timestamp()) + 600}
        user.settings = options
    return None


async def starter_checkout_reason(user_id: int, *, checkout_id: str | None = None,
                                  reserve: bool = False) -> str | None:
    async with session() as s:
        return await _starter_reason(s, user_id, checkout_id=checkout_id, reserve=reserve)


async def create_starter_wata_order(*, user_id: int, tokens: int, rub: int, amount_minor: int) -> WataOrder:
    if (tokens, rub, amount_minor) != (STARTER_TOKENS, STARTER_RUB, STARTER_RUB * 100):
        raise StarterUnavailable("pay.price_changed")
    async with session() as s:
        reason = await _starter_reason(s, user_id)
        if reason:
            raise StarterUnavailable(reason)
        order = WataOrder(user_id=user_id, tokens=tokens, rub=rub, amount_minor=amount_minor)
        s.add(order)
        await s.flush()
        await s.refresh(order)
        return order


async def create_wata_order(*, user_id: int, tokens: int, rub: int, amount_minor: int) -> WataOrder:
    async with session() as s:
        order = WataOrder(user_id=user_id, tokens=tokens, rub=rub, amount_minor=amount_minor)
        s.add(order)
        await s.flush()
        await s.refresh(order)
        return order


async def set_wata_link(order_id: uuid.UUID | str, link_id: str, expires_at: datetime) -> None:
    async with session() as s:
        await s.execute(
            update(WataOrder).where(WataOrder.id == uuid.UUID(str(order_id)))
            .values(link_id=link_id, expires_at=expires_at)
        )


async def get_wata_order(order_id: uuid.UUID | str) -> WataOrder | None:
    async with session() as s:
        return await s.get(WataOrder, uuid.UUID(str(order_id)))


async def set_wata_status(
    order_id: uuid.UUID | str, status: str, *, credited: bool | None = None,
    transaction_id: str | None = None,
) -> None:
    """Статус заказа — только пока он не зачислен.

    Без этого условия запоздалая запись прохода («pending», прочитанное до
    оплаты) превращала зачисленный заказ обратно в незавершённый, и приложение
    говорило оплатившему, что оплаты нет.
    """
    values: dict[str, Any] = {"status": status[:32]}
    if credited is not None:
        values["credited"] = credited
    if transaction_id is not None:
        values["transaction_id"] = transaction_id[:64]
    async with session() as s:
        previous = (await s.execute(select(WataOrder.status).where(
            WataOrder.id == uuid.UUID(str(order_id)), WataOrder.credited.is_(False)
        ).with_for_update())).scalar_one_or_none()
        row = (await s.execute(
            update(WataOrder)
            .where(WataOrder.id == uuid.UUID(str(order_id)), WataOrder.credited.is_(False))
            .values(**values)
            .returning(WataOrder.user_id)
        )).scalar_one_or_none()
        if row is not None and previous != status:
            await audit.add_safely(s, user_id=row, source="payment", action="wata_status",
                            outcome={"paid": "done", "declined": "rejected", "mismatch": "failed",
                                     "expired": "cancelled"}.get(status, "handled"),
                            reference_id=order_id, error_code=status)



# Статус, после которого заказ больше не спрашивают: наш mismatch (оплачено не
# то — разбирает человек). `expired` и `declined` сюда НЕ входят: банк может
# подтвердить оплату позже, чем истекла ссылка, и такой заказ обязан дождаться
# своих токенов.
WATA_CLOSED = ("mismatch",)


async def wata_orders_to_check(*, since: datetime) -> list[WataOrder]:
    """Незачисленные заказы со ссылкой, созданные после `since`, — для фонового опроса."""
    async with session() as s:
        q = (
            select(WataOrder)
            .where(
                WataOrder.created_at >= since,
                WataOrder.link_id.is_not(None),
                WataOrder.credited.is_(False),
                WataOrder.status.not_in(WATA_CLOSED),
            )
            .order_by(WataOrder.created_at)
        )
        return list((await s.execute(q)).scalars())


async def count_wata_orders(user_id: int, *, since: datetime) -> int:
    async with session() as s:
        q = select(func.count()).select_from(WataOrder).where(
            WataOrder.user_id == user_id, WataOrder.created_at >= since
        )
        return int((await s.execute(q)).scalar_one())
