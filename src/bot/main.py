"""Точка входа бота.

Локальный Bot API server подключается через `TelegramAPIServer.from_base` —
это снимает лимит 20 МБ и поднимает его до 2 ГБ (§1).
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.methods import GetUpdates

from src.bot import marketing, notify
from src.bot.handlers import admin, common, fallback, marketing as marketing_handlers, menu, payments, video
from src.bot.keyboards import set_webapp_url
from src.bot.middlewares.audit import OperationalAudit
from src.bot.middlewares.erasure import ErasureGate
from src.core.config import settings
from src.core.i18n import DEFAULT_LANG, t
from src.core.logging import setup_logging
from src.db import repo
from src.storage.s3 import storage

log = logging.getLogger(__name__)

# Сколько ждём ответа на getUpdates сверх срока long polling.
POLL_SLACK_S = 20


class BotSession(AiohttpSession):
    """Сессия, в которой getUpdates не ждёт таймаут заливки роликов.

    aiogram ждёт ответа на getUpdates `session.timeout + polling_timeout`, у
    нас это 910 с. Соединение с api.telegram.org тихо рвётся раз в пару часов
    (в логе «Request timeout error»), и всё это время бот глух. 13.12.2026
    нажатия «Начать монтаж» пришли через три минуты, и человек решил, что
    сервер лёг. Ждать ответа могло прийтись до пятнадцати минут.
    """

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetUpdates):
            timeout = (method.timeout or 0) + POLL_SLACK_S
        return await super().make_request(bot, method, timeout)


def make_bot() -> Bot:
    # Отдача готового ролика — это заливка десятков мегабайт. Дефолтные 60 с
    # на неё не хватает: проверено, 24 МБ отваливались по таймауту, и юзер
    # оставался без файла при полностью успешном монтаже.
    if settings.bot_api_url:
        # local=True — aiogram знает, что file_path это путь на диске, а не URL.
        api = TelegramAPIServer.from_base(settings.bot_api_url.rstrip("/"), is_local=True)
        session = BotSession(api=api, timeout=settings.bot_upload_timeout_s)
        log.info("использую локальный Bot API: %s", settings.bot_api_url)
    else:
        session = BotSession(timeout=settings.bot_upload_timeout_s)
        log.warning(
            "BOT_API_URL пуст — работает облачный Bot API, лимит файла 20 МБ. "
            "Поднимите telegram-bot-api из docker-compose, чтобы принимать до 2 ГБ."
        )
    # Отказ Telegram из-за значка кнопки (кончился Premium у владельца) не
    # ломает сообщение: оно уходит ещё раз без значков (`bot/icons.py`).
    from src.bot.icons import IconFallback

    session.middleware(IconFallback())
    return Bot(
        token=settings.bot_token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


# Фоновые задачи держим за ссылку: цикл событий хранит их слабо, и сборщик
# мусора может снять задачу посреди работы.
_background: set[asyncio.Task] = set()


def _keep(task: asyncio.Task) -> None:
    _background.add(task)
    task.add_done_callback(_background.discard)


async def start_webapp(bot: Bot):
    """Сервер Mini App, туннель и кнопка меню. Любой сбой здесь не роняет бота.

    Чат работает и без приложения, поэтому упавший туннель — это предупреждение
    в логе и бот без кнопки, а не бот, который не запустился.
    """
    from aiogram.types import MenuButtonWebApp, WebAppInfo

    from src.webapp import tunnel as tunnels
    from src.webapp.server import start_server

    runner = tunnel = None
    try:
        runner = await start_server(bot, settings)
    except Exception as e:  # noqa: BLE001
        log.error("Mini App не поднялся (порт %s занят?): %s", settings.webapp_port, e)
        return None, None

    url = settings.webapp_url.strip()
    # Туннель отдельной службой: адрес лежит в файле и переживает перезапуск
    # бота. Служба не ответила — поднимаем свой, приложение важнее адреса.
    url_file = settings.webapp_tunnel_file.strip() if not url else ""
    if url_file:
        try:
            url = await tunnels.wait_for_url(Path(url_file), settings.webapp_tunnel_wait_s)
        except tunnels.TunnelError as e:
            log.error("служба туннеля не дала адрес (%s) — поднимаю туннель сам", e)
    if not url and settings.webapp_tunnel:
        try:
            binary = await asyncio.to_thread(tunnels.ensure_binary, settings.cloudflared_bin)
            tunnel = tunnels.Tunnel(
                binary, f"http://{settings.webapp_host}:{settings.webapp_port}"
            )
            url = await tunnel.start()
        except Exception as e:  # noqa: BLE001
            log.error("туннель для Mini App не поднялся: %s", e)
            tunnel = None
            url = ""
    if url and url_file:
        # И при своём туннеле тоже: служба поднимется позже — бот возьмёт её адрес.
        _keep(asyncio.create_task(tunnels.watch_url(Path(url_file), url)))
    if not url:
        log.warning("у Mini App нет публичного адреса — задайте WEBAPP_URL или WEBAPP_TUNNEL=1")
        return runner, tunnel

    set_webapp_url(url)
    try:
        # Кнопка меню общая для всех чатов: адрес туннеля меняется на каждом
        # запуске, и старые чаты подхватывают свежий без единого сообщения.
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text=t("btn.menu", DEFAULT_LANG), web_app=WebAppInfo(url=url)
            )
        )
        log.info("Mini App: %s", url)
        # Кнопки в чатах, где у пользователя своя подпись, хранят старый адрес —
        # перевешиваем фоном, чтобы не задерживать старт.
        from src.bot.handlers.common import refresh_menu_buttons

        asyncio.create_task(refresh_menu_buttons(bot))
    except Exception as e:  # noqa: BLE001
        log.error("не смог поставить кнопку меню: %s", e)
    return runner, tunnel


# Паузы между попытками достучаться до Telegram на старте. Первый же вызов к
# нему — `get_me`, и раньше любой его сбой означал выход процесса с ошибкой.
GET_ME_DELAYS = (3, 6, 12, 24)


async def _get_me_persistently(bot: Bot):
    """`get_me` с повторами: короткий сбой Telegram не должен ронять процесс.

    3 ноября 2026 сеть сервера перестала доходить до api.telegram.org, и бот
    встал в петлю: `get_me` → TelegramServerError → выход с кодом 1 → systemd
    поднимает заново, раз в две минуты. Цена петли выше, чем кажется: Mini App
    живёт в ЭТОМ же процессе и поднимается ПОСЛЕ `get_me`, а адрес туннеля
    выдаётся на каждом запуске новый — то есть кнопка в чате у всех
    пользователей протухала каждые две минуты.

    Повторов пять, а не бесконечность: процесс, который ничего не может,
    держать смысла нет — дальше дело systemd.

    ⚠ Паузы между попытками — не всё время ожидания. Сама попытка упирается в
    таймаут сессии (`bot_upload_timeout_s`, он большой ради заливки роликов), и
    на замере в бою один `get_me` висел две минуты. То есть пять попыток — это
    порядка десяти минут жизни процесса, а не минута. Для петли это даже к
    лучшему: адрес туннеля меняется на каждом запуске, и чем реже запуск, тем
    реже протухает кнопка приложения в чате.
    """
    last: Exception | None = None
    for attempt, delay in enumerate((*GET_ME_DELAYS, 0), start=1):
        try:
            return await bot.get_me()
        except Exception as e:  # noqa: BLE001 — сеть, таймаут, 5xx — причина одна
            last = e
            if not delay:
                break
            log.warning(
                "Telegram не ответил на get_me (попытка %d): %s — повтор через %d с",
                attempt, e, delay,
            )
            await asyncio.sleep(delay)
    raise SystemExit(f"Telegram недоступен: {last}")


async def sync_bot_name(bot: Bot, current: str | None) -> None:
    """Имя бота в Telegram — то же, что в приветствии и в приложении.

    Название одно (`Settings.brand_name`), а имя бота задавалось отдельно в
    @BotFather и разошлось с ним. Вызов идёт, только когда имена различаются:
    у `setMyName` жёсткий лимит частоты, и дёргать его на каждом старте нельзя.
    Сбой здесь — предупреждение, а не повод не запуститься.
    """
    brand = settings.brand_name.strip()
    if not brand or brand == (current or ""):
        return
    try:
        await bot.set_my_name(name=brand)
        log.info("имя бота в Telegram: «%s» → «%s»", current, brand)
    except Exception as e:  # noqa: BLE001
        log.warning("имя бота сменить не удалось (поменяйте в @BotFather): %s", e)


async def main() -> None:
    setup_logging(settings.log_level)
    if not settings.bot_token:
        raise SystemExit("BOT_TOKEN не задан в .env")

    repo.init_engine(settings)
    await storage.ensure_bucket_async()

    bot = make_bot()
    me = await _get_me_persistently(bot)
    log.info("бот @%s запущен", me.username)
    await sync_bot_name(bot, me.first_name)

    dp = Dispatcher()
    dp.message.outer_middleware(ErasureGate())
    dp.callback_query.outer_middleware(ErasureGate())
    dp.pre_checkout_query.outer_middleware(ErasureGate())
    dp.message.outer_middleware(OperationalAudit())
    dp.callback_query.outer_middleware(OperationalAudit())
    # Первым: сообщения из групп не должны доходить до обработчиков личного чата.
    dp.include_router(notify.router)
    dp.include_router(admin.router)
    dp.include_router(marketing_handlers.router)
    dp.include_router(payments.router)
    dp.include_router(common.router)
    dp.include_router(video.router)
    # До fallback: кнопки нижней клавиатуры шлют обычный текст, а тот ловит всё.
    dp.include_router(menu.router)
    # Клавиатуру один раз довозим тем, у кого её ещё нет: прежняя версия
    # бота свою сняла, а новая приходит только вместе с сообщением.
    dp.message.middleware(menu.KeyboardOnce())
    # Последним: подбирает текст, который не взял никто, включая старые кнопки.
    dp.include_router(fallback.router)

    # Start audit cursor before both user-facing entry points accept actions.
    try:
        notify.prepare_activity_state()
    except OSError as exc:
        log.warning("уведомления: не удалось подготовить состояние (%s)", type(exc).__name__)
    runner, tunnel = await start_webapp(bot)
    marketing_task = None
    try:
        # Пока бот перезапускается, Telegram копит в том числе successful_payment.
        await bot.delete_webhook(drop_pending_updates=False)
        # Задачи, шедшие во время рестарта, иначе доделались бы в тишину.
        await video.resume_watchers(bot)
        _keep(asyncio.create_task(notify.run(bot)))
        # The task also prunes old delivery metadata, even when all optional
        # outgoing messages are disabled.
        marketing_task = asyncio.create_task(marketing.run(bot, settings))
        _keep(marketing_task)
        await dp.start_polling(bot)
    finally:
        if marketing_task is not None:
            marketing_task.cancel()
            await asyncio.gather(marketing_task, return_exceptions=True)
        if tunnel is not None:
            await tunnel.stop()
        if runner is not None:
            await runner.cleanup()
        await bot.session.close()
        await repo.dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
