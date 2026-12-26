"""Message and keyboard layouts for the private Telegram admin panel."""

from datetime import datetime, timezone
from html import escape

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.bot import stats
from src.core.config import settings
from src.db import admin, repo
from src.db.models import Job, JobStatus, User

Screen = tuple[str, InlineKeyboardMarkup]


class AdminNav(CallbackData, prefix="adm"):
    action: str
    value: int = 0


class UserNav(AdminNav, prefix="au"):
    # Preserve list filter and page when returning from a user's card.
    blocked: bool = False
    cursor: int = 0  # negative: browse toward newer accounts
    queue_index: int = -1


def button(text: str, action: str, value: int = 0, origin: UserNav | None = None) -> InlineKeyboardButton:
    route = AdminNav(action=action, value=value) if origin is None else origin.model_copy(
        update={"action": action, "value": value},
    )
    return InlineKeyboardButton(text=text, callback_data=route.pack())


def keyboard(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[row for row in rows if row])


def home_button() -> InlineKeyboardButton:
    return button("‹ В админку", "home")


def back_button(origin: UserNav | None = None) -> InlineKeyboardButton:
    if origin is not None and origin.queue_index >= 0:
        return button("‹ К задачам", "queue", origin.queue_index)
    return button("‹ К списку", "users", origin=origin)


def date(value: datetime) -> str:
    return value.astimezone(stats.MSK).strftime("%d.%m %H:%M")


async def home() -> Screen:
    now = datetime.now(timezone.utc)
    totals = await stats.today_totals(now)
    running, queued = await stats.in_work(all_tasks=True)
    revenue = stats.money(totals.pays)
    paid = stats.num(totals.pays.count) + (f" · {revenue}" if revenue else "")
    return (
        "<b>Админка ClipLy</b>\n\n"
        f"<b>Сегодня · {date(now)} МСК</b>\n"
        f"Регистрации: <b>{stats.num(totals.regs.total)}</b> · Новые ролики: <b>{stats.num(totals.videos.done)}</b>\n"
        f"Оплаты: <b>{paid}</b>\n\n"
        f"<b>Задачи сейчас</b>\n"
        f"В очереди: <b>{stats.num(queued)}</b> · В работе: <b>{stats.num(running)}</b>",
        keyboard(
            [button("🔎 Найти пользователя", "search")],
            [button("Пользователи", "users"), button("Задачи", "queue")],
            [button("Аналитика", "stats"), button("Журнал", "audit")],
            [button("↻ Обновить", "home")],
        ),
    )


def label(user: User) -> str:
    name = " ".join((user.first_name or "").split())
    return name or (f"@{user.username}" if user.username else str(user.id))


def _user_button(
    user: User, origin: UserNav | None, *, include_balance: bool = False,
) -> InlineKeyboardButton:
    name = label(user)
    identity = f"@{user.username}" if user.username and not name.startswith("@") else str(user.id)
    mark = "⛔ " if user.is_blocked else ""
    balance = f" · {stats.num(user.balance)} тк." if include_balance else ""
    return button(f"{mark}{name[:22]} · {identity}{balance}", "user", user.id, origin)


async def users(origin: UserNav) -> Screen:
    page = await admin.list_users(
        abs(origin.cursor) or None, newer=origin.cursor < 0, blocked=origin.blocked,
    )
    if not page.users and origin.cursor:
        origin = origin.model_copy(update={"cursor": 0})
        page = await admin.list_users(blocked=origin.blocked)
    title = "Пользователи › Заблокированные" if origin.blocked else "Пользователи"
    if not page.users:
        description = "Нет заблокированных пользователей." if origin.blocked else "Регистраций пока нет."
    else:
        description = "По дате регистрации. На кнопках — остаток токенов."
    paging = []
    if page.has_newer:
        prev = origin.model_copy(update={"cursor": -page.users[0].id})
        paging.append(button("‹ Новее", "users", origin=prev))
    if page.has_older:
        nxt = origin.model_copy(update={"cursor": page.users[-1].id})
        paging.append(button("Старее ›", "users", origin=nxt))
    return f"<b>{title}</b>\n{description}", keyboard(
        [button("🔎 Поиск", "search", origin=origin),
         button("Все" if origin.blocked else "Заблокированные", "users",
                origin=UserNav(action="users", blocked=not origin.blocked))],
        *[[_user_button(user, origin, include_balance=True)] for user in page.users],
        paging,
        [home_button()],
    )


def search_results(query: str, matches: list[User], origin: UserNav | None) -> Screen:
    if matches:
        summary = f"Найдено: {len(matches)}"
        if len(matches) == admin.PAGE_SIZE:
            summary = f"Показано {len(matches)}. Уточните имя или введите ID."
    else:
        summary = "Никого не нашли. Попробуйте Telegram ID, @username или другое имя."
    return f"<b>Поиск пользователей</b>\nЗапрос: {escape(query[:64])}\n{summary}", keyboard(
        *[[_user_button(user, origin)] for user in matches],
        [button("Искать снова", "search", origin=origin), button("‹ К списку", "users", origin=origin)],
        [home_button()],
    )


_JOB_STATUS = {
    JobStatus.QUEUED: "В очереди",
    JobStatus.RUNNING: "В работе",
    JobStatus.DONE: "Готово",
    JobStatus.FAILED: "Ошибка",
    JobStatus.CANCELLED: "Отменено",
}


def _job_label(job: Job) -> str:
    kind = "Обложка" if job.kind == "cover" else "Ролик"
    if job.version > 1:
        kind += f" v{job.version}"
    status = _JOB_STATUS[job.status]
    if job.status == JobStatus.RUNNING:
        stage = f" · {escape(job.stage)}" if job.stage else ""
        status += f" · {job.progress:.0%}{stage}"
    elif job.status == JobStatus.FAILED:
        if job.error_code:
            status += f" · <code>{escape(job.error_code)}</code>"
    elif job.status == JobStatus.DONE and not job.delivered:
        status += " · не доставлено"
    return f"{kind} · {status}"


async def card(user: User, origin: UserNav | None, *, notice: str = "") -> Screen:
    activity = await admin.user_activity(user.id)
    username = f" · @{escape(user.username)}" if user.username and label(user) != f"@{user.username}" else ""
    access = "Заблокирован" if user.is_blocked else "Доступ открыт"
    is_admin = user.id in settings.admin_ids
    role = " · Администратор" if is_admin else ""
    revenue = stats.money(stats.Pays(stars=activity.stars, rub=activity.rub))
    payments = f"<b>{stats.num(activity.payments)}</b>" + (f" · {revenue}" if revenue else "")
    last_payment = f"\nПоследняя: {date(activity.last_paid_at)} МСК" if activity.last_paid_at else ""
    recent = "\n".join(
        f"{date(job.created_at)} · {_job_label(job)} · <code>{str(job.id)[:8]}</code>"
        for job in activity.jobs
    )
    text = (
        f"<b>{escape(label(user))}</b>{username}\n"
        f"ID: <code>{user.id}</code> · {access}{role}\n"
        f"Регистрация: {user.created_at.astimezone(stats.MSK):%d.%m.%Y}\n"
        f"Последний визит: {date(user.last_seen_at)} МСК\n\n"
        f"Баланс: <b>{stats.num(user.balance)}</b> токенов\n"
        f"Подтверждённые оплаты: {payments}{last_payment}\n\n"
        f"<b>Задачи</b> · готово {stats.num(activity.done)} · активных {stats.num(activity.active)}"
        f" · с ошибкой {stats.num(activity.failed)}\n{recent or 'Задач пока нет.'}"
    )
    access_actions = []
    if not is_admin:
        access_actions.append(button("Разблокировать" if user.is_blocked else "Заблокировать",
                                     "unblock" if user.is_blocked else "block", user.id, origin))
        if settings.admin_erasure_enabled:
            access_actions.append(button("Удалить данные", "erase", user.id, origin))
    return (f"<b>{escape(notice)}</b>\n\n{text}" if notice else text), keyboard(
        [button("Начислить токены", "grant", user.id, origin), button("Написать", "message", user.id, origin)],
        access_actions,
        [button("↻ Обновить", "user", user.id, origin)],
        [back_button(origin), home_button()],
    )


_QUEUE_FILTERS = [
    ("В очереди", JobStatus.QUEUED, "Дольше всех ждут"),
    ("В работе", JobStatus.RUNNING, "Самые ранние из активных"),
    ("С ошибкой", JobStatus.FAILED, "Последние 24 часа"),
]


async def queue(index: int) -> Screen:
    title, status, caption = _QUEUE_FILTERS[index]
    now = datetime.now(timezone.utc)
    running, queued = await stats.in_work(all_tasks=True)
    jobs = await admin.queue_jobs(status, now)
    lines = [
        f"<b>Задачи › {title}</b>",
        f"Сейчас: в очереди {stats.num(queued)} · в работе {stats.num(running)}",
        "",
        f"{caption} · до 6 задач" if jobs else "В этом разделе задач нет.",
    ]
    for position, job in enumerate(jobs, start=1):
        stamp = job.finished_at or job.started_at or job.created_at
        if status == JobStatus.FAILED:
            age = f"{date(stamp)} МСК"
        else:
            minutes = max(0, int((now - stamp).total_seconds() // 60))
            hours, rest = divmod(minutes, 60)
            age = f"{hours} ч {rest} мин" if hours else f"{minutes} мин"
        lines.append(f"{position}. {_job_label(job)} · {age}\n"
                     f"    <code>{job.id}</code> · ID <code>{job.user_id}</code>")
    tabs = [button(("• " if ix == index else "") + name, "queue", ix)
            for ix, (name, _, _) in enumerate(_QUEUE_FILTERS)]
    # A user can own several jobs; expose the profile only once.
    targets = dict.fromkeys(job.user_id for job in jobs)
    profile_buttons = [button(f"Профиль {uid}", "user", uid, UserNav(action="user", queue_index=index))
                       for uid in targets]
    return "\n".join(lines), keyboard(
        tabs,
        *[profile_buttons[offset:offset + 2] for offset in range(0, len(profile_buttons), 2)],
        [button("↻ Обновить", "queue", index), home_button()],
    )


_ANALYTICS = (
    ("Сводка", "stats"), ("Регистрации", "regs"),
    ("Оплаты", "pays"), ("Ролики", "videos"),
    ("Воронка", "funnel"), ("Расходы ИИ", "costs"),
)


async def analytics(section: str) -> Screen:
    if section == "costs":
        rows = await repo.cost_report(days=7)
        total = sum(float(row["cost_usd"] or 0) for row in rows)
        details = [f"{escape(str(row['prompt']))}: {row['calls']} запросов · ${float(row['cost_usd'] or 0):.3f}"
                   for row in rows[:15]]
        if len(rows) > 15:
            details.append(f"Показано 15 из {len(rows)} категорий.")
        if not rows:
            details.append("За этот период вызовов нет.")
        text = "\n".join(["<b>Расходы ИИ за 7 дней</b>", f"Всего: ${total:.3f}", "", *details])
    elif section == "funnel":
        lines = await stats.funnel_lines("ru")
        text = "\n".join(lines).lstrip() if lines else "Не удалось загрузить воронку. Нажмите «Обновить»."
    else:
        text = await stats.report(section, with_commands=False)
        if section == "stats":
            blocked, granted = await admin.counters()
            text += f"\n\n<b>Модерация</b>\nЗаблокировано: {blocked} · Выдано вручную: {stats.num(granted)} токенов"
    tabs = [button(("• " if action == section else "") + name, action) for name, action in _ANALYTICS]
    return text, keyboard(tabs[:2], tabs[2:4], tabs[4:], [button("↻ Обновить", section), home_button()])


async def audit() -> Screen:
    labels = {"grant": "Начисление", "message": "Личное сообщение", "block": "Блокировка", "unblock": "Разблокировка"}
    outcomes = {"pending": "нет результата", "sent": "отправлено", "rejected": "отклонено",
                "unconfirmed": "не подтверждено"}
    lines = ["<b>Последние действия админов</b>", "До 10 записей · время МСК"]
    for entry in await admin.recent_actions():
        label = labels.get(entry.action, "Действие")
        if entry.action == "grant" and entry.tokens is not None:
            label += f": +{stats.num(entry.tokens)} токенов"
        elif entry.outcome:
            label += f": {outcomes.get(entry.outcome, 'нет результата')}"
        lines.append(f"{date(entry.created_at)} · {label}\n"
                     f"Админ <code>{entry.actor_id}</code> → ID <code>{entry.user_id}</code>")
    text = "\n\n".join(lines) if len(lines) > 2 else f"{lines[0]}\nДействий пока нет."
    return text, keyboard([button("↻ Обновить", "audit"), home_button()])
