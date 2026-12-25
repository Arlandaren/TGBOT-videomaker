"""Группа уведомлений: тексты, отметка «до куда отослано» и тишина в группах."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from aiogram import Bot, Dispatcher, Router
from aiogram.types import Chat, Message, Update, User as TgUser

from src.bot import notify
from src.db.models import Payment, User

T0 = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


class FakeBot:
    def __init__(self, fail_on: int | None = None):
        self.sent: list[tuple[int, str]] = []
        self.fail_on = fail_on

    async def send_message(self, chat_id, text):
        if self.fail_on == len(self.sent):
            raise RuntimeError("telegram лёг")
        self.sent.append((chat_id, text))


@pytest.fixture
def stand(tmp_path, monkeypatch):
    path = tmp_path / "notify.json"
    rows = {
        "users": [(T0 + timedelta(seconds=i), f"reg{i}") for i in (1, 2)],
        "payments": [(T0 + timedelta(seconds=3), "pay")],
        "failures": [(T0 + timedelta(seconds=4), "fail")],
    }

    def source(kind):
        async def fetch(since, until):
            return [r for r in rows[kind] if since < r[0] <= until]
        return fetch

    monkeypatch.setattr(notify, "new_users", source("users"))
    monkeypatch.setattr(notify, "new_payments", source("payments"))
    monkeypatch.setattr(notify, "new_failures", source("failures"))
    monkeypatch.setattr(notify, "PAUSE_S", 0)
    return path


NOW = T0 + timedelta(minutes=1)


async def test_silent_until_a_group_is_connected(stand):
    bot = FakeBot()
    assert await notify.poll_once(bot, path=stand, now=NOW) == 0
    assert bot.sent == []


async def test_first_start_points_at_the_owners_group_and_keeps_a_later_choice(stand):
    notify.ensure_state(stand, now=T0)
    assert notify.load_state(stand) == notify.State(notify.DEFAULT_CHAT_ID, T0, T0, activity_since=T0)
    notify.save_state(notify.State(-100, T0, T0), stand)
    notify.ensure_state(stand, now=NOW)
    assert notify.load_state(stand).chat_id == -100


async def test_every_event_goes_once(stand):
    notify.save_state(notify.State(-100, T0, T0, T0), stand)
    bot = FakeBot()
    assert await notify.poll_once(bot, path=stand, now=NOW) == 4
    assert [text for _, text in bot.sent] == ["pay", "reg1", "reg2", "fail"]
    assert await notify.poll_once(bot, path=stand, now=NOW) == 0


async def test_what_did_not_leave_is_sent_next_time(stand):
    notify.save_state(notify.State(-100, T0, T0), stand)
    with pytest.raises(RuntimeError):
        await notify.poll_once(FakeBot(fail_on=2), path=stand, now=NOW)
    bot = FakeBot()
    await notify.poll_once(bot, path=stand, now=NOW)
    assert [text for _, text in bot.sent] == ["reg2"]


async def test_a_row_still_settling_waits(stand):
    notify.save_state(notify.State(-100, T0, T0), stand)
    bot = FakeBot()
    await notify.poll_once(bot, path=stand, now=T0 + timedelta(seconds=6))
    assert [text for _, text in bot.sent] == ["reg1"]


def test_texts_escape_names_and_show_the_money():
    user = User(id=5, first_name="<b>x", username="u", language_code="ru", referrer_id=None)
    assert "&lt;b&gt;x" in notify.registration_text(user, 7)
    stars = Payment(user_id=5, stars=749, rub=0, tokens=240, payload="tokens:240")
    assert "749 ⭐ → 240 токенов" in notify.payment_text(stars, user, 1)
    rub = Payment(user_id=5, stars=0, rub=1099, tokens=240, payload="wata:sbp:tokens:240")
    assert "1099 ₽ (sbp)" in notify.payment_text(rub, None, 2)
    old = Payment(user_id=5, stars=0, rub=2799, tokens=590, payload="payhot:card:tokens:590")
    assert "2799 ₽ (card)" in notify.payment_text(old, None, 3)


async def test_group_messages_never_reach_private_chat_handlers():
    reached = []
    notify.router._parent_router = None
    dp = Dispatcher()
    dp.include_router(notify.router)
    rest = Router()
    dp.include_router(rest)

    @rest.message()
    async def private_only(message):
        reached.append(message.chat.type)

    bot = Bot("1:test")
    for n, kind in enumerate(("supergroup", "group", "private"), start=1):
        message = Message(
            message_id=n, date=T0, chat=Chat(id=n, type=kind), text="привет",
            from_user=TgUser(id=9, is_bot=False, first_name="a"),
        )
        await dp.feed_update(bot, Update(update_id=n, message=message))
    await bot.session.close()
    assert reached == ["private"]


async def test_an_old_state_file_does_not_dump_past_failures(stand):
    """Файл, записанный до уведомлений о сбоях: старые сбои не всплывают, новые идут."""
    stand.write_text(
        '{"chat_id": -100, "users_since": "%s", "payments_since": "%s"}' % (NOW.isoformat(), NOW.isoformat()),
        encoding="utf-8",
    )
    bot = FakeBot()
    assert await notify.poll_once(bot, path=stand, now=NOW + timedelta(seconds=10)) == 0
    assert notify.load_state(stand).failures_since == NOW + timedelta(seconds=5)
    assert notify.load_state(stand).users_since == NOW


def test_failure_text_names_the_person_the_stage_and_the_cause():
    import uuid

    from src.db.models import Job

    error = (
        "ProcError: ffmpeg завершился с кодом 234\n"
        + "".join(f"  Stream #0:{i} mebx\n" for i in range(9))
        + "[mp4 @ 0x1] Could not find tag for codec none in stream #2\nConversion failed!"
    )
    job = Job(
        id=uuid.UUID(int=1), user_id=5, kind="video", version=1, stage="Кадрирую 9:16",
        source_duration=57.9, source_size=91_360_627, error_code="failed", error=error,
    )
    user = User(id=5, first_name="Кирилл", username="k")
    text = notify.failure_text(job, user, 3)
    assert "Кадрирую 9:16" in text and "@k" in text and "58 с, 91 МБ" in text
    assert "упало уже 3" in text
    assert "Код: failed" in text
    assert "кодом 234" not in text and "Could not find tag" not in text
    assert "Stream #0:0 " not in text  # сырые ошибки не отправляются в группу
    assert "<b>x" not in notify.failure_text(
        Job(id=uuid.UUID(int=2), user_id=6, kind="video", version=2, error="<b>x"), None, 1
    )
