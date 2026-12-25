"""Private-chat action metadata only; never forward an update or its contents."""
from __future__ import annotations

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message

from src.db import audit

_COMMANDS = {"start", "help", "language", "preset", "stats", "balance", "videos", "referral", "support"}
_CALLBACKS = {
    "lang": "language", "preset": "preset", "rerender": "rerender", "buy": "invoice",
    "pay": "invoice", "share": "referral", "partner": "partner",
}


def _action(event: Message | CallbackQuery) -> tuple[str, dict]:
    if isinstance(event, CallbackQuery):
        prefix, _, argument = (event.data or "").partition(":")
        if prefix == "menu":
            return {"start": "start", "referral": "referral", "partner": "partner",
                    "faq": "support", "operator": "support", "ref_terms": "referral"}.get(
                        argument, "callback"), {}
        return _CALLBACKS.get(prefix, "callback"), {}
    if event.successful_payment:
        return "payment", {}
    media = event.video or event.video_note or event.document
    if media is not None:
        kind = "video" if event.video else "video_note" if event.video_note else "document"
        action = {"video": "video_upload", "video_note": "video_note_upload",
                  "document": "file_upload"}[kind]
        return action, {"kind": kind, "size_bytes": getattr(media, "file_size", None),
                        "duration_s": getattr(media, "duration", None)}
    if event.photo:
        return "photo", {}
    if event.audio:
        return "audio", {}
    if event.voice:
        return "voice", {}
    # Only known command names; no actual command parameters or message text.
    if event.text and event.text.startswith("/"):
        cmd = event.text.split(maxsplit=1)[0][1:].split("@", 1)[0].lower()
        return cmd if cmd in _COMMANDS else "message", {}
    if event.text:
        from src.bot.handlers.menu import action_for
        action = action_for(event.text)
        if action:
            return action, {}
    return "message", {}


class OperationalAudit(BaseMiddleware):
    async def __call__(self, handler, event, data):
        message = event.message if isinstance(event, CallbackQuery) else event
        user = getattr(event, "from_user", None)
        if user is None or user.is_bot or getattr(getattr(message, "chat", None), "type", None) != "private":
            return await handler(event, data)
        action, metadata = _action(event)
        # Telegram message/callback IDs are used for deduplication only, never in group messages.
        request_id = event.id if isinstance(event, CallbackQuery) else event.message_id
        key = f"bot:{user.id}:{type(event).__name__}:{request_id}"
        await audit.record(user_id=user.id, source="bot", action=action, outcome="attempt",
                           event_key=key, **metadata)
        try:
            return await handler(event, data)
        except Exception:
            await audit.record(user_id=user.id, source="bot", action=action, outcome="failed",
                               event_key=key + ":failed", **metadata)
            raise
