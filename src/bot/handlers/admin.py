"""Private Telegram admin panel."""

from __future__ import annotations

from html import escape
from datetime import datetime
import time
import uuid

from aiogram import Bot, F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, Filter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from src.bot import stats
from src.core import erasure_gate
from src.core.config import settings
from src.db import admin, erasure, repo
from src.db.models import User

router = Router(name="admin")


class PrivateAdmin(Filter):
    async def __call__(self, event: Message | CallbackQuery) -> bool:
        message = event.message if isinstance(event, CallbackQuery) else event
        return (
            isinstance(message, Message)
            and message.chat.type == ChatType.PRIVATE
            and event.from_user is not None
            and message.chat.id == event.from_user.id
            and event.from_user.id in settings.admin_ids
        )


router.message.filter(PrivateAdmin())
router.callback_query.filter(PrivateAdmin())


class AdminNav(CallbackData, prefix="adm"):
    action: str
    value: int = 0


class EraseConfirm(CallbackData, prefix="erase"):
    nonce: str


class AdminInput(StatesGroup):
    grant = State()
    message = State()
    erase = State()


def _button(keyboard: InlineKeyboardBuilder, text: str, action: str, value: int = 0) -> None:
    keyboard.button(text=text, callback_data=AdminNav(action=action, value=value))


def _home() -> tuple[str, InlineKeyboardMarkup]:
    keyboard = InlineKeyboardBuilder()
    _button(keyboard, "Пользователи", "users")
    _button(keyboard, "Аналитика", "stats")
    _button(keyboard, "Журнал действий", "audit")
    keyboard.adjust(1)
    return "<b>Админка ClipLy</b>\nПоиск пользователя: <code>/admin ID</code> или <code>/admin @username</code>.", keyboard.as_markup()


def _label(user: User) -> str:
    return user.first_name or (f"@{user.username}" if user.username else str(user.id))


async def _users(cursor: int = 0, *, newer: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    page = await admin.list_users(cursor or None, newer=newer)
    keyboard = InlineKeyboardBuilder()
    for user in page.users:
        prefix = "⛔ " if user.is_blocked else ""
        _button(keyboard, prefix + _label(user)[:44] + f" · {user.id}", "user", user.id)
    keyboard.adjust(1)
    if page.users:
        arrows = InlineKeyboardBuilder()
        if page.has_newer:
            _button(arrows, "← Назад", "newer", page.users[0].id)
        if page.has_older:
            _button(arrows, "Дальше →", "older", page.users[-1].id)
        keyboard.attach(arrows)
    back = InlineKeyboardBuilder()
    _button(back, "В админку", "home")
    keyboard.attach(back)
    text = "<b>Пользователи</b>\nВыбери карточку." if page.users else "<b>Пользователи</b>\nСписок пока пуст."
    return text, keyboard.as_markup()


async def _card(user: User) -> tuple[str, InlineKeyboardMarkup]:
    done, active, payments = await admin.user_activity(user.id)
    username = f" · @{escape(user.username)}" if user.first_name and user.username else ""
    blocked = "заблокирован" if user.is_blocked else "активен"
    role = " · админ" if user.id in settings.admin_ids else ""
    text = (
        f"<b>{escape(_label(user))}</b>{username}\n"
        f"ID: <code>{user.id}</code> · {blocked}{role}\n"
        f"Баланс: <b>{stats.num(user.balance)}</b> токенов\n"
        f"Готовых задач: {done} · В работе: {active} · Оплат: {payments}\n"
        f"Регистрация: {user.created_at.astimezone(stats.MSK):%d.%m.%Y}\n"
        f"Последняя активность: {user.last_seen_at.astimezone(stats.MSK):%d.%m.%Y %H:%M} МСК"
    )
    keyboard = InlineKeyboardBuilder()
    _button(keyboard, "Выдать токены", "grant", user.id)
    _button(keyboard, "Написать лично", "message", user.id)
    if user.id not in settings.admin_ids:
        _button(keyboard, "Разблокировать" if user.is_blocked else "Заблокировать",
                "unblock" if user.is_blocked else "block", user.id)
        if settings.admin_erasure_enabled:
            _button(keyboard, "Удалить данные", "erase", user.id)
    _button(keyboard, "Пользователи", "users")
    keyboard.adjust(1)
    return text, keyboard.as_markup()


async def _analytics(section: str) -> tuple[str, InlineKeyboardMarkup]:
    if section == "costs":
        rows = await repo.cost_report(days=7)
        details = [f"{escape(str(row['prompt']))}: {row['calls']} запросов · ${float(row['cost_usd'] or 0):.3f}"
                   for row in rows]
        total = sum(float(row['cost_usd'] or 0) for row in rows)
        text = "\n".join(["<b>Расходы ИИ за 7 дней</b>", f"Всего: ${total:.3f}", *details])
    elif section == "funnel":
        lines = await stats.funnel_lines("ru")
        text = "\n".join(lines).lstrip() if lines else "Воронка сейчас недоступна."
    else:
        text = await stats.report(section, with_commands=False)
        if section == "stats":
            running, queued = await stats.in_work()
            blocked, granted = await admin.counters()
            text += f"\n\nМонтаж: {running} · В очереди: {queued}"
            text += f"\nЗаблокировано: {blocked} · Выдано вручную: {stats.num(granted)} токенов"
    keyboard = InlineKeyboardBuilder()
    for label, action in (("Сводка", "stats"), ("Регистрации", "regs"), ("Оплаты", "pays"),
                          ("Ролики", "videos"), ("Воронка", "funnel"), ("Расходы ИИ", "costs"),
                          ("В админку", "home")):
        _button(keyboard, label, action)
    keyboard.adjust(2)
    return text, keyboard.as_markup()


async def _audit() -> tuple[str, InlineKeyboardMarkup]:
    labels = {"grant": "Токены", "message": "Личное сообщение", "block": "Блокировка", "unblock": "Разблокировка"}
    outcomes = {"pending": "нет результата", "sent": "отправлено", "rejected": "отклонено",
                "unconfirmed": "не подтверждено"}
    lines = ["<b>Последние действия админов</b>"]
    for entry in await admin.recent_actions():
        label = labels[entry.action]
        if entry.action == "grant":
            label += f" +{stats.num(entry.tokens)}"
        elif entry.outcome:
            label += f": {outcomes[entry.outcome]}"
        lines.append(f"{entry.created_at.astimezone(stats.MSK):%d.%m %H:%M} · {label}\n"
                     f"<code>{entry.actor_id}</code> → <code>{entry.user_id}</code>")
    keyboard = InlineKeyboardBuilder()
    _button(keyboard, "В админку", "home")
    return "\n\n".join(lines) if len(lines) > 1 else f"{lines[0]}\nПока пусто.", keyboard.as_markup()


@router.message(Command("admin"))
async def open_admin(message: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    if query := (command.args or "").strip():
        user = await admin.find_user(query)
        if user is None:
            await message.answer("Пользователь не найден.", parse_mode=None)
            return
        text, keyboard = await _card(user)
    else:
        text, keyboard = _home()
    await message.answer(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)


@router.callback_query(AdminNav.filter())
async def navigate(callback: CallbackQuery, callback_data: AdminNav, state: FSMContext) -> None:
    message = callback.message
    if not isinstance(message, Message):
        await callback.answer()
        return
    action, value = callback_data.action, callback_data.value
    await state.clear()
    if action == "home":
        text, keyboard = _home()
    elif action == "users" or (action in {"older", "newer"} and 0 < value < 2**63):
        text, keyboard = await _users(value, newer=action == "newer")
    elif action == "audit":
        text, keyboard = await _audit()
    elif action in {"stats", "regs", "pays", "videos", "funnel", "costs"}:
        await callback.answer()
        text, keyboard = await _analytics(action)
        await _edit(message, text, keyboard)
        return
    elif action == "erase" and 0 < value < 2**63:
        await callback.answer()
        await _erase_prompt(message, state, callback.from_user.id, value)
        return
    elif action in {"user", "grant", "message", "block", "unblock"} and 0 < value < 2**63:
        user = await repo.get_user(value)
        if user is None:
            await callback.answer("Пользователь не найден.", show_alert=True)
            return
        if action in {"grant", "message"}:
            await callback.answer()
            await _prompt(message, state, user, action)
            return
        if action in {"block", "unblock"}:
            if value in settings.admin_ids:
                await callback.answer("Администратора нельзя заблокировать из панели.", show_alert=True)
                return
            try:
                user.is_blocked = await admin.set_blocked(
                    value, action == "block", actor_id=callback.from_user.id,
                    request_id=f"callback:{callback.id}",
                )
            except admin.UserNotFound:
                await callback.answer("Пользователь не найден.", show_alert=True)
                return
        text, keyboard = await _card(user)
    else:
        await callback.answer()
        return
    await callback.answer()
    await _edit(message, text, keyboard)


async def _edit(message: Message, text: str, keyboard: InlineKeyboardMarkup) -> None:
    try:
        await message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error).lower():
            raise


async def _prompt(message: Message, state: FSMContext, user: User, action: str) -> None:
    instruction = "Введи количество токенов" if action == "grant" else "Введи текст личного сообщения"
    prompt = await message.answer(f"{instruction} для {_label(user)} (ID {user.id}).\nОтмена: /cancel.",
                                  reply_markup=ForceReply(), parse_mode=None)
    await state.set_data({"user_id": user.id, "prompt_id": prompt.message_id, "action": action})
    await state.set_state(AdminInput.grant if action == "grant" else AdminInput.message)


@router.message(Command("cancel"), AdminInput.grant)
@router.message(Command("cancel"), AdminInput.message)
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Действие отменено.", parse_mode=None)


@router.message(AdminInput.grant, F.text, ~F.text.startswith("/"))
@router.message(AdminInput.message, F.text, ~F.text.startswith("/"))
async def handle_reply(message: Message, bot: Bot, state: FSMContext) -> None:
    data = await state.get_data()
    reply = message.reply_to_message
    if not reply or reply.message_id != data.get("prompt_id") or not reply.from_user or reply.from_user.id != bot.id:
        await message.answer("Ответь на запрос админки или нажми /cancel.", parse_mode=None)
        return
    text = (message.text or "").strip()
    if not text:
        return
    actor_id = message.from_user.id
    user_id = data["user_id"]
    request_id = f"prompt:{message.chat.id}:{reply.message_id}"
    if data["action"] == "grant":
        if not text.isascii() or not text.isdecimal() or len(text) > 10 or not 0 < int(text) <= admin.MAX_BALANCE:
            await message.answer("Введи положительное целое число токенов.", parse_mode=None)
            return
        try:
            with erasure_gate.request(user_id) as allowed:
                if not allowed:
                    await message.answer("Удаление данных в процессе. Попробуй позже.", parse_mode=None)
                    return
                result = await admin.grant_tokens(user_id, int(text), actor_id=actor_id, request_id=request_id)
            result_text = (f"Выдано {stats.num(int(text))} токенов. Баланс: {stats.num(result.balance)}."
                           if result.applied else "Токены по этому запросу уже выданы.")
        except admin.UserNotFound:
            result_text = "Пользователь не найден."
        except admin.BalanceLimit:
            result_text = "После начисления баланс превысит допустимый предел."
        except ValueError:
            result_text = "Этот запрос уже обработан. Открой карточку для нового начисления."
    else:
        if len(text.encode("utf-16-le")) > 8192:
            await message.answer("Сообщение слишком длинное. Сократи текст и ответь ещё раз.", parse_mode=None)
            return
        result_text = await _send_message(bot, user_id, text, actor_id, request_id)
    await state.clear()
    keyboard = InlineKeyboardBuilder()
    _button(keyboard, "Открыть карточку", "user", user_id)
    await message.answer(result_text, reply_markup=keyboard.as_markup(), parse_mode=None)


async def _send_message(bot: Bot, user_id: int, text: str, actor_id: int, request_id: str) -> str:
    with erasure_gate.request(user_id) as allowed:
        if not allowed:
            return "Удаление данных в процессе. Сообщение не отправлено."
        return await _send_message_guarded(bot, user_id, text, actor_id, request_id)


async def _send_message_guarded(bot: Bot, user_id: int, text: str, actor_id: int, request_id: str) -> str:
    try:
        if not await admin.reserve_message(user_id, actor_id=actor_id, request_id=request_id):
            return "Этот запрос уже обработан. Повторно сообщение не отправляю."
    except admin.UserNotFound:
        return "Пользователь не найден."
    try:
        await bot.send_message(user_id, text, parse_mode=None)
    except (TelegramForbiddenError, TelegramBadRequest):
        await admin.message_outcome(request_id, "rejected")
        return "Не удалось отправить: у бота нет доступа к чату или Telegram отклонил сообщение."
    except TelegramAPIError:
        await admin.message_outcome(request_id, "unconfirmed")
        return "Telegram не подтвердил отправку. Автоматически не повторяю, чтобы не отправить дважды."
    await admin.message_outcome(request_id, "sent")
    return "Личное сообщение отправлено."


_ERASE_REASONS = {
    "admin": "Администраторов удалять нельзя.",
    "unauthorized": "Нет полномочий.",
    "missing": "Учетная запись уже отсутствует.",
    "changed": "Учетная запись изменилась. Открой новую карточку.",
    "busy": "Пользователь или воркер сейчас выполняет действие. Повтори позже.",
    "queue_unavailable": "Не удалось проверить очередь. Файлы не удалялись. Повтори позже.",
    "jobs": "Есть активные задачи либо ожидающие доставки результаты.",
    "worker_lease": "Воркер еще обрабатывает данные либо не подтвердил завершение после остановки. Удаление заблокировано до проверки воркера.",
    "payments": "Есть оплаты/счета или платежные следы. Удаление заблокировано для сохранения учета и защиты от повторного зачисления.",
    "referrals": "Есть партнерские или реферальные обязательства. Автоматическое удаление заблокировано.",
    "marketing": "Есть незавершенная попытка отправки уведомления. Повтори после завершения.",
    "shared_media": "Обнаружены связанные файлы другого аккаунта. Ничего не удалено из них.",
    "unsafe_storage": "Не удалось подтвердить безопасный путь к файлам. Удаление остановлено.",
    "remote_storage": "Удаленное хранилище не поддерживает безопасное полное удаление.",
    "versioned_storage": "Хранилище содержит версии файлов. Нужна отдельная процедура удаления версий.",
    "storage_failed": "Не удалось завершить удаление файлов. Некоторые файлы уже могли быть удалены; запись аккаунта сохранена. Повтори из новой карточки.",
}


async def _erase_prompt(message: Message, state: FSMContext, actor: int, uid: int) -> None:
    try:
        info = await erasure.preview(actor, uid, settings)
    except erasure.Refused as e:
        await message.answer(_ERASE_REASONS.get(str(e), "Удаление недоступно."), parse_mode=None)
        return
    if info.reason:
        await message.answer(_ERASE_REASONS.get(info.reason, "Удаление недоступно."), parse_mode=None)
        return
    nonce = uuid.uuid4().hex
    await state.set_data({
        "erase_nonce": nonce, "actor": actor, "target": uid,
        "created": info.created_at.isoformat(), "jobs": info.jobs, "balance": info.balance,
        "state_hash": info.state_hash,
        "expires": time.time() + 180,
    })
    await state.set_state(AdminInput.erase)
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Подтвердить безвозвратное удаление", callback_data=EraseConfirm(nonce=nonce))
    _button(keyboard, "Отмена", "user", uid)
    keyboard.adjust(1)
    await message.answer(
        f"Удалить учетную запись ID {uid}?\nЗадач: {info.jobs} · токенов: {info.balance}.\n"
        "Удаляется только эта учетная запись: профиль, баланс, история, доступные файлы и внутренние метки. "
        "Восстановить нельзя. Оплаты и реферальные обязательства блокируют удаление. "
        "Копии в Telegram, у внешних сервисов, резервные копии и технические журналы не гарантированно удалены. "
        "При новом обращении может быть создана новая учетная запись.\nПодтверждение действует 3 минуты.",
        reply_markup=keyboard.as_markup(), parse_mode=None,
    )


@router.callback_query(EraseConfirm.filter())
async def confirm_erase(callback: CallbackQuery, callback_data: EraseConfirm, state: FSMContext) -> None:
    if not await PrivateAdmin()(callback):
        await callback.answer("Нет полномочий", show_alert=True)
        return
    data = await state.get_data()
    if (await state.get_state() != AdminInput.erase.state
            or data.get("erase_nonce") != callback_data.nonce
            or data.get("actor") != callback.from_user.id
            or data.get("expires", 0) < time.time()):
        await callback.answer("Подтверждение недействительно или истекло.", show_alert=True)
        return
    await state.clear()
    await callback.answer("Проверяю и удаляю данные.")
    try:
        receipt = await erasure.erase(callback.from_user.id, data["target"],
                                      datetime.fromisoformat(data["created"]), settings,
                                      expected_jobs=data["jobs"], expected_balance=data["balance"],
                                      expected_state_hash=data["state_hash"])
        result = f"Учетная запись и доступные внутренние данные удалены. Квитанция: {receipt}. Внешние копии не проверены."
    except erasure.Refused as e:
        result = _ERASE_REASONS.get(str(e), "Удаление остановлено. Повтори проверку.")
    except Exception:
        result = "Не удалось подтвердить завершение удаления. Повтори проверку; не считай данные удаленными."
    await callback.message.answer(result, parse_mode=None)
