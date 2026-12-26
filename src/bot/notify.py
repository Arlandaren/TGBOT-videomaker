"""Группа уведомлений: новые регистрации и успешные оплаты.

Группа владельца зашита в `DEFAULT_CHAT_ID`, бота в неё добавляют руками.
Переехать в другую — написать там `/notify` (только владельцы из `ADMIN_IDS`).
В этой же группе бот отвечает на `/stats`, `/regs`, `/pays`, `/videos` — цифры
за сегодня, вчера, неделю, месяц и всё время (`src/bot/stats.py`).
Бот сам раз в несколько секунд берёт из базы новых
пользователей и новые оплаты. Опрос, а не вызов из мест регистрации и оплаты:
пользователя заводят полдюжины обработчиков и Mini App, оплата приходит звёздами
и через WATA, а таблицы `users` и `payments` видят всё это сразу.

Куда слать и до какого места уже отослано — в `NOTIFY_STATE_FILE` (локально
`data/notify.json`, на сервере — на постоянном томе Docker).

Туда же — каждый упавший ролик (с 09.12.2026). До этого о сбое владелец узнавал
от людей: 06–07.12 у одного человека дважды упал один и тот же файл с iPhone, и
в третий раз он пришёл с ним же, не зная, что дело не в нём.

Роутер подключается ПЕРВЫМ и забирает все сообщения из групп: остальные
обработчики писались под личный чат и в группе присылали бы туда меню или
взялись бы монтировать чужое видео.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramMigrateToChat
from aiogram.filters import Command, CommandObject
from aiogram.types import BotCommand, BotCommandScopeChat, Message
from sqlalchemy import func, select

from src.bot import stats
from src.core.config import settings
from src.core.i18n import TEXTS, stage_title
from src.db import audit, repo
from src.db.models import ActivityEvent, Job, JobStatus, Payment, User

log = logging.getLogger(__name__)
router = Router(name="notify")
router.message.filter(F.chat.type != "private")

STATE_FILE = settings.notify_state_file
# Группа уведомлений владельца (названа им 08.12.2026).
DEFAULT_CHAT_ID = -5543261360
POLL_S = 10.0
# Время строки ставится до фиксации транзакции: самые свежие не берём, иначе
# строка, записанная чуть позже соседней, осталась бы позади отметки.
SETTLE = timedelta(seconds=5)
# Telegram пускает в группу около 20 сообщений в минуту.
PAUSE_S = 3.0
BATCH = 20


@dataclass
class State:
    chat_id: int
    users_since: datetime
    payments_since: datetime
    # None — файл записан до уведомлений о сбоях: отсчёт с первого опроса.
    failures_since: datetime | None = None
    activity_since: datetime | None = None


def load_state(path: Path = STATE_FILE) -> State | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        failures = raw.get("failures_since")
        activity = raw.get("activity_since")
        return State(
            int(raw["chat_id"]),
            datetime.fromisoformat(raw["users_since"]),
            datetime.fromisoformat(raw["payments_since"]),
            datetime.fromisoformat(failures) if failures else None,
            datetime.fromisoformat(activity) if activity else None,
        )
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        log.error("уведомления: файл %s не читается: %s", path, e)
        return None


def save_state(state: State, path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({
            "chat_id": state.chat_id,
            "users_since": state.users_since.isoformat(),
            "payments_since": state.payments_since.isoformat(),
            **({"failures_since": state.failures_since.isoformat()} if state.failures_since else {}),
            **({"activity_since": state.activity_since.isoformat()} if state.activity_since else {}),
        }),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def ensure_state(path: Path = STATE_FILE, now: datetime | None = None) -> None:
    """Первый запуск: слать в группу владельца, начиная с этой минуты."""
    if path.exists():
        return
    now = now or datetime.now(timezone.utc)
    save_state(State(DEFAULT_CHAT_ID, users_since=now, payments_since=now, activity_since=now), path)


# ------------------------------------------------------------------ тексты


def who(user_id: int, first_name: str | None, username: str | None) -> str:
    name = html.escape(first_name or "без имени")
    link = f'<a href="tg://user?id={user_id}">{name}</a>'
    nick = f" @{html.escape(username)}" if username else ""
    return f"{link}{nick} · <code>{user_id}</code>"


def registration_text(user: User, total: int) -> str:
    lines = ["🆕 <b>Регистрация</b>", who(user.id, user.first_name, user.username)]
    if user.language_code:
        lines.append(f"Язык: {html.escape(user.language_code)}")
    if user.referrer_id:
        lines.append(f"По приглашению от <code>{user.referrer_id}</code>")
    lines.append(f"Всего пользователей: {total}")
    return "\n".join(lines)


def payment_text(payment: Payment, user: User | None, count: int) -> str:
    if payment.rub:
        # payload рублёвой оплаты: `wata:<способ>:tokens:<N>` (до 13.12.2026 — `payhot:…`).
        parts = payment.payload.split(":")
        way = f" ({html.escape(parts[1])})" if len(parts) > 1 and parts[0] in ("wata", "payhot") else ""
        amount = f"{payment.rub} ₽{way}"
    else:
        amount = f"{payment.stars} ⭐"
    return "\n".join([
        "💰 <b>Оплата прошла</b>",
        who(payment.user_id, user and user.first_name, user and user.username),
        f"{amount} → {payment.tokens} токенов",
        f"Оплата этого человека по счёту: {count}",
    ])


# Fixed operator explanations: do not interpolate raw exception text, filenames,
# user content, provider URLs, or credentials in a group message.
_ERROR_REASONS = {
    "api.no_space": ("Недостаточно свободного места с учётом резерва и незавершённых загрузок.",
                     "Свободное место на рабочем томе, размер файла и параллельные загрузки."),
    "api.too_big": ("Файл превышает разрешённый размер загрузки.", "Лимит размера в настройках Mini App."),
    "api.empty_file": ("Файл пустой.", "Размер выбранного исходника."),
    "api.upload_not_found": ("Сессия загрузки не найдена или истекла.", "Начать загрузку заново."),
    "api.bad_offset": ("Клиент передал некорректное смещение загрузки.", "Состояние клиента и повторную загрузку."),
    "api.offset_mismatch": ("Смещение клиента не совпадает с уже принятыми байтами.", "Возобновить с подтверждённого смещения."),
    "api.chunk_too_far": ("Часть файла выходит за заявленный размер.", "Размер и смещения частей файла."),
    "api.incomplete": ("Не все байты исходника приняты.", "Дождаться окончания загрузки."),
    "api.unreadable": ("Медиафайл не прошёл проверку.", "Формат, повреждение исходника и ffprobe."),
    "api.clip_unreadable": ("Один из клипов не прошёл проверку.", "Формат и целостность каждого клипа."),
    "api.top_unreadable": ("Верхнее видео не прошло проверку.", "Формат и целостность верхнего клипа."),
    "api.enqueue_failed": ("Задачу не удалось передать в очередь.", "Redis, соединение с очередью и воркер."),
    "video.queue_full": ("Очередь монтажа заполнена.", "Количество активных задач и состояние воркера."),
    "video.one_in_flight": ("У пользователя уже есть выполняющаяся задача.", "Дождаться окончания текущего монтажа."),
    "api.no_balance": ("Недостаточно токенов для монтажа.", "Баланс и стоимость выбранной операции."),
    "api.no_balance_edit": ("Недостаточно токенов для новой версии.", "Баланс и стоимость перемонтажа."),
    "api.no_balance_cover": ("Недостаточно токенов для обложки.", "Баланс и стоимость обложки."),
    "api.pay_failed": ("Платёжная система не смогла создать счёт.", "Доступность платёжного API и ответ провайдера в логах."),
    "declined": ("WATA отклонила попытку оплаты; точный код не предоставлен.",
                 "Статус в кабинете WATA; если ссылка действует, клиент может повторить оплату."),
    "mismatch": ("Сумма или валюта подтверждённого платежа не совпала с заказом.",
                 "Сверить операцию в кабинете WATA; не начислять токены до сверки."),
    "expired": ("Срок платёжной ссылки истёк без подтверждённой оплаты.",
                "Создать новую ссылку только после проверки отсутствия поздней оплаты."),
    # Fixed meanings from WATA's published error code reference.
    "wata.payment.tra_1005": ("Недопустимая сумма транзакции.", "Настройки суммы и лимиты терминала."),
    "wata.payment.tra_1006": ("Недопустимая валюта.", "Валюту заказа и терминала."),
    "wata.payment.tra_1013": ("Выбранный способ оплаты не подключён или не поддерживается терминалом.", "Настройки СБП в WATA."),
    "wata.payment.tra_1019": ("WATA не получила ожидаемый ответ предоплатного вебхука.", "Настройки предоплатного вебхука терминала и его доступность."),
    "wata.payment.tra_2002": ("Недостаточно средств для платежа.", "Клиенту проверить доступный баланс."),
    "wata.payment.tra_2004": ("Платёж отклонён проверкой безопасности.", "Уточнить у WATA или банка; не обходить ограничения."),
    "wata.payment.tra_2006": ("Банк-эмитент отклонил операцию.", "Клиенту обратиться в свой банк."),
    "wata.payment.tra_2009": ("Платёжная сеть отклонила операцию или неверен CVV.", "Уточнить у WATA согласно фактическому методу оплаты."),
    "wata.payment.tra_2012": ("Плательщик отказался от операции.", "Если хочет оплатить, повторить попытку."),
    "wata.payment.tra_2013": ("Некорректно сформирована операция на стороне эквайера.", "Сверить детали операции в WATA."),
    "wata.payment.tra_2020": ("Ограничение банка по карте.", "Клиенту уточнить ограничение у банка."),
    "wata.payment.tra_2021": ("Банк не разрешил операцию.", "Клиенту уточнить причину у банка."),
    "wata.payment.tra_2022": ("Превышен лимит суммы операции.", "Уточнить лимит банка."),
    "wata.payment.tra_2024": ("Превышен лимит операций.", "Уточнить лимит банка."),
    "wata.payment.tra_2999": ("WATA не смогла провести платёж; более конкретная причина не указана.",
                              "Детали операции в кабинете WATA или поддержка провайдера."),
    "api.resend_failed": ("Telegram не принял повторную отправку результата.", "Доступ бота к чату и доступность Telegram."),
    "trial_preview_failed": ("Не удалось создать версию с водяным знаком.", "FFmpeg, шрифт и рабочий том."),
    "render_disk_full": ("На рабочем томе закончилось место при перемонтаже.", "Свободное место и рабочие файлы."),
    "render_timeout": ("Перемонтаж превысил тайм-аут.", "Нагрузку и этапы воркера в логах."),
    "render_process_error": ("Внешний процесс перемонтажа завершился ошибкой.", "Журнал FFmpeg/Remotion по ID задачи."),
    "render_memory": ("Недостаточно памяти при перемонтаже.", "RAM и лимиты контейнера."),
    "render_connection": ("Соединение с сервисом перемонтажа прервалось.", "Доступность хранилища и зависимых сервисов."),
    "worker_lost": ("Воркер перестал подтверждать работу задачи.", "Heartbeat, память, перезапуск воркера и отдельное событие возврата."),
    "source_lost": ("Исходник недоступен для обработки.", "Хранилище и наличие исходного файла."),
    "edit_music_lost": ("Аудио редактора недоступно.", "Хранилище аудио; повторная загрузка."),
    "too_short": ("Видео короче установленного минимума.", "Длительность исходника и настройки лимитов."),
    "too_long": ("Видео длиннее установленного максимума.", "Длительность исходника и настройки лимитов."),
    "long_video_size": ("Длинный ролик превышает лимит 120 МиБ на исходники.", "Общий размер и длительность исходников."),
    "long_video_format": ("Длинный ролик не соответствует профилю 1080p/30 fps.", "Разрешение и частота кадров исходников."),
    "long_video_space": ("Недостаточно свободного места для длинного ролика.", "Рабочее место и резерв диска 500 МиБ."),
    "no_audio": ("В исходнике отсутствует звуковая дорожка.", "Наличие аудиопотока."),
    "no_speech": ("Речь не распознана.", "Качество звука, речь, настройки ASR."),
    "bot_not_admin": ("Бот не администратор канала.", "Права бота в канале."),
    "membership_forbidden": ("Telegram запретил проверку подписки.", "Доступ бота к участникам канала."),
    "chat_not_found": ("Telegram не нашёл канал.", "Настройки ID и доступ бота."),
    "telegram_bad_request": ("Telegram отклонил запрос проверки подписки.", "Конфигурацию проверки."),
    "rate_limited": ("Telegram ограничил частоту запросов.", "Повторить позднее."),
    "network": ("Сбой связи с Telegram при проверке подписки.", "Доступность Bot API."),
    "not_member": ("Подписка не подтверждена.", "Статус подписки пользователя."),
    "disabled": ("Награда за подписку отключена.", "Флаг функции."),
    "unavailable": ("Проверка подписки недоступна.", "Состояние Telegram и базы."),
    "unsupported_language": ("Распознанный язык не поддерживается субтитрами.", "Язык речи и поддерживаемые письменности."),
    "edl_missing": ("Монтажный лист не найден.", "Сохранение результата предыдущего монтажа."),
    "edl_invalid": ("Не удалось сформировать корректный монтажный лист.", "План монтажа, распознавание и ответ модели."),
    "cut_broken": ("Нарезка не завершилась, исходник мог быть повреждён.", "Декодирование и нарезку FFmpeg."),
    "crop_broken": ("Кадрирование прервалось, исходник мог быть повреждён.", "Декодирование, кадрирование и FFmpeg."),
}


@dataclass(frozen=True)
class FailureInfo:
    stage: str | None = None
    progress: float | None = None
    diagnostic: str | None = None
    language: str | None = None


# Only the detector's language code from the exact JobError template is used.
_LANGUAGE_NAMES = {
    "zh": "китайский", "cmn": "китайский (мандарин)", "yue": "кантонский",
    "ja": "японский", "ko": "корейский", "ar": "арабский", "th": "тайский",
    "hi": "хинди", "bn": "бенгальский", "he": "иврит", "fa": "персидский",
    "ur": "урду", "ta": "тамильский", "te": "телугу", "mr": "маратхи",
    "gu": "гуджарати", "kn": "каннада", "ml": "малаялам", "pa": "панджаби",
    "ne": "непальский", "si": "сингальский", "my": "бирманский",
    "km": "кхмерский", "lo": "лаосский", "ka": "грузинский", "hy": "армянский",
    "am": "амхарский", "el": "греческий", "yi": "идиш", "ru": "русский",
    "en": "английский", "vi": "вьетнамский", "uk": "украинский", "kk": "казахский",
    "uz": "узбекский", "tr": "турецкий", "de": "немецкий", "fr": "французский",
    "es": "испанский", "pt": "португальский", "it": "итальянский",
}


def detected_language(error: str | None) -> str | None:
    if not isinstance(error, str):
        return None
    match = re.match(r"^Язык ролика \(([A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,2}|\?)\) не поддерживается:", error)
    if not match:
        return None
    code = match.group(1).lower()
    if code == "?":
        return "не определён"
    name = _LANGUAGE_NAMES.get(code.split("-")[0])
    return f"{code} — {name}" if name else code


def safe_exception_diagnostic(error: str | None) -> str | None:
    """Translate known signatures to fixed labels. Never return raw text."""
    if not isinstance(error, str):
        return None
    # ProcError is our subprocess wrapper. Only known executable names and
    # numeric exit codes are extracted; stderr itself is never displayed.
    match = re.match(r"^ProcError: (ffmpeg|ffprobe) завершился с кодом (-?[0-9]{1,10})(?:\b|$)", error)
    if match:
        result = f"{match.group(1)}: ненулевой код выхода {match.group(2)}"
        for signature, detail in (
            ("No space left on device", "не хватило места на диске"),
            ("Could not find tag for codec", "не удалось упаковать дорожку в контейнер"),
            ("Invalid data found when processing input", "невалидные входные медиаданные"),
            ("Cannot allocate memory", "не удалось выделить память"),
        ):
            if signature in error:
                return f"{result}; {detail}"
        return result
    if re.match(r"^OSError: \[Errno 28\]", error):
        return "ОС: ENOSPC (на диске не осталось места)"
    known = {
        "FileNotFoundError": "Файл не найден",
        "PermissionError": "Недостаточно прав на файл или ресурс",
        "TimeoutError": "Истёк тайм-аут операции",
        "ReadTimeout": "Истёк тайм-аут чтения",
        "ConnectTimeout": "Истёк тайм-аут соединения",
        "ConnectionRefusedError": "Соединение отклонено",
        "ConnectionError": "Ошибка соединения",
        "ConnectError": "Ошибка установления соединения",
        "MemoryError": "Не удалось выделить память",
        "CalledProcessError": "Внешний процесс завершился с ошибкой",
        "ProcError": "Внешний процесс завершился с ошибкой",
        "RuntimeError": "Необработанная ошибка выполнения",
        "ValueError": "Неожиданное значение на этапе обработки",
        "TypeError": "Неожиданный тип данных на этапе обработки",
    }
    exception_type = error.partition(":")[0]
    return known.get(exception_type)


def job_failure_info(stage: str | None, progress: float | None, error: str | None) -> FailureInfo:
    title = stage_title(stage, "ru")
    if title is None and stage in {v.get("ru") for k, v in TEXTS.items() if k.startswith("stage.")}:
        title = stage
    if progress is None or not isinstance(progress, (int, float)) or not math.isfinite(progress) or not 0 <= progress <= 1:
        progress = None
    return FailureInfo(title, progress, safe_exception_diagnostic(error), detected_language(error))


def error_detail_lines(code: str | None, http_status: int | None = None,
                       info: FailureInfo | None = None) -> list[str]:
    lines = []
    if info and (info.stage or info.progress is not None):
        stage = info.stage or "не определён"
        progress = f" · прогресс {info.progress:.0%}" if info.progress is not None else ""
        lines.append(f"Этап: {stage}{progress}")
    reason, check = _ERROR_REASONS.get(code or "", (None, None))
    if reason is None and code and code != "failed":
        entry = TEXTS.get(code) or TEXTS.get(f"err.{code}")
        translated = entry.get("ru") if entry else None
        if translated and "{" not in translated and "}" not in translated:
            reason = translated
    if reason is None:
        reason = "Внутренняя ошибка сервера; точная причина требует проверки." if http_status and http_status >= 500 else "Точная причина не классифицирована."
    if code == "unsupported_language":
        lines.append(f"Распознанный язык: {info.language if info and info.language else 'не определён (код не сохранился)'}")
    if info and info.diagnostic:
        lines.append(f"Диагностика: {info.diagnostic}")
    lines.append(f"Причина: {reason}")
    lines.append(f"Проверить: {check or 'подробный серверный лог по ID задачи или события.'}")
    return [html.escape(line) for line in lines]


def failure_text(job: Job, user: User | None, failed: int) -> str:
    what = {"video": "Ролик", "cover": "Обложка"}.get(job.kind, html.escape(job.kind))
    if job.version > 1:
        what += f" (версия {job.version} из редактора)"
    lines = [f"❌ <b>{what} не собрался</b>", who(job.user_id, user and user.first_name, user and user.username)]
    info = job_failure_info(job.stage, job.progress, job.error)
    if job.source_duration or job.source_size:
        size = f"{job.source_size / 1e6:.0f} МБ" if job.source_size else "?"
        length = f"{job.source_duration:.0f} с" if job.source_duration else "?"
        lines.append(f"Исходник: {length}, {size}")
    if failed > 1:
        lines.append(f"⚠ У этого человека за неделю упало уже {failed}")
    lines.append(f"Код: {html.escape(job.error_code or '?')} · <code>{job.id}</code>")
    lines.extend(error_detail_lines(job.error_code, info=info))
    return "\n".join(lines)


# ------------------------------------------------------------------ выборка


async def new_users(since: datetime, until: datetime) -> list[tuple[datetime, str]]:
    async with repo.session() as s:
        rows = (await s.execute(
            select(User).where(User.created_at > since, User.created_at <= until)
            .order_by(User.created_at).limit(BATCH)
        )).scalars().all()
        out = []
        for user in rows:
            total = await s.scalar(select(func.count()).select_from(User)
                                   .where(User.created_at <= user.created_at))
            out.append((user.created_at, registration_text(user, total or 0)))
        return out


async def new_payments(since: datetime, until: datetime) -> list[tuple[datetime, str]]:
    async with repo.session() as s:
        rows = (await s.execute(
            select(Payment).where(Payment.created_at > since, Payment.created_at <= until)
            .order_by(Payment.created_at).limit(BATCH)
        )).scalars().all()
        out = []
        for payment in rows:
            user = await s.get(User, payment.user_id)
            count = await s.scalar(
                select(func.count()).select_from(Payment)
                .where(Payment.user_id == payment.user_id, Payment.created_at <= payment.created_at)
            )
            out.append((payment.created_at, payment_text(payment, user, count or 1)))
        return out


async def new_failures(since: datetime, until: datetime) -> list[tuple[datetime, str]]:
    async with repo.session() as s:
        rows = (await s.execute(
            select(Job).where(
                Job.status == JobStatus.FAILED,
                Job.finished_at > since, Job.finished_at <= until,
            ).order_by(Job.finished_at).limit(BATCH)
        )).scalars().all()
        out = []
        for job in rows:
            user = await s.get(User, job.user_id)
            failed = await s.scalar(
                select(func.count()).select_from(Job).where(
                    Job.user_id == job.user_id, Job.status == JobStatus.FAILED,
                    Job.finished_at > job.finished_at - timedelta(days=7),
                    Job.finished_at <= job.finished_at,
                )
            )
            out.append((job.finished_at, failure_text(job, user, failed or 1)))
        return out


# ------------------------------------------------------------------ отправка


async def poll_once(bot: Bot, *, path: Path = STATE_FILE, now: datetime | None = None) -> int:
    """Отослать всё накопившееся. Отметка сдвигается после КАЖДОГО ушедшего
    сообщения: сбой Telegram оставляет остаток на следующий проход."""
    state = load_state(path)
    if state is None:
        return 0
    until = (now or datetime.now(timezone.utc)) - SETTLE
    if state.failures_since is None:
        # Файл старше уведомлений о сбоях: прошлые сбои в группу не вываливаем.
        state.failures_since = until
        save_state(state, path)
    sent = 0
    for field, fetch in (
        ("payments_since", new_payments), ("users_since", new_users), ("failures_since", new_failures),
    ):
        for created_at, text in await fetch(getattr(state, field), until):
            if sent:
                await asyncio.sleep(PAUSE_S)
            try:
                await bot.send_message(state.chat_id, text)
            except TelegramMigrateToChat as e:
                # Группу сделали супергруппой — у неё новый id.
                state.chat_id = e.migrate_to_chat_id
                save_state(state, path)
                await bot.send_message(state.chat_id, text)
            # Пока слали, группу могли сменить через /notify — её не затираем.
            current = load_state(path)
            if current is None or current.chat_id != state.chat_id:
                return sent + 1
            setattr(state, field, created_at)
            save_state(state, path)
            sent += 1
    return sent


# Keep operational records separate from the legacy timestamp cursors. The DB
# outbox marks rows only after send; concurrent same-timestamp events are safe.
# Batches reduce Telegram traffic without collapsing any individual event.
ACTIVITY_BATCH = 10
_ACTIVITY_LABELS = {
    "start": "Открыл бота", "help": "Справка", "language": "Язык", "preset": "Пресет",
    "balance": "Баланс", "videos": "История роликов", "referral": "Реферальная программа",
    "support": "Поддержка", "channel": "Канал", "stats": "Статистика",
    "message": "Сообщение (без текста)", "callback": "Нажатие кнопки",
    "video_upload": "Получено видео в чате", "file_upload": "Получен файл в чате",
    "video_note_upload": "Получено видеосообщение", "photo": "Получено изображение",
    "audio": "Получено аудио", "voice": "Получено голосовое",
    "invoice": "Запрос платежа", "payment": "Получен сигнал оплаты",
    "channel_reward": "Проверка подписки / награда +23",
    "open_app": "Открыл Mini App", "upload_start": "Начал загрузку видео",
    "upload_finish": "Завершил загрузку / запросил монтаж", "upload_cancel": "Отменил загрузку",
    "upload_chunk_error": "Сбой загрузки части", "music": "Запрос музыки",
    "send_video": "Повторная отправка результата", "open_editor": "Открыл редактор",
    "edit_video": "Запрос новой версии", "music_upload": "Загрузка музыки",
    "wish": "Изменение пожеланий", "edit_media": "Медиа редактора", "cover": "Запрос обложки",
    "settings": "Настройки", "partner": "Партнёрство", "payment_history": "История оплат",
    "wata_order": "Запрос платежа СБП", "wata_status": "Состояние платежа СБП",
    "wata_decline": "Попытка платежа отклонена WATA",
    "job_created": "Задача создана", "source_stored": "Видео загружено в хранилище",
    "job_running": "Монтаж запущен", "job_done": "Видео сгенерировано",
    "job_failed": "Задача завершилась ошибкой", "job_cancelled": "Задача отменена",
    "job_delivered": "Готовый результат доставлен", "job_refund": "Токены возвращены",
    "rerender": "Запрос перемонтажа", "rerender_running": "Перемонтаж запущен",
    "rerender_done": "Перемонтаж завершён", "rerender_failed": "Ошибка перемонтажа",
}
_ACTIVITY_OUTCOMES = {
    "attempt": "попытка", "handled": "обработано", "accepted": "принято",
    "rejected": "отказ", "failed": "ошибка", "done": "готово", "started": "запуск",
    "cancelled": "отменено", "refunded": "возврат",
}


def prepare_activity_state(path: Path = STATE_FILE, now: datetime | None = None) -> None:
    """Initialize the legacy file before accepting new chat/Mini App actions."""
    ensure_state(path=path, now=now)
    state = load_state(path)
    if state is not None and state.activity_since is None:
        state.activity_since = now or datetime.now(timezone.utc)
        save_state(state, path)


async def activity_usernames(events: list[ActivityEvent]) -> dict[int, str | None]:
    """Look up current public Telegram handles at delivery time, not in the ledger."""
    user_ids = {event.user_id for event in events}
    if not user_ids:
        return {}
    try:
        async with repo.session() as session:
            rows = await session.execute(select(User.id, User.username).where(User.id.in_(user_ids)))
            return dict(rows.all())
    except Exception as exc:
        # A username lookup is optional; never delay an event over a missing handle.
        log.warning("activity username lookup failed: %s", type(exc).__name__)
        return {}


async def activity_job_failures(events: list[ActivityEvent]) -> dict[tuple[object, int], FailureInfo]:
    # A rerender uses an old completed job: do not attach its unrelated stage.
    pairs = {(event.reference_id, event.user_id) for event in events
             if event.action == "job_failed" and event.reference_id is not None}
    if not pairs:
        return {}
    try:
        async with repo.session() as session:
            rows = await session.execute(select(Job.id, Job.user_id, Job.stage, Job.progress, Job.error)
                                         .where(Job.id.in_({job_id for job_id, _ in pairs})))
            return {(job_id, user_id): job_failure_info(stage, progress, error)
                    for job_id, user_id, stage, progress, error in rows
                    if (job_id, user_id) in pairs}
    except Exception as exc:
        log.warning("activity failure context lookup failed: %s", type(exc).__name__)
        return {}


def activity_text(event: ActivityEvent, username: str | None = None,
                  failure: FailureInfo | None = None) -> str:
    label = _ACTIVITY_LABELS.get(event.action, "Действие")
    if event.action == "job_done" and event.kind == "cover":
        label = "Обложка сгенерирована"
    outcome = _ACTIVITY_OUTCOMES.get(event.outcome, "событие")
    icon = "❌" if event.outcome in ("failed", "rejected") else "•"
    # Telegram usernames contain only letters, digits and underscores. Invalid or
    # absent handles fall back to ID; never interpolate arbitrary profile text.
    handle = f"@{username} · " if isinstance(username, str) and re.fullmatch(r"[A-Za-z0-9_]{1,32}", username) else ""
    lines = [
        f"{icon} <b>{html.escape(label)}</b> · {html.escape(outcome)}",
        f"UTC {event.created_at.strftime('%H:%M:%S')} · {handle}ID <code>{int(event.user_id)}</code>"
        f" · {html.escape(event.source)} · событие <code>{str(event.id)[:12]}</code>",
    ]
    details = []
    if event.reference_id:
        reference_label = "ID заказа" if event.action.startswith("wata_") else "ID задачи/файла"
        details.append(f"{reference_label} <code>{event.reference_id}</code>")
    if event.kind == "cover":
        details.append("обложка")
    if event.version:
        details.append(f"версия {event.version}")
    if event.size_bytes is not None:
        details.append(f"исходник {event.size_bytes / 1e6:.1f} МБ")
    if event.duration_s is not None:
        details.append(f"{event.duration_s:.1f} с")
    if event.http_status is not None:
        details.append(f"HTTP {event.http_status}")
    if event.error_code:
        code = event.error_code
        match = re.fullmatch(r"wata\.([a-z][a-z0-9]{1,20})\.([a-z]{2,10}_[0-9]{1,8})", code)
        if match:
            code = f"WATA {match.group(1).capitalize()}:{match.group(2).upper()}"
        details.append(html.escape(code))
    if details:
        lines.append(" · ".join(details))
    if event.outcome in ("failed", "rejected"):
        lines.extend(error_detail_lines(event.error_code, event.http_status, failure))
    return "\n".join(lines)


async def poll_activity(bot: Bot, *, path: Path = STATE_FILE, now: datetime | None = None) -> int:
    state = load_state(path)
    if state is None:
        return 0
    if state.activity_since is None:
        # An upgrade or /notify group change must not dump the historical ledger.
        state.activity_since = now or datetime.now(timezone.utc)
        save_state(state, path)
    events = await audit.pending(since=state.activity_since, limit=ACTIVITY_BATCH)
    if not events:
        return 0
    current = load_state(path)
    if current is None or current.chat_id != state.chat_id or current.activity_since != state.activity_since:
        return 0
    usernames = await activity_usernames(events)
    failures = await activity_job_failures(events)
    # A group change during the lookups must not publish events to the old group.
    current = load_state(path)
    if current is None or current.chat_id != state.chat_id or current.activity_since != state.activity_since:
        return 0
    text = "📋 <b>Действия Cliply</b>"
    included = []
    # Longer reports must stay below Telegram's 4096-character limit.
    # Publish only the events actually included; the remainder stays pending.
    for event in events:
        entry = "\n\n" + activity_text(event, usernames.get(event.user_id),
                                         failures.get((event.reference_id, event.user_id)))
        if included and len((text + entry).encode("utf-16-le")) // 2 > 3500:
            break
        text += entry
        included.append(event)
    try:
        await bot.send_message(state.chat_id, text)
    except TelegramMigrateToChat as exc:
        current = load_state(path)
        if current is None or current.chat_id != state.chat_id:
            return 0
        current.chat_id = exc.migrate_to_chat_id
        save_state(current, path)
        await bot.send_message(current.chat_id, text)
    # At-least-once delivery on crash between Telegram and database write;
    # individual event IDs let the operators identify duplicates.
    await audit.published([event.id for event in included])
    return len(included)


async def run(bot: Bot) -> None:
    menu_tried = False
    purge_after = 0.0
    while True:
        try:
            prepare_activity_state()
            if not menu_tried:
                menu_tried = True
                state = load_state()
                if state is not None:
                    await show_menu(bot, state.chat_id)
            tick = asyncio.get_running_loop().time()
            if tick >= purge_after:
                try:
                    await audit.purge()
                    purge_after = tick + 3600
                except Exception as exc:
                    log.warning("операционный журнал: срок хранения не обновлён (%s)", type(exc).__name__)
            sent = await poll_once(bot)
            if sent:
                await asyncio.sleep(PAUSE_S)
            await poll_activity(bot)
        except Exception as e:  # noqa: BLE001 — уведомления не повод ронять бота
            log.warning("уведомления не ушли: %s", e)
        await asyncio.sleep(POLL_S)


# ------------------------------------------------------------------ команды в группе


@router.message(Command("notify"))
async def on_notify(message: Message) -> None:
    user = message.from_user
    if user is None or user.id not in settings.admin_ids:
        # Анонимный админ группы приходит не своим id — подсказываем.
        await message.answer(
            "Подключить уведомления может только владелец бота. "
            "Если вы владелец, выключите в группе анонимность администратора и повторите."
        )
        return
    state = load_state()
    if state is None or state.chat_id != message.chat.id:
        now = datetime.now(timezone.utc)
        # Отсчёт с этой минуты: прошлые регистрации в группу не вываливаем.
        save_state(State(message.chat.id, users_since=now, payments_since=now, activity_since=now))
        log.info("уведомления: группа %s, подключил %s", message.chat.id, user.id)
    await show_menu(message.bot, message.chat.id)
    await message.answer(
        "✅ Буду писать сюда о регистрациях, оплатах и технических действиях (без файлов и текста).\n"
        "Группа должна быть закрытой для посторонних; включите автоудаление сообщений через 7 дней.\n"
        "Цифры по запросу: /stats · /regs · /pays · /videos"
    )


# Группа, которой уже показан список команд: Telegram хранит его сам, слать
# повторно незачем.
_menu_chat: int | None = None


async def show_menu(bot: Bot, chat_id: int) -> None:
    """Подсказка команд по «/» — только в группе уведомлений, не в личных чатах."""
    global _menu_chat
    if _menu_chat == chat_id:
        return
    try:
        await bot.set_my_commands(
            [BotCommand(command=name, description=text) for name, text in stats.COMMANDS.items()],
            scope=BotCommandScopeChat(chat_id=chat_id),
        )
    except TelegramAPIError as e:
        # Бота ещё не добавили в группу — попробуем при первой же команде оттуда.
        log.info("уведомления: список команд группе %s не поставлен: %s", chat_id, e)
        return
    _menu_chat = chat_id


@router.message(F.migrate_to_chat_id)
async def on_migrate(message: Message) -> None:
    """Группу сделали супергруппой: у неё новый id, иначе команды там замолчат."""
    state = load_state()
    if state is not None and state.chat_id == message.chat.id:
        state.chat_id = message.migrate_to_chat_id
        save_state(state)
        log.info("уведомления: группа переехала в %s", state.chat_id)


@router.message(Command(*stats.COMMANDS))
async def on_stats(message: Message, command: CommandObject) -> None:
    """Цифры видит только группа уведомлений: в чужой группе бот молчит."""
    state = load_state()
    if state is None or state.chat_id != message.chat.id:
        return
    try:
        text = await stats.report(command.command)
    except Exception:  # noqa: BLE001 — молчание в ответ на команду хуже ошибки
        log.exception("уведомления: /%s не посчиталась", command.command)
        text = "⚠ Не получилось посчитать: база не ответила. Попробуйте ещё раз."
    await message.answer(text)
    await show_menu(message.bot, message.chat.id)


@router.message()
async def ignore_group(message: Message) -> None:
    """В группах бот больше ни на что не отвечает."""
