"""Группа уведомлений: новые регистрации и успешные оплаты.

Группа владельца зашита в `DEFAULT_CHAT_ID`, бота в неё добавляют руками.
Переехать в другую — написать там `/notify` (только владельцы из `ADMIN_IDS`).
В этой же группе бот отвечает на `/stats`, `/regs`, `/pays`, `/videos` — цифры
за сегодня, вчера, неделю, месяц и всё время (`src/bot/stats.py`).
Бот сам раз в несколько секунд берёт из базы новых
пользователей и новые оплаты. Опрос, а не вызов из мест регистрации и оплаты:
пользователя заводят полдюжины обработчиков и Mini App, оплата приходит звёздами
и через WATA, а таблицы `users` и `payments` видят всё это сразу.

Куда слать и до какого места уже отослано — в файле `data/notify.json`: он
переживает перезапуск и выкладку (`update.sh` папку `data/` не трогает).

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
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramMigrateToChat
from aiogram.filters import Command, CommandObject
from aiogram.types import BotCommand, BotCommandScopeChat, Message
from sqlalchemy import func, select

from src.bot import stats
from src.core.config import REPO_ROOT, settings
from src.db import repo
from src.db.models import Job, JobStatus, Payment, User

log = logging.getLogger(__name__)
router = Router(name="notify")
router.message.filter(F.chat.type != "private")

STATE_FILE = REPO_ROOT / "data" / "notify.json"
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


def load_state(path: Path = STATE_FILE) -> State | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        failures = raw.get("failures_since")
        return State(
            int(raw["chat_id"]),
            datetime.fromisoformat(raw["users_since"]),
            datetime.fromisoformat(raw["payments_since"]),
            datetime.fromisoformat(failures) if failures else None,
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
        }),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def ensure_state(path: Path = STATE_FILE, now: datetime | None = None) -> None:
    """Первый запуск: слать в группу владельца, начиная с этой минуты."""
    if path.exists():
        return
    now = now or datetime.now(timezone.utc)
    save_state(State(DEFAULT_CHAT_ID, users_since=now, payments_since=now), path)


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


# Сколько строк ошибки показывать: первая называет, что упало, последние —
# почему (у ffmpeg причина в конце вывода, а между ними — перечень дорожек).
ERROR_HEAD, ERROR_TAIL, ERROR_LINE = 1, 4, 200


def error_excerpt(error: str | None) -> str:
    lines = [line.strip() for line in (error or "").splitlines() if line.strip()]
    if len(lines) > ERROR_HEAD + ERROR_TAIL:
        lines = [*lines[:ERROR_HEAD], "…", *lines[-ERROR_TAIL:]]
    return "\n".join(line[:ERROR_LINE] for line in lines)


def failure_text(job: Job, user: User | None, failed: int) -> str:
    what = {"video": "Ролик", "cover": "Обложка"}.get(job.kind, html.escape(job.kind))
    if job.version > 1:
        what += f" (версия {job.version} из редактора)"
    lines = [f"❌ <b>{what} не собрался</b>", who(job.user_id, user and user.first_name, user and user.username)]
    if job.stage:
        lines.append(f"Этап: {html.escape(job.stage)}")
    if job.source_duration or job.source_size:
        size = f"{job.source_size / 1e6:.0f} МБ" if job.source_size else "?"
        length = f"{job.source_duration:.0f} с" if job.source_duration else "?"
        lines.append(f"Исходник: {length}, {size}")
    if failed > 1:
        lines.append(f"⚠ У этого человека за неделю упало уже {failed}")
    lines.append(f"Код: {html.escape(job.error_code or '?')} · <code>{job.id}</code>")
    excerpt = error_excerpt(job.error)
    if excerpt:
        lines.append(f"<pre>{html.escape(excerpt)}</pre>")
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


async def run(bot: Bot) -> None:
    menu_tried = False
    while True:
        try:
            ensure_state()
            if not menu_tried:
                menu_tried = True
                state = load_state()
                if state is not None:
                    await show_menu(bot, state.chat_id)
            await poll_once(bot)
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
        save_state(State(message.chat.id, users_since=now, payments_since=now))
        log.info("уведомления: группа %s, подключил %s", message.chat.id, user.id)
    await show_menu(message.bot, message.chat.id)
    await message.answer(
        "✅ Буду писать сюда о новых регистрациях и успешных оплатах.\n"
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
