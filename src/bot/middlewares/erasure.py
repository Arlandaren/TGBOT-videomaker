"""Do not start a user action while an administrator erases that account."""
from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, PreCheckoutQuery

from src.core import erasure_gate
from src.core.i18n import lang_of, t


class ErasureGate(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is None:
            return await handler(event, data)
        if isinstance(event, Message) and event.successful_payment:
            await erasure_gate.wait_for_deletion(user.id)
        with erasure_gate.request(user.id) as allowed:
            if allowed:
                return await handler(event, data)
            if isinstance(event, PreCheckoutQuery):
                await event.answer(ok=False, error_message=t("api.blocked", lang_of(user)))
            elif isinstance(event, CallbackQuery):
                await event.answer(t("api.blocked", lang_of(user)), show_alert=True)
