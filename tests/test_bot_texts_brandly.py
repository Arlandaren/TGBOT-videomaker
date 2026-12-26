"""Тексты и разметка экранов бота по скриншотам владельца.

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


def test_welcome_buttons_green_trial_and_neutral_channel():
    kb = keyboards.welcome_inline_keyboard("ru", trial=True)
    assert _rows(kb) == [[("🎁 Попробовать бесплатно", "success")], [("Официальный канал", None)], [("Напоминания и предложения", None)]]
    assert kb.inline_keyboard[0][0].web_app.url == "https://example.trycloudflare.com/?screen=edit"
    assert kb.inline_keyboard[1][0].url == "https://t.me/brand_channel"


def test_trial_welcome_falls_back_without_current_app_url():
    keyboards.set_webapp_url(None)
    assert keyboards.welcome_inline_keyboard("ru", trial=True).inline_keyboard[0][0].callback_data == "menu:start"


def test_no_channel_button_without_a_channel(monkeypatch):
    monkeypatch.setattr(keyboards.settings, "channel_url", "")
    assert _rows(keyboards.welcome_inline_keyboard("ru")) == [[("Начать монтаж", "success")], [("Напоминания и предложения", None)]]


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_welcome_keeps_free_preview_terms_but_stays_short(lang):
    paid = common.welcome_text(lang, trial=False)
    trial = common.welcome_text(lang, trial=True)
    assert len(paid) <= 140
    assert len(trial) <= 225
    assert t("start.trial", lang) in trial and t("start.trial", lang) not in paid
    assert len(t("start.steps", lang)) <= 100
    assert "120" not in trial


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
    text = t("menu.referral", "ru", percent=30, second="", link="L", invited="0 человек",
             second_invited="", earned="0 токенов")
    assert text.endswith(
        "Приглашено: 0 человек\nЗаработано: 0 токенов\n\n"
        "Чтобы получать деньги вместо токенов, нажмите «Стать партнёром»."
    )
    assert _rows(keyboards.share_keyboard("https://t.me/x?start=1", "ru")) == [
        [("Поделиться", "primary")], [("💼 Стать партнёром", None)], [("Условия программы", None)],
    ]


def test_a_partner_sees_money_and_no_partner_button():
    """Просьба владельца 14.12.2026: без «самозанятых и ИП», партнёру — деньги."""
    from src.core.i18n import TEXTS, money_text

    text = t("menu.referral_partner", "ru", percent=30, second="", link="L", invited="1 человек",
             second_invited="", earned=money_text(32970, "ru"))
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
        "В FAQ собраны короткие ответы на частые вопросы: сколько стоит ролик и где смотреть цены, "
        "лимиты видео, как считаются токены и сколько хранятся готовые ролики.\n\n"
        "Если видео не проходит, монтаж завис, списались лишние токены или вопрос не из FAQ, "
        "напишите оператору. Разберёмся."
    )
    kb = keyboards.support_keyboard("ru")
    assert [[b.text for b in row] for row in kb.inline_keyboard] == [
        ["FAQ"], ["Оператор"], ["🇬🇧 English"], ["Напоминания и предложения"],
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
    assert "Один монтаж стоит 23 токена. Первое превью бесплатно, с водяным знаком." in text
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

    monkeypatch.setattr(menu.settings, "trial_videos", 1)
    db_user = SimpleNamespace(id=5, lang="ru", language_code="ru", interface_lang="ru",
                              balance=menu.settings.trial_tokens, videos_done=0, username=None,
                              partner_since=None, is_admin=False)

    async def upsert(*a, **k):
        return db_user

    async def stats(*a, **k):
        return {"invited": 0, "second_invited": 0, "earned": 0, "earned_kopecks": 0}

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
    if action == "start":
        (text, markup), = msg.sent
        assert "🎁 Первый ролик: бесплатное превью с водяным знаком" in text
        assert len(text) < 205 and "120 МиБ" not in text
        assert _rows(markup) == [[("🎁 Попробовать бесплатно", "success")]]
        assert markup.inline_keyboard[0][0].web_app.url == "https://example.trycloudflare.com/?screen=edit"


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
        return {"invited": 1, "second_invited": 0, "earned": 0, "earned_kopecks": 32970}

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
    assert f"“{referral}”" in t("menu.partner", "en", percent=30, second="", contact="support")
    assert f"“{referral}”" in t("menu.ref_terms_partner", "en", percent=30, second="", contact="support")


async def _press_referral(monkeypatch, action, *, partner=False, second=10):
    """Нажать кнопку «Реф. программы» на двойниках базы; вернуть сообщение."""
    from src.db import repo

    async def upsert(*a, **k):
        return SimpleNamespace(id=5, lang="ru", language_code="ru", balance=0, videos_done=0, username=None,
                               partner_since=datetime.now(timezone.utc) if partner else None)

    async def stats(*a, **k):
        return {"invited": 2, "second_invited": 5, "earned": 650, "earned_kopecks": 43960}

    async def become_partner(_uid):
        return datetime.now(timezone.utc)

    monkeypatch.setattr(repo, "upsert_user", upsert)
    monkeypatch.setattr(repo, "referral_stats", stats)
    monkeypatch.setattr(repo, "become_partner", become_partner)
    monkeypatch.setattr(menu.settings, "support_contact", "@infoowner")
    monkeypatch.setattr(menu.settings, "referral_second_percent", second)
    monkeypatch.setattr(menu, "Message", _Msg)

    class _Bot:
        async def me(self):
            return SimpleNamespace(username="ClipLy_app")

    async def cb_answer(*a, **k):
        return None

    msg = _Msg()
    callback = SimpleNamespace(
        data=f"menu:{action}", message=msg, answer=cb_answer,
        from_user=SimpleNamespace(id=5, username=None, first_name="Т", language_code="ru"),
    )
    await menu.on_inline(callback, bot=_Bot())
    return msg


async def test_the_referral_screen_tells_about_friends_of_friends(monkeypatch):
    """Просьба владельца 15.12.2026: с оплат друзей ваших друзей — ещё 10 %;
    заработок с них входит в «Заработано», а сколько их — отдельной строкой."""
    (text, _), = (await _press_referral(monkeypatch, "referral")).sent
    assert "30% от купленных им токенов на баланс. Оплаты тех, кого пригласят ваши друзья, принесут вам ещё 10%." in text
    assert "Приглашено: 2 человека\nДрузья друзей: 5 человек\nЗаработано: 6,5 токена" in text

    (text, _), = (await _press_referral(monkeypatch, "referral", partner=True)).sent
    assert "30% от суммы покупки. Оплаты тех, кого пригласят ваши друзья, принесут вам ещё 10%." in text
    assert text.endswith("Друзья друзей: 5 человек\nЗаработано: 439,60 ₽")

    (text, _), = (await _press_referral(monkeypatch, "ref_terms")).sent
    assert "Оплаты тех, кого он пригласит, принесут вам ещё 10%. Дальше по цепочке бонус не начисляется." in text
    (text, _), = (await _press_referral(monkeypatch, "ref_terms", partner=True)).sent
    assert text.startswith("Условия для партнёров") and "ещё 10%. Дальше по цепочке" in text

    done, _ = (await _press_referral(monkeypatch, "partner")).sent[0]
    assert "деньгами, а не токенами. Оплаты тех, кого пригласят ваши друзья, принесут вам ещё 10%." in done


async def test_without_the_second_circle_no_text_mentions_it(monkeypatch):
    for action, partner in (("referral", False), ("referral", True), ("ref_terms", False),
                            ("ref_terms", True), ("partner", False)):
        msg = await _press_referral(monkeypatch, action, partner=partner, second=0)
        for text, _ in msg.sent + msg.edited:
            assert "друзья друзей" not in text.lower() and "кого пригласи" not in text, (action, text)
            assert "{" not in text and "  " not in text, (action, text)


async def test_both_circles_hear_about_the_bonus_each_in_their_own_words(monkeypatch):
    """Оплатил друг друга: пригласившему — обычная весть, второму кругу — своя;
    заблокировавший бота первый не мешает второму узнать."""
    from src.bot.handlers import payments
    from src.db import repo

    async def bonuses(charge_id):
        return [(2, 0, 32970, 1), (1, 200, 0, 2)]

    async def get_user(uid):
        return SimpleNamespace(id=uid, lang="ru", language_code="ru", interface_lang="ru", balance=12)

    async def stats(*a, **k):
        return {"earned_kopecks": 32970}

    sent = []

    class _Bot:
        async def send_message(self, chat_id, text):
            if chat_id == 2:
                raise RuntimeError("bot was blocked by the user")
            sent.append((chat_id, text))

    monkeypatch.setattr(repo, "payment_bonuses", bonuses)
    monkeypatch.setattr(repo, "get_user", get_user)
    monkeypatch.setattr(repo, "referral_stats", stats)
    await payments.thank_referrer(_Bot(), "c1")
    assert sent == [(1, "🎁 Друг, которого пригласил ваш друг, оплатил пакет. Ваш бонус: +2 токена. "
                        "На балансе: 12 токенов.")]

    class _Open:
        def __init__(self):
            self.sent = []

        async def send_message(self, chat_id, text):
            self.sent.append((chat_id, text))

    async def money_bonuses(charge_id):
        return [(1, 0, 10990, 2)]

    monkeypatch.setattr(repo, "payment_bonuses", money_bonuses)
    bot = _Open()
    await payments.thank_referrer(bot, "w1")
    assert bot.sent == [(1, "🎁 Друг, которого пригласил ваш друг, оплатил пакет. Вам начислено: +109,90 ₽. "
                           "Всего заработано: 329,70 ₽.")]


async def test_terms_say_the_programme_is_off_when_it_is(monkeypatch):
    """Программа выключена (REFERRAL_PERCENT=0): «Условия» под старым сообщением
    не обещают ни 0 %, ни «ещё 10 %» с друзей друзей — платить их некому."""
    monkeypatch.setattr(menu.settings, "referral_percent", 0)
    for partner in (False, True):
        (text, _), = (await _press_referral(monkeypatch, "ref_terms", partner=partner)).sent
        assert text == t("menu.referral_off", "ru")
    assert menu._second_rule("ru") == ""
