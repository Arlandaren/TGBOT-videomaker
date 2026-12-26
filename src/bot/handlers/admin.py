"""Private Telegram admin panel."""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime
from html import escape

from aiogram import Bot, F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, Filter, StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardButton, Message

from src.bot import admin_views as views, stats
from src.bot.admin_views import AdminNav, UserNav
from src.core import erasure_gate
from src.core.config import settings
from src.db import admin, erasure, repo
from src.db.models import User

router = Router(name="admin")
log = logging.getLogger(__name__)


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


class EraseConfirm(CallbackData, prefix="erase"):
    nonce: str


class AdminConfirm(CallbackData, prefix="adc"):
    nonce: str


class AdminInput(StatesGroup):
    search = State()
    grant = State()
    message = State()
    confirm = State()
    erase = State()


_ANALYTICS = {"stats", "regs", "pays", "videos", "funnel", "costs"}
_USER_ACTIONS = {"user", "history", "access", "grant", "message", "block", "unblock", "erase"}


def _origin(data: dict) -> UserNav | None:
    nav = data.get("origin")
    return UserNav.model_validate(nav) if nav else None


async def _user_screen(uid: int, origin: UserNav | None, *, notice: str = "") -> views.Screen:
    user = await repo.get_user(uid)
    if user is None:
        return "<b>Пользователь не найден</b>", views.keyboard(
            [views.button("Найти пользователя", "search"), views.back_button(origin)],
        )
    return views.card(user, origin, notice=notice)


async def _search(query: str, origin: UserNav | None = None) -> views.Screen:
    matches = await admin.search_users(query)
    if len(matches) == 1:
        return views.card(matches[0], origin)
    return views.search_results(query, matches, origin)


@router.message(Command("admin"))
async def open_admin(message: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    query = (command.args or "").strip()
    try:
        screen = await _search(query) if query else await views.home()
    except Exception:
        log.exception("Failed to load Telegram admin panel")
        screen = _unavailable(AdminNav(action="search" if query else "home"))
    await _show(message, screen)


@router.callback_query(UserNav.filter())
@router.callback_query(AdminNav.filter())
async def navigate(callback: CallbackQuery, callback_data: AdminNav, state: FSMContext) -> None:
    action, value = callback_data.action, callback_data.value
    origin = callback_data if isinstance(callback_data, UserNav) else None
    if (
        not isinstance(callback.message, Message)
        or (action in _USER_ACTIONS | {"older", "newer"} and not 0 < value < 2**63)
        or (action == "queue" and value not in range(3))
        or action not in _USER_ACTIONS | _ANALYTICS | {"home", "search", "users", "older", "newer", "queue", "audit", "reports_more"}
    ):
        await callback.answer("Кнопка устарела. Откройте /admin.", show_alert=True)
        return

    message = callback.message
    await callback.answer()
    await state.clear()
    try:
        if action == "home":
            screen = await views.home()
        elif action == "search":
            panel_id = await _show(message, views.search_prompt(origin), edit=True)
            await state.set_data({"panel_id": panel_id, "origin": origin.model_dump() if origin else None})
            await state.set_state(AdminInput.search)
            return
        elif action in {"users", "older", "newer"}:
            if origin is None:
                cursor = {"older": value, "newer": -value}.get(action, 0)
                origin = UserNav(action="users", cursor=cursor)
            screen = await views.users(origin)
        elif action == "audit":
            screen = await views.audit()
        elif action == "queue":
            screen = await views.queue(value)
        elif action == "reports_more":
            screen = views.extra_reports()
        elif action in _ANALYTICS:
            screen = await views.analytics(action)
        else:
            screen = await _user_action(message, state, callback.from_user.id, action, value, origin)
    except Exception:
        log.exception("Failed to load Telegram admin screen: %s", action)
        screen = _unavailable(callback_data)
    if screen is not None:
        await _show(message, screen, edit=True)


def _unavailable(route: AdminNav) -> views.Screen:
    return "<b>Не удалось загрузить раздел</b>\nНажмите «Повторить» или вернитесь в админку.", views.keyboard(
        [InlineKeyboardButton(text="↻ Повторить", callback_data=route.pack())], [views.home_button()],
    )


async def _show(
    message: Message, screen: views.Screen, *, edit: bool = False, panel_id: int | None = None,
) -> int:
    text, markup = screen
    if panel_id is not None or edit:
        target = panel_id if panel_id is not None else message.message_id
        try:
            await message.bot.edit_message_text(
                text, chat_id=message.chat.id, message_id=target, reply_markup=markup, parse_mode=ParseMode.HTML,
            )
            return target
        except TelegramBadRequest as error:
            reason = str(error).lower()
            if "message is not modified" in reason:
                return target
            if "message can't be edited" not in reason and "message to edit not found" not in reason:
                raise
    sent = await message.answer(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    return sent.message_id


async def _user_action(
    message: Message, state: FSMContext, actor: int, action: str, uid: int, origin: UserNav | None,
) -> views.Screen | None:
    user = await repo.get_user(uid)
    if user is None:
        return await _user_screen(uid, origin)
    if action == "user":
        return views.card(user, origin)
    if action == "history":
        return await views.user_history(user, origin)
    if action == "access":
        return views.user_access(user, origin)
    if action in {"grant", "message"}:
        await _prompt(message, state, action, user=user, origin=origin)
        return None
    if action == "erase":
        await _erase_prompt(message, state, actor, uid, origin=origin)
        return None
    if user.id in settings.admin_ids:
        return views.card(user, origin, notice="Доступ администратора нельзя изменить из панели.")
    blocked = action == "block"
    if user.is_blocked == blocked:
        return views.user_access(user, origin)
    verb = "Заблокировать" if blocked else "Разблокировать"
    detail = "Пользователь не сможет заказывать монтаж и оплачивать пакеты." if blocked else "Пользователь снова сможет пользоваться ботом."
    return await _prepare_confirmation(
        state, origin, action, uid, f"{verb} пользователя?", detail, verb,
        name=views.label(user), danger=blocked,
    )


_PROMPTS = {
    "grant": (AdminInput.grant, "Введите, сколько целых токенов начислить."),
    "message": (AdminInput.message, "Введите текст. Бот отправит его только после подтверждения."),
}


async def _prompt(
    message: Message, state: FSMContext, action: str, *, user: User, origin: UserNav | None = None,
) -> None:
    step, instruction = _PROMPTS[action]
    target = f"{views.label(user)} · ID {user.id}\n"
    prompt = await message.answer(f"{target}{instruction}\nОтмена: /cancel.",
                                  reply_markup=ForceReply(), parse_mode=None)
    await state.set_data({
        "user_id": user.id, "name": views.label(user),
        "prompt_id": prompt.message_id, "action": action,
        "origin": origin.model_dump() if origin else None,
    })
    await state.set_state(step)


@router.message(Command("cancel"), StateFilter(*AdminInput.__all_states__))
async def cancel(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    uid = data.get("user_id") or data.get("target")
    origin = _origin(data)
    back = views.button("‹ К карточке", "user", uid, origin) if uid else views.back_button(origin)
    await _show(message, ("Действие отменено.", views.keyboard([back])), panel_id=data.get("panel_id"))


@router.message(AdminInput.search, F.text, ~F.text.startswith("/"))
async def handle_search(message: Message, state: FSMContext) -> None:
    query = message.text.strip()
    if not query:
        return
    data = await state.get_data()
    origin = _origin(data)
    try:
        screen = await _search(query, origin)
    except Exception:
        log.exception("Failed to search Telegram users")
        screen = _unavailable(origin.model_copy(update={"action": "search"}) if origin else AdminNav(action="search"))
    await state.clear()
    await _show(message, screen, panel_id=data.get("panel_id"))


@router.message(StateFilter(AdminInput.grant, AdminInput.message), F.text, ~F.text.startswith("/"))
async def handle_reply(message: Message, bot: Bot, state: FSMContext) -> None:
    data = await state.get_data()
    origin = _origin(data)
    reply = message.reply_to_message
    if not reply or reply.message_id != data.get("prompt_id") or not reply.from_user or reply.from_user.id != bot.id:
        await message.answer("Ответьте на запрос админки или нажмите /cancel.", parse_mode=None)
        return
    text = (message.text or "").strip()
    if not text:
        await message.answer("Ответ не должен быть пустым. Попробуйте ещё раз.", parse_mode=None)
        return
    action = data["action"]
    uid = data["user_id"]
    # Both previews and retries of the same prompt share the original audit ID.
    request_id = f"prompt:{message.chat.id}:{data['prompt_id']}"
    if action == "grant":
        if not text.isascii() or not text.isdecimal() or len(text) > 10 or not 0 < int(text) <= admin.MAX_BALANCE:
            await message.answer("Введите положительное целое число токенов.", parse_mode=None)
            return
        amount = int(text)
        detail = f"На баланс будет зачислено <b>{stats.num(amount)}</b> токенов."
        screen = await _prepare_confirmation(
            state, origin, action, uid, "Начислить токены?", detail, "Начислить токены",
            name=data["name"], request_id=request_id, amount=amount,
        )
    else:
        if len(text.encode("utf-16-le")) > 8192:
            await message.answer("Сообщение слишком длинное. Сократите текст и ответьте ещё раз.", parse_mode=None)
            return
        quote = escape(text[:700]) + ("… (сокращено)" if len(text) > 700 else "")
        screen = await _prepare_confirmation(
            state, origin, action, uid, "Отправить сообщение?", f"<blockquote>{quote}</blockquote>", "Отправить",
            name=data["name"], request_id=request_id, text=text,
        )
    await _show(message, screen)


async def _prepare_confirmation(
    state: FSMContext, origin: UserNav | None, action: str, uid: int,
    title: str, detail: str, submit: str, *, name: str, danger: bool = False, **payload,
) -> views.Screen:
    nonce = uuid.uuid4().hex
    await state.set_data({
        "nonce": nonce, "action": action, "user_id": uid, "expires": time.time() + 180,
        "origin": origin.model_dump() if origin else None, **payload,
    })
    await state.set_state(AdminInput.confirm)
    confirm = InlineKeyboardButton(
        text=submit, callback_data=AdminConfirm(nonce=nonce).pack(), style="danger" if danger else None,
    )
    return f"<b>{title}</b>\n{escape(name)} · ID <code>{uid}</code>\n\n{detail}", views.keyboard(
        [confirm], [views.button("Отмена", "user", uid, origin)],
    )


@router.callback_query(AdminConfirm.filter())
async def confirm_action(callback: CallbackQuery, callback_data: AdminConfirm, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    if (await state.get_state() != AdminInput.confirm.state or data.get("nonce") != callback_data.nonce
            or data.get("expires", 0) < time.time() or not isinstance(callback.message, Message)):
        await callback.answer("Подтверждение истекло. Откройте карточку и начните заново.", show_alert=True)
        return
    await state.clear()
    await callback.answer()
    uid = data["user_id"]
    try:
        notice = await _apply_action(bot, callback.from_user.id, data)
    except Exception:
        log.exception("Telegram admin action failed: %s", data["action"])
        notice = "Результат не подтверждён. Проверьте журнал перед повтором."
    await _show(callback.message, await _user_screen(uid, _origin(data), notice=notice), edit=True)


async def _apply_action(bot: Bot, actor_id: int, data: dict) -> str:
    action, uid = data["action"], data["user_id"]
    request_id = data.get("request_id") or f"confirm:{data['nonce']}"
    if action == "message":
        return await _send_message(bot, uid, data["text"], actor_id, request_id)
    try:
        with erasure_gate.request(uid) as allowed:
            if not allowed:
                return "Идёт удаление данных. Попробуйте позже."
            if action == "grant":
                amount = data["amount"]
                result = await admin.grant_tokens(uid, amount, actor_id=actor_id, request_id=request_id)
                if not result.applied:
                    return "Токены по этому запросу уже начислены."
                return f"Начислено {stats.num(amount)} токенов."
            if uid in settings.admin_ids:
                return "Доступ администратора нельзя изменить из панели."
            blocked = await admin.set_blocked(uid, action == "block", actor_id=actor_id, request_id=request_id)
            return "Пользователь заблокирован." if blocked else "Пользователь разблокирован."
    except admin.UserNotFound:
        return "Пользователь не найден."
    except admin.BalanceLimit:
        return "Сумма превышает лимит баланса. Начислите меньше токенов."
    except ValueError:
        return "Запрос уже обработан. Для нового действия откройте карточку."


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


async def _erase_prompt(
    message: Message, state: FSMContext, actor: int, uid: int, *, origin: UserNav | None = None,
) -> None:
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
        "state_hash": info.state_hash, "origin": origin.model_dump() if origin else None,
        "expires": time.time() + 180,
    })
    await state.set_state(AdminInput.erase)
    markup = views.keyboard(
        [InlineKeyboardButton(text="Удалить данные безвозвратно", callback_data=EraseConfirm(nonce=nonce).pack(), style="danger")],
        [views.button("Отмена", "user", uid, origin)],
    )
    await message.answer(
        f"Удалить учетную запись ID {uid}?\nЗадач: {info.jobs} · токенов: {info.balance}.\n"
        "Удаляется только эта учетная запись: профиль, баланс, история, доступные файлы и внутренние метки. "
        "Восстановить нельзя. Оплаты и реферальные обязательства блокируют удаление. "
        "Копии в Telegram, у внешних сервисов, резервные копии и технические журналы не гарантированно удалены. "
        "При новом обращении может быть создана новая учетная запись.\nПодтверждение действует 3 минуты.",
        reply_markup=markup, parse_mode=None,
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
    await callback.message.answer(result, parse_mode=None, reply_markup=views.keyboard(
        [views.back_button(_origin(data)), views.home_button()],
    ))
