"""Схема БД: пользователи, задачи, вызовы модели.

Отдельная таблица под вызовы LLM — не украшение: себестоимость ролика надо
видеть с первого дня (§4), иначе экономика вскроется поздно (§7).
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from src.core.config import settings as default_settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def default_preset() -> str:
    """Тема по умолчанию — из конфига, а не зашитая в колонку (дефект №5).

    В колонке стояло `"glass"`, и смена `DEFAULT_PRESET` на `pulse` новых
    пользователей не касалась: они продолжали получать glass. Python-side
    default, а не `server_default`: тогда значение берётся на каждую вставку, и
    настройка действует без миграции.
    """
    return default_settings.default_preset


class Base(DeclarativeBase):
    pass


class JobStatus(str, enum.Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class User(Base):
    __tablename__ = "users"

    # id пользователя в телеграме, он же первичный ключ: свой суррогат не нужен.
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    username: Mapped[str | None] = mapped_column(String(64))
    first_name: Mapped[str | None] = mapped_column(String(128))
    language_code: Mapped[str | None] = mapped_column(String(8))
    # Язык интерфейса, выбранный руками (`ru`/`en`). NULL — ещё не выбирал:
    # тогда язык автоматически определяется по `language_code`.
    # Отдельно от `language_code`, потому что тот перезаписывается из Telegram
    # при каждом сообщении и выбор пользователя стирал бы.
    lang: Mapped[str | None] = mapped_column(String(8))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    preset: Mapped[str] = mapped_column(String(32), default=default_preset, nullable=False)
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)

    videos_done: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Сколько роликов оплачено и ещё не смонтировано. Единица — ролик, а не
    # «токен»: пакеты в STAR_PACKAGES продаются роликами, и пользователю честнее
    # видеть то же число, за которое он платил.
    balance: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # Кто пригласил. Ставится один раз — по ссылке `?start=r…`, пока человек
    # ещё ничего не купил (`repo.attach_referrer`), — и дальше не меняется:
    # иначе бонус с одной и той же покупки можно было бы переписать на себя.
    referrer_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    referred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Набежавшая доля токена от покупок приглашённых, в СОТЫХ токена. Процент от
    # пакета бывает дробью: копится здесь, а на баланс уходит целыми токенами.
    ref_credit: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # Когда человек стал партнёром (кнопка «Стать партнёром»). С этой минуты
    # оплаты приглашённых приносят ему деньги (`Payment.ref_kopecks`), а не
    # токены. Пусто — обычный участник программы приглашений.
    partner_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    jobs: Mapped[list["Job"]] = relationship(back_populates="user", lazy="noload")


class ChannelReward(Base):
    """One durable reward per account; no channel-member list or media is stored."""

    __tablename__ = "channel_rewards"
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"),
                                         primary_key=True, autoincrement=False)
    tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    __table_args__ = (CheckConstraint("tokens = 23", name="ck_channel_reward_tokens"),)


class AdminAction(Base):
    __tablename__ = "admin_actions"

    request_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    actor_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    tokens: Mapped[int | None] = mapped_column(Integer)
    balance_after: Mapped[int | None] = mapped_column(Integer)
    outcome: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)

    status: Mapped[JobStatus] = mapped_column(
        Enum(JobStatus, name="job_status", native_enum=False, length=16),
        default=JobStatus.QUEUED,
        nullable=False,
        index=True,
    )
    stage: Mapped[str | None] = mapped_column(String(32))
    progress: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    # источник
    source_file_id: Mapped[str | None] = mapped_column(String(256))
    source_key: Mapped[str | None] = mapped_column(String(512))  # ключ в S3
    # Ролик из нескольких видео: сколько ещё кусков лежит рядом с исходником
    # (`sources/<задача>/part1.mp4`…) и ждёт склейки. Воркер склеивает их в
    # начале задачи, кладёт результат на место исходника и обнуляет счётчик —
    # дальше это обычный ролик из одного файла. NULL и 0 — склеивать нечего.
    source_parts: Mapped[int | None] = mapped_column(Integer)
    # Что это за задача: `video` — ролик, `cover` — обложка для ролика.
    kind: Mapped[str] = mapped_column(String(16), default="video", server_default="video", nullable=False)
    # Версия ролика из редактора сцен и обложка ссылаются на ИСХОДНУЮ задачу:
    # оттуда берутся файлы исходника (своих у версии нет). У исходной — пусто.
    root_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    # Номер версии ролика: исходный монтаж — первая, каждая сборка из редактора — следующая.
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    # Второй исходник режима «Два видео» — верхняя половина кадра, без звука.
    # NULL — обычный ролик из одного видео.
    top_source_key: Mapped[str | None] = mapped_column(String(512))
    # Звук рилса, который человек выбрал фоном («Музыка из рилса» в Mini App).
    # NULL — без музыки. Сведение берёт его параметром, в листе только метка.
    music_key: Mapped[str | None] = mapped_column(String(512))
    # Путь, который отдал локальный Bot API server (M0 ⚠): файл лежит на общем
    # томе, скачивать его через API не нужно и нельзя.
    source_local_path: Mapped[str | None] = mapped_column(String(1024))
    source_duration: Mapped[float | None] = mapped_column(Float)
    source_size: Mapped[int | None] = mapped_column(BigInteger)

    # результат
    result_key: Mapped[str | None] = mapped_column(String(512))
    result_duration: Mapped[float | None] = mapped_column(Float)
    # Задачу всегда создают с темой явно (`create_job`), но зашитое «glass»
    # здесь — та же ловушка, что у пользователя: умолчание обязано быть одно.
    preset: Mapped[str] = mapped_column(String(32), default=default_preset, nullable=False)
    # Галочки пользователя (`core.options.JobOptions`). NULL — задача из чата или
    # из времени до Mini App: всё включено, как было.
    options: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # Списан ли за задачу ролик с баланса. Нужен, чтобы вернуть ровно то, что
    # списали, и ровно один раз: у владельцев списания нет вовсе.
    charged: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    # Сколько токенов списано за задачу. Возврат отдаёт ровно это: цена ролика —
    # настройка, и её могут поменять, пока ролик монтируется.
    cost: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)

    # EDL хранится целиком: сохранённый EDL + другой пресет = новое видео
    # без повторного ASR и LLM (§0.4).
    edl: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    words: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    timings: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    edl_from_llm: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    error: Mapped[str | None] = mapped_column(Text)
    # Код ошибки для интерфейса (`core.i18n.ERROR_CODES`). `error` — русский текст
    # для разбора; пользователю показывается фраза по коду на его языке.
    error_code: Mapped[str | None] = mapped_column(String(32))
    # Ролик отдан пользователю. Без этой отметки задача, доделавшаяся пока бот
    # лежал, никем не подхватывается: наблюдатель живёт в памяти процесса.
    delivered: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Когда исходник и готовый ролик удалены по сроку хранения. Строка задачи и
    # монтажный лист остаются — для статистики и истории, — а ключи файлов
    # обнуляются, чтобы никто не пытался скачать то, чего уже нет.
    files_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    status_message_id: Mapped[int | None] = mapped_column(BigInteger)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship(back_populates="jobs", lazy="noload")
    llm_calls: Mapped[list["LLMCall"]] = relationship(
        back_populates="job", lazy="noload", cascade="all, delete-orphan"
    )

    __table_args__ = (Index("ix_jobs_user_created", "user_id", "created_at"),)

    @property
    def duration_seconds(self) -> float | None:
        if self.started_at and self.finished_at:
            return (self.finished_at - self.started_at).total_seconds()
        return None


class LLMCall(Base):
    """Один вызов модели. Себестоимость ролика — сумма по job_id."""

    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), index=True
    )
    prompt: Mapped[str] = mapped_column(String(64), nullable=False)
    tier: Mapped[str] = mapped_column(String(16), nullable=False)
    model: Mapped[str] = mapped_column(String(64), nullable=False)

    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cache_creation_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    seconds: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    job: Mapped[Job | None] = relationship(back_populates="llm_calls", lazy="noload")


class Payment(Base):
    """Оплата звёздами. Уникальный id платежа Telegram — защита от двойного зачисления.

    Telegram может прислать `successful_payment` повторно (переотправка апдейта
    после рестарта бота), и без уникальности один платёж зачислился бы дважды.
    """

    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    telegram_charge_id: Mapped[str] = mapped_column(String(256), unique=True, nullable=False)
    stars: Mapped[int] = mapped_column(Integer, nullable=False)
    # Сколько токенов зачислено (до перехода на токены — роликов; миграция
    # 9b4e2f7a1c35 пересчитала старые строки по 23 токена за ролик).
    tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    payload: Mapped[str] = mapped_column(String(128), nullable=False)
    # Сколько сотых токена с этой оплаты ушло пригласившему. Записано в момент
    # оплаты, а не пересчитывается по текущему проценту: смена процента не
    # должна переписывать прошлое на экране «Приглашения».
    ref_bonus: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # То же для пригласившего-партнёра — деньгами, в копейках: процент от цены
    # пакета. Выплачивает их владелец вручную, автовывода нет. У одной оплаты
    # бонус либо в токенах, либо в деньгах, не оба сразу.
    ref_kopecks: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # Второй круг: доля того, кто пригласил пригласившего (`users.referrer_id`
    # у пригласившего) — так же в сотых токена или, партнёру, в копейках.
    # Дальше второго круга цепочка не идёт.
    ref2_bonus: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    ref2_kopecks: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # Оплата рублями (через PayHot, с 13.12.2026 — через WATA): сколько рублей
    # стоил пакет (у звёзд — 0, у рублёвых оплат `stars` — 0). Для истории в «Тарифах».
    rub: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class WataOrder(Base):
    """Заказ пакета через WATA. `id` — наш номер заказа: он же `orderId` у WATA,
    и по нему, а не по id ссылки, ищется оплата (ссылку WATA после истечения не
    хранит).

    Статус — что видно по транзакциям WATA (`created` — попыток оплаты ещё не
    было), плюс наши `expired` (ссылка истекла без оплаты) и `mismatch`
    (оплачено не то, что заказано). Зачисление — в `payments` с
    `telegram_charge_id = "wata:<id заказа>"`: ссылка одноразовая, у заказа
    одна оплата, и та же уникальность, что у звёзд, не даёт зачислить её дважды.
    Прежние заказы PayHot лежат в таблице `payhot_orders` как история.
    """

    __tablename__ = "wata_orders"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    rub: Mapped[int] = mapped_column(Integer, nullable=False)
    # Сколько копеек выставлено. Оплата сверяется с ним, а не с ценой пакета:
    # цену могут сменить, пока человек платит.
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    link_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Транзакция WATA, которой заказ оплачен (или оплачен не так) — для сверки.
    transaction_id: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default="created", server_default="created", nullable=False)
    credited: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)


class ActivityEvent(Base):
    """Операционная метка; не копия файлов, переписки или содержимого заказа."""

    __tablename__ = "activity_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_key: Mapped[str | None] = mapped_column(String(128), unique=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    reference_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    kind: Mapped[str | None] = mapped_column(String(16))
    version: Mapped[int | None] = mapped_column(Integer)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    duration_s: Mapped[float | None] = mapped_column(Float)
    http_status: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(48))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index("ix_activity_events_created", "created_at"),
        Index("ix_activity_events_unpublished", "published_at", "created_at", "id"),
    )


class MarketingPreference(Base):
    """Explicit optional marketing consent. No row means opted out."""

    __tablename__ = "marketing_preferences"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    offset_minutes: Mapped[int | None] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    __table_args__ = (
        CheckConstraint("offset_minutes BETWEEN -720 AND 840", name="ck_marketing_offset"),
        CheckConstraint("NOT enabled OR offset_minutes IS NOT NULL", name="ck_marketing_consent_offset"),
    )


class MarketingControl(Base):
    """Durable scenario switches; no row or empty list means all off."""

    __tablename__ = "marketing_control"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    enabled_scenarios: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    __table_args__ = (CheckConstraint("id = 1", name="ck_marketing_control_singleton"),)


class MarketingAttempt(Base):
    """Durable idempotent claim; stores no message text or private media."""

    __tablename__ = "marketing_attempts"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    scenario: Mapped[str] = mapped_column(String(32), primary_key=True)
    trigger_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    state: Mapped[str] = mapped_column(String(16), default="claimed", server_default="claimed", nullable=False)
    attempted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint("scenario IN ('balance','inactivity','clean_trial','trial_offer')",
                        name="ck_marketing_scenario"),
        CheckConstraint("state IN ('claimed','sent','failed','uncertain','refused','cancelled')",
                        name="ck_marketing_attempt_state"),
        Index("ix_marketing_attempts_user_time", "user_id", "attempted_at"),
    )
