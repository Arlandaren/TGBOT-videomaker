"""Real Telegram routing with a fake API, and transactional admin actions on Postgres."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import AnswerPreCheckoutQuery, EditMessageText, SendMessage
from aiogram.types import Message, Update

from src.bot.handlers import admin as panel, payments
from src.db import admin, repo
from src.db.models import AdminAction, Job, JobStatus

pytestmark = pytest.mark.anyio


async def action(request_id):
    async with repo.session() as session:
        return await session.get(AdminAction, request_id)


async def test_grant_is_atomic_idempotent_and_survives_first_start(db, monkeypatch):
    monkeypatch.setattr(repo.default_settings, "trial_videos", 1)
    request = {"actor_id": 9, "request_id": "manual-credit", "create_missing": True}

    results = await asyncio.gather(*(admin.grant_tokens(42, 1500, **request) for _ in range(4)))
    assert sum(result.applied for result in results) == 1
    assert {result.balance for result in results} == {1500}
    assert (await repo.upsert_user(42, first_name="Clip")).balance == 1500

    audit = await action("manual-credit")
    assert (audit.actor_id, audit.user_id, audit.tokens, audit.balance_after) == (9, 42, 1500, 1500)
    with pytest.raises(ValueError):
        await admin.grant_tokens(42, 1501, **request)
    with pytest.raises(admin.BalanceLimit):
        await admin.grant_tokens(42, admin.MAX_BALANCE, actor_id=9, request_id="too-much")
    with pytest.raises(admin.UserNotFound):
        await admin.grant_tokens(77, 100, actor_id=9, request_id="no-recipient")
    assert await action("too-much") is None
    assert await action("no-recipient") is None
    assert (await repo.get_user(42)).balance == 1500


async def test_pages_and_case_insensitive_lookup(db):
    for user_id in range(1, 24):
        await repo.upsert_user(user_id, username=f"Clip{user_id}")
    first = await admin.list_users()
    assert [user.id for user in first.users] == [23, 22, 21, 20, 19]
    assert not first.has_newer and first.has_older

    await repo.upsert_user(24)
    pages = [first]
    while pages[-1].has_older:
        pages.append(await admin.list_users(pages[-1].users[-1].id))
    assert [user.id for page in pages for user in page.users] == list(range(23, 0, -1))
    assert pages[-1].has_newer and not pages[-1].has_older
    back = await admin.list_users(pages[-1].users[0].id, newer=True)
    assert [user.id for user in back.users] == [user.id for user in pages[-2].users]
    assert (await admin.find_user("@cLiP20")).id == 20
    assert (await admin.find_user("20")).id == 20
    assert await admin.find_user(str(2**63)) is None
    await repo.upsert_user(100, first_name="Кирилл")
    await repo.upsert_user(50, first_name="Кирилл Седой")
    await admin.set_blocked(50, True, actor_id=9, request_id="blocked-filter")
    assert [user.id for user in (await admin.list_users()).users[:2]] == [50, 100]
    assert [user.id for user in (await admin.list_users(blocked=True)).users] == [50]
    assert [user.id for user in await admin.search_users("КИРИЛЛ")] == [50, 100]
    assert await admin.search_users("%_") == []


async def test_admin_router_permissions_and_actions(db, monkeypatch):
    monkeypatch.setattr(panel.settings, "admin_ids", [9])
    await repo.upsert_user(8, is_admin=True)
    await repo.upsert_user(9, is_admin=True)
    await repo.upsert_user(42, first_name="<Clip>", username="clip")
    async with repo.session() as session:
        session.add(Job(user_id=42, kind="cover", status=JobStatus.RUNNING, stage="<stage>", progress=0.5))
        session.add(Job(user_id=42, status=JobStatus.FAILED, error_code="worker_lost", error="private raw error"))
    actor = {"id": 9, "first_name": "Owner", "is_bot": False}
    bot_user = {"id": 123456, "first_name": "Test bot", "is_bot": True}
    private = {"id": actor["id"], "type": "private"}
    requests = []

    async def telegram(_bot, method, **_kwargs):
        requests.append(method)
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message.model_validate({
                "message_id": 1000 + len(requests), "date": 0, "from": bot_user,
                "chat": {"id": method.chat_id, "type": "private"}, "text": method.text,
            })
        return True

    async with Bot("123456:TEST") as bot:
        monkeypatch.setattr(bot.session, "make_request", telegram)
        dp = Dispatcher()
        dp.include_router(panel.router)
        dp.include_router(payments.router)
        seq = 0

        async def send(text, *, sender=actor, chat=private, reply=None):
            nonlocal seq
            seq += 1
            msg = {"message_id": seq, "date": 0, "chat": chat, "from": sender, "text": text}
            if reply is not None:
                msg["reply_to_message"] = {"message_id": reply, "date": 0, "chat": chat, "from": bot_user}
            await dp.feed_update(bot, Update.model_validate({"update_id": seq, "message": msg}))

        async def click(data, *, sender=actor):
            nonlocal seq
            seq += 1
            await dp.feed_update(bot, Update.model_validate({"update_id": seq, "callback_query": {
                "id": str(seq), "chat_instance": "test", "from": sender, "data": data,
                "message": {"message_id": 10, "date": 1, "chat": private, "from": bot_user},
            }}))

        former_admin = {**actor, "id": 8}
        await send("/admin", sender=former_admin, chat={"id": 8, "type": "private"})
        await send("/admin", chat={"id": -1, "type": "group"})
        await click("adm:block:42", sender=former_admin)
        assert not requests and not (await repo.get_user(42)).is_blocked

        def control(label):
            screen = next(method for method in reversed(requests) if isinstance(method, (EditMessageText, SendMessage))
                          and method.chat_id == private["id"] and method.reply_markup)
            return next(button.callback_data for row in screen.reply_markup.inline_keyboard
                        for button in row if button.text == label)

        await send("/admin")
        assert "Админка ClipLy" in requests[-1].text
        assert [button.text for row in requests[-1].reply_markup.inline_keyboard for button in row] == [
            "Пользователи", "Очередь · 1", "Отчёты",
        ]
        await click(control("Очередь · 1"))
        assert "Обложка · 50% · &lt;stage&gt;" in requests[-1].text
        await click(control("№1 · <Clip>"))
        assert "Заблокировать" not in str(requests[-1].reply_markup)
        assert "Оплаты" not in requests[-1].text
        await click(control("История"))
        assert "Оплаты" in requests[-1].text
        await click(control("‹ Карточка"))
        await click(control("‹ Очередь"))
        await click(control("Ошибки"))
        assert "worker_lost" in requests[-1].text and "private raw error" not in requests[-1].text
        await click(control("‹ Главная"))
        await click(control("Пользователи"))
        assert "Пользователи" in requests[-1].text
        await click(control("Найти пользователя"))
        assert isinstance(requests[-1], EditMessageText)
        search_panel = requests[-1].message_id
        await send("не найден")
        assert isinstance(requests[-1], EditMessageText) and requests[-1].message_id == search_panel
        assert "Никого не нашли" in requests[-1].text
        await click(control("Искать снова"))
        await send("clip")
        assert "&lt;Clip&gt;" in requests[-1].text
        await send("/admin @clip")
        assert "&lt;Clip&gt;" in requests[-1].text

        await click("adm:grant:42")
        prompt_id = 1000 + len(requests)
        await send("1500", reply=prompt_id - 1)
        await send("-1", reply=prompt_id)
        assert (await repo.get_user(42)).balance == 0
        await send("1500", reply=prompt_id)
        assert (await repo.get_user(42)).balance == 0
        grant = control("Начислить токены")
        await click(grant)
        await click(grant)
        assert (await repo.get_user(42)).balance == 1500

        await click(control("Доступ"))
        await click(control("Заблокировать"))
        assert not (await repo.get_user(42)).is_blocked
        await click(control("Заблокировать"))
        assert (await repo.get_user(42)).is_blocked
        await click("adm:users:0")
        await click(control("Заблокированные"))
        await click(next(button.callback_data for row in requests[-1].reply_markup.inline_keyboard
                         for button in row if button.text.startswith("⛔")))
        await click(control("‹ Пользователи"))
        assert requests[-1].text.startswith("<b>Заблокированные</b>")
        package = panel.settings.token_packages[0]
        await dp.feed_update(bot, Update.model_validate({"update_id": 900, "pre_checkout_query": {
            "id": "already-issued", "from": {**actor, "id": 42}, "currency": "XTR",
            "total_amount": package.stars, "invoice_payload": f"tokens:{package.tokens}",
        }}))
        assert isinstance(requests[-1], AnswerPreCheckoutQuery) and requests[-1].ok is False
        await click("adm:stats:0")
        await click(control("Журнал админов"))
        assert "Заблокировано: 1" in requests[-1].text
        assert "Выдано вручную: 1\xa0500" in requests[-1].text
        await click(control("‹ Отчёты"))
        await click(control("Другие отчёты"))
        await click(control("Расходы ИИ"))
        assert "Расходы ИИ за 7 дней" in requests[-1].text
        await click(control("‹ Другие отчёты"))
        await click(control("Воронка"))
        assert "Воронка за 30 дней" in requests[-1].text
        await click("adm:unblock:42")
        await click(control("Разблокировать"))
        await click("adm:block:9")
        assert not (await repo.get_user(42)).is_blocked
        assert not (await repo.get_user(9)).is_blocked

        await click("adm:message:42")
        prompt_id = 1000 + len(requests)
        await send("Привет, <Clip>!", reply=prompt_id)
        assert not any(isinstance(method, SendMessage) and method.chat_id == 42 for method in requests)
        dm = control("Отправить")
        await click(dm)
        await click(dm)
        outgoing = [method for method in requests if isinstance(method, SendMessage) and method.chat_id == 42]
        assert len(outgoing) == 1 and outgoing[0].text == "Привет, <Clip>!" and outgoing[0].parse_mode is None
        assert (await action(f"prompt:9:{prompt_id}")).outcome == "sent"
        await click("adm:audit:0")
        assert "Журнал админов" in requests[-1].text
        assert "Личное сообщение: отправлено" in requests[-1].text
        assert "Привет" not in requests[-1].text


@pytest.mark.parametrize("error_cls, outcome", [(TelegramForbiddenError, "rejected"), (TelegramNetworkError, "unconfirmed")])
async def test_dm_records_failure_without_repeating_the_send(db, error_cls, outcome):
    await repo.upsert_user(42)
    method = SendMessage(chat_id=42, text="Hello")
    async with Bot("123456:TEST") as bot:
        bot.session.make_request = AsyncMock(side_effect=error_cls(method=method, message="fake error"))
        await panel._send_message(bot, 42, "Hello", 9, "test-message")
        await panel._send_message(bot, 42, "Hello", 9, "test-message")
        assert bot.session.make_request.await_count == 1
    assert (await action("test-message")).outcome == outcome


def test_additional_admin_ids_extend_existing_config(monkeypatch):
    from src.core.config import Settings

    monkeypatch.setenv("ADMIN_IDS", "[42,123]")
    monkeypatch.setenv("ADDITIONAL_ADMIN_IDS", "[123,6000000001]")
    assert Settings(_env_file=None).admin_ids == [42, 123, 6000000001]
    monkeypatch.setenv("ADDITIONAL_ADMIN_IDS", "[]")
    assert Settings(_env_file=None).admin_ids == [42, 123]
