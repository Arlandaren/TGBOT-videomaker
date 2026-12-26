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
    return button("‹ Главная", "home")


def back_button(origin: UserNav | None = None) -> InlineKeyboardButton:
    if origin is not None and origin.queue_index >= 0:
        return button("‹ Очередь", "queue", origin.queue_index)
    return button("‹ Пользователи", "users", origin=origin)


def date(value: datetime) -> str:
    return value.astimezone(stats.MSK).strftime("%d.%m %H:%M")


async def home() -> Screen:
    now = datetime.now(timezone.utc)
    totals = await stats.today_totals(now)
    running, queued = await stats.in_work(all_tasks=True)
    revenue = stats.money(totals.pays)
    paid = stats.num(totals.pays.count) + (f" · {revenue}" if revenue else "")
    active = f" · {stats.num(queued + running)}" if queued or running else ""
    return (
        "<b>Админка ClipLy</b>\n\n"
        f"<b>Сегодня, МСК</b>\n"
        f"Регистрации: {stats.num(totals.regs.total)} · Ролики: {stats.num(totals.videos.done)}\n"
        f"Оплаты: {paid}",
        keyboard(
            [button("Пользователи", "users")],
            [button(f"Очередь{active}", "queue", 1 if running else 0), button("Отчёты", "stats")],
        ),
    )


def label(user: User) -> str:
    name = " ".join((user.first_name or "").split())
    return name or (f"@{user.username}" if user.username else str(user.id))


def _user_buttons(users: list[User], origin: UserNav | None) -> list[list[InlineKeyboardButton]]:
    names = [label(user)[:20] for user in users]
    rows = []
    for user, name in zip(users, names):
        if user.username and not name.startswith("@"):
            name = f"{name} · @{user.username}"[:36]
        elif names.count(name) > 1:
            name = f"{name} · {user.id}"
        mark = "⛔ " if user.is_blocked else ""
        rows.append([button(f"{mark}{name}", "user", user.id, origin)])
    return rows


async def users(origin: UserNav) -> Screen:
    page = await admin.list_users(
        abs(origin.cursor) or None, newer=origin.cursor < 0, blocked=origin.blocked,
    )
    if not page.users and origin.cursor:
        origin = origin.model_copy(update={"cursor": 0})
        page = await admin.list_users(blocked=origin.blocked)
    title = "Заблокированные" if origin.blocked else "Пользователи"
    if not page.users:
        description = "Нет заблокированных пользователей." if origin.blocked else "Регистраций пока нет."
    else:
        description = "" if origin.blocked else "Сначала новые"
    paging = []
    if page.has_newer:
        prev = origin.model_copy(update={"cursor": -page.users[0].id})
        paging.append(button("‹ Новее", "users", origin=prev))
    if page.has_older:
        nxt = origin.model_copy(update={"cursor": page.users[-1].id})
        paging.append(button("Старее ›", "users", origin=nxt))
    text = f"<b>{title}</b>" + (f"\n{description}" if description else "")
    filter_button = button(
        "‹ Все пользователи" if origin.blocked else "Заблокированные", "users",
        origin=UserNav(action="users", blocked=not origin.blocked),
    )
    return text, keyboard(
        [button("Найти пользователя", "search", origin=origin)],
        *_user_buttons(page.users, origin),
        paging,
        [filter_button, home_button()],
    )


def search_prompt(origin: UserNav | None) -> Screen:
    return (
        "<b>Поиск пользователя</b>\n\nНапишите имя, @username или Telegram ID.",
        keyboard([back_button(origin)]),
    )


def search_results(query: str, matches: list[User], origin: UserNav | None) -> Screen:
    if matches:
        summary = f"Найдено: {len(matches)}"
        if len(matches) == admin.PAGE_SIZE:
            summary = f"Показано {len(matches)}. Уточните имя или введите ID."
    else:
        summary = "Никого не нашли. Попробуйте Telegram ID, @username или другое имя."
    return f"<b>Поиск: {escape(query[:64])}</b>\n{summary}", keyboard(
        *_user_buttons(matches, origin),
        [button("Искать снова", "search", origin=origin), back_button(origin)],
    )


_JOB_STATUS = {
    JobStatus.QUEUED: "В очереди",
    JobStatus.RUNNING: "В работе",
    JobStatus.DONE: "Готово",
    JobStatus.FAILED: "Ошибка",
    JobStatus.CANCELLED: "Отменено",
}


def _job_label(job: Job, *, show_status: bool = True) -> str:
    kind = "Обложка" if job.kind == "cover" else "Ролик"
    if job.version > 1:
        kind += f" v{job.version}"
    parts = [kind]
    if show_status:
        parts.append(_JOB_STATUS[job.status])
    if job.status == JobStatus.RUNNING:
        parts.append(f"{job.progress:.0%}")
        if job.stage:
            parts.append(escape(job.stage))
    elif job.status == JobStatus.FAILED and job.error_code:
        parts.append(f"<code>{escape(job.error_code)}</code>")
    elif job.status == JobStatus.DONE and not job.delivered:
        parts.append("не доставлено")
    return " · ".join(parts)


def _identity(user: User) -> str:
    name = label(user)
    username = f" · @{escape(user.username)}" if user.username and name != f"@{user.username}" else ""
    return f"<b>{escape(name)}</b>{username}\nID: <code>{user.id}</code>"


def card(user: User, origin: UserNav | None, *, notice: str = "") -> Screen:
    is_admin = user.id in settings.admin_ids
    role = " · Администратор" if is_admin else ""
    blocked = " · Заблокирован" if user.is_blocked else ""
    text = f"{_identity(user)}{role}{blocked}\n\nБаланс: <b>{stats.num(user.balance)} токенов</b>"
    more = [button("История", "history", user.id, origin)]
    if not is_admin:
        more.append(button("Доступ", "access", user.id, origin))
    return (f"<b>{escape(notice)}</b>\n\n{text}" if notice else text), keyboard(
        [button("Начислить", "grant", user.id, origin), button("Написать", "message", user.id, origin)],
        more,
        [back_button(origin)],
    )


async def user_history(user: User, origin: UserNav | None) -> Screen:
    activity = await admin.user_activity(user.id)
    revenue = stats.money(stats.Pays(stars=activity.stars, rub=activity.rub))
    payments = f"<b>{stats.num(activity.payments)}</b>" + (f" · {revenue}" if revenue else "")
    last_payment = f"\nПоследняя оплата: {date(activity.last_paid_at)} МСК" if activity.last_paid_at else ""
    recent = "\n".join(
        f"{date(job.created_at)} · {_job_label(job)}\n<code>{job.id}</code>" for job in activity.jobs
    )
    return (
        f"<b>История пользователя</b>\n{_identity(user)}\n\n"
        f"С нами с {user.created_at.astimezone(stats.MSK):%d.%m.%Y} · визит {date(user.last_seen_at)} МСК\n"
        f"Оплаты: {payments}{last_payment}\n\n"
        f"<b>Задачи</b>\nГотово {activity.done} · активных {activity.active} · с ошибкой {activity.failed}\n"
        f"{recent or 'Задач пока нет.'}",
        keyboard([button("‹ Карточка", "user", user.id, origin)]),
    )


def user_access(user: User, origin: UserNav | None) -> Screen:
    buttons = []
    if user.id in settings.admin_ids:
        status = "Права администратора нельзя изменить здесь."
    else:
        status = "Пользователь заблокирован." if user.is_blocked else "Пользователь может пользоваться ботом."
        if user.is_blocked:
            buttons.append([button("Разблокировать", "unblock", user.id, origin)])
        else:
            buttons.append([button("Заблокировать", "block", user.id, origin)])
        if settings.admin_erasure_enabled:
            buttons.append([button("Удалить данные", "erase", user.id, origin)])
    return f"<b>Доступ пользователя</b>\n{_identity(user)}\n\n{status}", keyboard(
        *buttons, [button("‹ Карточка", "user", user.id, origin)],
    )


_QUEUE_FILTERS = [
    ("Ждут", JobStatus.QUEUED),
    ("В работе", JobStatus.RUNNING),
    ("Ошибки", JobStatus.FAILED),
]


async def queue(index: int) -> Screen:
    title, status = _QUEUE_FILTERS[index]
    now = datetime.now(timezone.utc)
    running, queued = await stats.in_work(all_tasks=True)
    jobs = await admin.queue_jobs(status, now)
    lines = [f"<b>Очередь · {title.lower()}</b>", ""]
    targets: dict[int, tuple[int, str]] = {}
    if not jobs:
        lines.append("За последние 24 часа ошибок не было." if status == JobStatus.FAILED
                     else "Нет задач в работе." if status == JobStatus.RUNNING else "Никто не ждёт.")
    elif status == JobStatus.FAILED:
        lines.append("За последние 24 часа · МСК")
    for job in jobs:
        stamp = (job.finished_at or job.created_at) if status == JobStatus.FAILED else (
            (job.started_at or job.created_at) if status == JobStatus.RUNNING else job.created_at
        )
        if status == JobStatus.FAILED:
            age = date(stamp)
        else:
            minutes = max(0, int((now - stamp).total_seconds() // 60))
            hours, rest = divmod(minutes, 60)
            age = f"{hours} ч {rest} мин" if hours else f"{minutes} мин"
        name = label(job.user) if job.user else str(job.user_id)
        number, _ = targets.setdefault(job.user_id, (len(targets) + 1, name))
        lines.append(f"{_job_label(job, show_status=False)} · {age} · №{number}")
    tabs = [button(("↻ " if ix == index else "") + name, "queue", ix)
            for ix, name in enumerate((f"Ждут {queued}", f"В работе {running}", "Ошибки"))]
    profiles = [button(f"№{number} · {name[:20]}", "user", uid, UserNav(action="user", queue_index=index))
                for uid, (number, name) in targets.items()]
    return "\n".join(lines), keyboard(
        tabs,
        *[profiles[offset:offset + 2] for offset in range(0, len(profiles), 2)],
        [home_button()],
    )


def extra_reports() -> Screen:
    return "<b>Другие отчёты</b>", keyboard(
        [button("Регистрации", "regs"), button("Ролики", "videos")],
        [button("Воронка", "funnel"), button("Расходы ИИ", "costs")],
        [button("‹ Отчёты", "stats")],
    )


async def analytics(section: str) -> Screen:
    if section == "stats":
        rows = await stats.collect(datetime.now(timezone.utc))
        return "<b>Отчёты · МСК</b>\n\n" + "\n\n".join(
            f"<b>{row.period.label}</b>\n"
            f"Регистрации: {stats.num(row.regs.total)} · Ролики: {stats.num(row.videos.done)}\n"
            f"Оплаты: {stats.num(row.pays.count)}"
            + (f" · {stats.money(row.pays)}" if stats.money(row.pays) else "")
            for row in rows if row.period.label != "Всё время"
        ), keyboard(
            [button("Оплаты", "pays"), button("Журнал админов", "audit")],
            [button("Другие отчёты", "reports_more"), home_button()],
        )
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
        text = "\n".join(lines).lstrip() if lines else "Не удалось загрузить воронку. Попробуйте ещё раз."
    else:
        text = await stats.report(section, with_commands=False)
    back = button("‹ Отчёты", "stats") if section == "pays" else button("‹ Другие отчёты", "reports_more")
    return text, keyboard([back])


async def audit() -> Screen:
    labels = {"grant": "Начисление", "message": "Личное сообщение", "block": "Блокировка", "unblock": "Разблокировка"}
    outcomes = {"pending": "нет результата", "sent": "отправлено", "rejected": "отклонено",
                "unconfirmed": "не подтверждено"}
    blocked, granted = await admin.counters()
    lines = ["<b>Журнал админов · МСК</b>",
             f"Заблокировано: {blocked} · Выдано вручную: {stats.num(granted)} токенов"]
    for entry in await admin.recent_actions():
        label = labels.get(entry.action, "Действие")
        if entry.action == "grant" and entry.tokens is not None:
            label += f": +{stats.num(entry.tokens)} токенов"
        elif entry.outcome:
            label += f": {outcomes.get(entry.outcome, 'нет результата')}"
        lines.append(f"{date(entry.created_at)} · {label}\n"
                     f"<code>{entry.actor_id}</code> → <code>{entry.user_id}</code>")
    if len(lines) == 2:
        lines.append("Действий пока нет.")
    text = "\n\n".join(lines)
    return text, keyboard([button("‹ Отчёты", "stats")])
