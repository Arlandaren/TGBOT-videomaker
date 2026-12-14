"""Экраны бота слово в слово как у Brandly (скриншоты владельца, 19.11.2026).

Тексты сверены с образцом построчно; цвета кнопок — `style` Bot API:
`success` — зелёная, `primary` — акцентная (в фиолетовой теме — сиреневая),
без стиля — цвет темы.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.bot import icons, keyboards
from src.bot.handlers import common, menu
from src.core.i18n import t

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(icons, "_enabled", True)
    was = keyboards.webapp_url()
    keyboards.set_webapp_url("https://example.trycloudflare.com")
    monkeypatch.setattr(keyboards.settings, "channel_url", "https://t.me/brand_channel")
    monkeypatch.setattr(menu.settings, "brand_name", "Brandly")
    yield
    keyboards.set_webapp_url(was)


def _rows(markup):
    return [[(b.text, b.style) for b in row] for row in markup.inline_keyboard]


def test_welcome_text_matches_the_reference():
    assert common.welcome_text("ru") == (
        "Привет! Я — бот-монтажёр Brandly 🎬\n\n"
        "Кидаете мне сырое видео, где вы говорите на камеру, а я сам:\n\n"
        "✅ вырежу все паузы и «эээ»\n"
        "✅ сделаю картинку динамичной\n"
        "✅ поставлю трендовые субтитры\n"
        "✅ добавлю картинки по смыслу\n"
        "✅ можно править в редакторе\n\n"
        "На выходе — готовый Reels. Без монтажёра, без CapCut."
    )


def test_welcome_buttons_green_start_and_channel():
    kb = keyboards.welcome_inline_keyboard("ru")
    assert _rows(kb) == [[("Начать монтаж", "success")], [("Официальный канал", None)]]
    assert kb.inline_keyboard[0][0].callback_data == "menu:start"
    assert kb.inline_keyboard[1][0].url == "https://t.me/brand_channel"


def test_no_channel_button_without_a_channel(monkeypatch):
    monkeypatch.setattr(keyboards.settings, "channel_url", "")
    assert _rows(keyboards.welcome_inline_keyboard("ru")) == [[("Начать монтаж", "success")]]


def test_bottom_menu_colours():
    kb = keyboards.main_keyboard("ru")
    assert [[(b.text, b.style) for b in row] for row in kb.keyboard] == [
        [("Начать монтаж", "primary")],
        [("Баланс", "success"), ("Мои ролики", "primary")],
        [("Реф. программа", None), ("Поддержка", None)],
    ]
    assert t("kb.ready", "ru") == "Меню внизу 👇"


def test_balance_screen():
    # Вместе с огрехами образца: «~0 монтажа», «1 роликов» — так попросил владелец.
    assert t("menu.balance", "ru", balance="0 токенов", enough=0, done=1) == (
        "Ваш баланс: 0 токенов\nХватит на ~0 монтажа\nСмонтировано всего: 1 роликов"
    )
    kb = keyboards.balance_keyboard("ru")
    assert _rows(kb) == [[("Пополнить баланс", "success")], [("Пригласить друга", None)]]
    assert kb.inline_keyboard[0][0].web_app is not None
    assert kb.inline_keyboard[1][0].callback_data == "menu:referral"


def test_referral_screen():
    text = t("menu.referral", "ru", percent=30, link="L", invited="0 человек", earned="0 токенов")
    assert text.endswith(
        "Приглашено: 0 человек\nЗаработано: 0 токенов\n\n"
        "Партнёрам — деньгами, а не токенами: нажмите «Стать партнёром»."
    )
    assert _rows(keyboards.share_keyboard("https://t.me/x?start=1", "ru")) == [
        [("Поделиться", "primary")], [("💼 Стать партнёром", None)], [("Условия программы", None)],
    ]


def test_a_partner_sees_money_and_no_partner_button():
    """Просьба владельца 14.12.2026: без «самозанятых и ИП», партнёру — деньги."""
    from src.core.i18n import TEXTS, money_text

    text = t("menu.referral_partner", "ru", percent=30, link="L", invited="1 человек",
             earned=money_text(32970, "ru"))
    assert "30% от суммы покупки" in text and text.endswith("Заработано: 329,70\u00a0₽")
    assert _rows(keyboards.share_keyboard("https://t.me/x?start=1", "ru", partner=True)) == [
        [("Поделиться", "primary")], [("Условия программы", None)],
    ]
    for key, langs in TEXTS.items():
        for lang, value in langs.items():
            assert "самозанят" not in str(value).lower() and "self-employed" not in str(value), key
    assert money_text(0, "ru") == "0\u00a0₽"
    assert money_text(109900, "ru") == "1\u00a0099\u00a0₽"
    assert money_text(32970, "en") == "329.70\u00a0₽"


def test_support_screen():
    assert t("menu.support", "ru") == (
        "Чем помочь?\n\n"
        "В FAQ — короткие ответы на частые вопросы: сколько стоит ролик и где смотреть цены, "
        "лимиты видео, как считаются токены и сколько хранятся готовые ролики.\n\n"
        "Если видео не проходит, монтаж завис, списались лишние токены или вопрос не из FAQ — "
        "пишите оператору, разберёмся."
    )
    kb = keyboards.support_keyboard("ru")
    assert [[b.text for b in row] for row in kb.inline_keyboard] == [
        ["FAQ"], ["Оператор"], ["🇬🇧 English"],
    ]
    assert kb.inline_keyboard[2][0].callback_data == "lang:en"
    assert keyboards.support_keyboard("en").inline_keyboard[2][0].callback_data == "lang:ru"


def test_faq_takes_its_numbers_from_the_settings(monkeypatch):
    s = menu.settings
    monkeypatch.setattr(s, "free_videos", False)
    monkeypatch.setattr(s, "trial_videos", 1)
    monkeypatch.setattr(s, "tokens_per_video", 23)
    monkeypatch.setattr(s, "storage_retention_days", 7)
    text = menu.faq_text("ru")
    assert "Один монтаж — 23 токена. Первый ролик — бесплатно." in text
    assert "7 дней" in text
    assert f"до {s.max_video_minutes:.0f} мин" in text

    monkeypatch.setattr(s, "free_videos", True)
    assert "бесплатный" not in menu.faq_text("ru"), "запрет владельца от 16.11.2026"


class _Msg:
    def __init__(self):
        self.sent = []
        self.edited = []

    async def answer(self, text, **k):
        self.sent.append((text, k.get("reply_markup")))

    async def edit_text(self, text, **k):
        self.edited.append((text, k.get("reply_markup")))


@pytest.mark.parametrize("action", menu.INLINE_ACTIONS)
async def test_every_inline_button_answers(monkeypatch, action):
    """Каждая инлайн-кнопка меню что-то отвечает, а не крутит часики."""
    from aiogram.types import Message

    from src.db import repo

    db_user = SimpleNamespace(id=5, lang="ru", language_code="ru", interface_lang="ru",
                              balance=0, videos_done=0, username=None, partner_since=None)

    async def upsert(*a, **k):
        return db_user

    async def stats(*a, **k):
        return {"invited": 0, "earned": 0, "earned_kopecks": 0}

    async def get_user(_uid):
        return None

    async def become_partner(_uid):
        return datetime.now(timezone.utc)

    monkeypatch.setattr(repo, "upsert_user", upsert)
    monkeypatch.setattr(repo, "referral_stats", stats)
    monkeypatch.setattr(repo, "get_user", get_user)
    monkeypatch.setattr(repo, "become_partner", become_partner)
    monkeypatch.setattr(menu, "Message", _Msg)

    class _Bot:
        async def me(self):
            return SimpleNamespace(username="brandly_app")

    msg = _Msg()
    answered = []

    async def cb_answer(*a, **k):
        answered.append(True)

    callback = SimpleNamespace(
        data=f"menu:{action}", message=msg, answer=cb_answer,
        from_user=SimpleNamespace(id=5, username=None, first_name="Т", language_code="ru"),
    )
    assert Message  # настоящий тип подменён двойником только внутри menu
    await menu.on_inline(callback, bot=_Bot())
    assert answered and msg.sent, action


async def test_become_partner_in_the_chat_switches_the_message_in_place(monkeypatch):
    """Как в приложении: сообщение «Реф. программы» сразу переходит на деньги и
    теряет кнопку; повторное нажатие на старой кнопке не шлёт «Готово» второй раз.
    Партнёру «Условия» говорят, как получить деньги."""
    from src.db import repo

    state = {"since": None}

    async def upsert(*a, **k):
        return SimpleNamespace(id=5, lang="ru", language_code="ru", balance=0, videos_done=0,
                               username=None, partner_since=state["since"])

    async def stats(*a, **k):
        return {"invited": 1, "earned": 0, "earned_kopecks": 32970}

    async def become_partner(_uid):
        state["since"] = state["since"] or datetime.now(timezone.utc)
        return state["since"]

    async def get_user(_uid):
        return None

    monkeypatch.setattr(repo, "upsert_user", upsert)
    monkeypatch.setattr(repo, "referral_stats", stats)
    monkeypatch.setattr(repo, "become_partner", become_partner)
    monkeypatch.setattr(repo, "get_user", get_user)
    monkeypatch.setattr(menu.settings, "support_contact", "@infoowner")
    monkeypatch.setattr(menu, "Message", _Msg)

    class _Bot:
        async def me(self):
            return SimpleNamespace(username="ClipLy_app")

    async def press(action):
        msg = _Msg()

        async def cb_answer(*a, **k):
            return None

        callback = SimpleNamespace(
            data=f"menu:{action}", message=msg, answer=cb_answer,
            from_user=SimpleNamespace(id=5, username=None, first_name="Т", language_code="ru"),
        )
        await menu.on_inline(callback, bot=_Bot())
        return msg

    first = await press("partner")
    (text, kb), = first.edited
    assert text.startswith("Вы партнёр") and text.endswith("Заработано: 329,70\u00a0₽")
    assert _rows(kb) == [[("Поделиться", "primary")], [("Условия программы", None)]]
    (done, _), = first.sent
    assert done.startswith("Готово, вы партнёр!") and done.endswith("Для выплаты напишите @infoowner.")

    again = await press("partner")
    assert again.edited and not again.sent, "второе нажатие повторило «Готово»"

    terms = await press("ref_terms")
    (text, _), = terms.sent
    assert text.startswith("Условия для партнёров") and "30% от суммы покупки" in text
    assert text.endswith("Для выплаты напишите @infoowner.")


def test_the_english_partner_reply_names_the_real_button():
    from src.bot.keyboards import main_keyboard

    labels = [b.text for row in main_keyboard("en").keyboard for b in row]
    referral = t("kb.referral", "en")
    assert referral in labels
    assert f"“{referral}”" in t("menu.partner", "en", percent=30, contact="support")
    assert f"“{referral}”" in t("menu.ref_terms_partner", "en", percent=30, contact="support")
