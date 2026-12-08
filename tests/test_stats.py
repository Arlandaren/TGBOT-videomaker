"""Цифры для группы уведомлений: границы суток, счёт по базе, тексты, кто их видит."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from src.bot import notify, stats
from src.bot.stats import Pays, Period, Regs, Row, Videos
from src.db import repo
from src.db.models import Job, JobStatus, Payment, User

# 15:00 по Москве; московские сутки начались в 21:00 UTC накануне.
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
TODAY = datetime(2026, 12, 7, 21, 0, tzinfo=timezone.utc)


def test_days_are_moscow_days():
    got = stats.periods(NOW)
    assert [p.label for p in got] == ["Сегодня", "Вчера", "7 дней", "30 дней", "Всё время"]
    assert (got[0].since, got[0].until) == (TODAY, None)
    assert (got[1].since, got[1].until) == (TODAY - timedelta(days=1), TODAY)
    assert got[2].since == TODAY - timedelta(days=6)
    assert got[3].since == TODAY - timedelta(days=29)
    assert (got[4].since, got[4].until) == (None, None)
    # Час ночи по Москве — уже новый день, хотя в UTC ещё прежний.
    night = datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc)
    assert stats.periods(night)[0].since == datetime(2026, 12, 8, 21, 0, tzinfo=timezone.utc)


async def test_counts_come_from_the_tables(db):
    def user(n, created, **over):
        return User(id=n, first_name=f"u{n}", created_at=created, last_seen_at=created, **over)

    def job(n, status, created, finished=None, **over):
        return Job(user_id=n, status=status, created_at=created, finished_at=finished, **over)

    def pay(n, created, **over):
        return Payment(
            user_id=n, telegram_charge_id=uuid.uuid4().hex, payload="tokens",
            created_at=created, **over,
        )

    hour_ago = NOW - timedelta(hours=1)
    yesterday = TODAY - timedelta(hours=1)
    long_ago = NOW - timedelta(days=10)
    first = uuid.uuid4()
    async with repo.session() as s:
        s.add(user(1, hour_ago, videos_done=1))
        await s.flush()
        s.add_all([
            user(2, yesterday, referrer_id=1),
            user(3, long_ago),
            user(4, NOW - timedelta(days=100)),
        ])
        await s.flush()
        s.add_all([
            pay(1, hour_ago, stars=749, rub=0, tokens=240),
            pay(1, hour_ago, stars=0, rub=1099, tokens=240),
            pay(3, long_ago, stars=100, rub=0, tokens=23),
            job(1, JobStatus.DONE, hour_ago, hour_ago, id=first),
            # Пересборка из редактора и обложка — не новые ролики.
            job(1, JobStatus.DONE, hour_ago, hour_ago, root_id=first, version=2),
            job(1, JobStatus.DONE, hour_ago, hour_ago, root_id=first, kind="cover"),
            job(2, JobStatus.FAILED, yesterday),
            job(3, JobStatus.DONE, long_ago, long_ago),
            job(1, JobStatus.RUNNING, hour_ago),
            job(2, JobStatus.QUEUED, hour_ago),
        ])

    today, day_before, week, month, ever = await stats.collect(NOW)

    assert today.regs == Regs(total=1, with_reel=1, invited=0)
    assert day_before.regs == Regs(total=1, with_reel=0, invited=1)
    assert (week.regs.total, month.regs.total, ever.regs.total) == (2, 3, 4)

    assert today.pays == Pays(count=2, payers=1, stars=749, rub=1099, tokens=480)
    assert day_before.pays == Pays()
    assert week.pays == today.pays
    assert month.pays == Pays(count=3, payers=2, stars=849, rub=1099, tokens=503)
    assert ever.pays == month.pays

    assert today.videos == Videos(done=1, makers=1, rebuilds=1, failed=0)
    assert day_before.videos == Videos(failed=1)
    assert week.videos == Videos(done=1, makers=1, rebuilds=1, failed=1)
    assert month.videos == Videos(done=2, makers=2, rebuilds=1, failed=1)

    assert await stats.in_work() == (1, 1)
    text = await stats.report("videos", NOW)
    assert "монтируется 1, в очереди 1" in text
    assert "🆕 Регистраций: 4" in await stats.report("stats", NOW)


ROWS = [
    Row(Period("Сегодня"), Regs(12, 5, 2), Pays(3, 2, 1498, 1099, 720), Videos(25, 14, 4, 2)),
    Row(Period("Вчера"), Regs(), Pays(), Videos()),
]


def test_summary_names_all_three_and_the_money():
    text = stats.summary_text(ROWS, NOW)
    assert "08.12 15:00 МСК" in text
    assert "🆕 Регистраций: 12" in text
    assert "💰 Оплат: 3 · 1 498 ⭐ · 1 099 ₽" in text
    assert "🎬 Роликов: 25" in text
    # Пустой день — нули, а не пропуск и не «0 ⭐».
    empty = text.split("<b>Вчера</b>")[1]
    assert "🆕 Регистраций: 0" in empty and "💰 Оплат: 0\n" in empty and "⭐" not in empty


def test_each_command_tells_its_own_details():
    assert "<b>Сегодня</b> — 12 · с роликом 5 · по приглашению 2" in stats.regs_text(ROWS, NOW)
    assert "<b>Вчера</b> — 0\n" in stats.regs_text(ROWS, NOW)
    pays = stats.pays_text(ROWS, NOW)
    assert "<b>Сегодня</b> — 3 · платили 2 чел.\n1 498 ⭐ · 1 099 ₽ → 720 токенов" in pays
    assert pays.rstrip().endswith("<b>Вчера</b> — 0")
    videos = stats.videos_text(ROWS, NOW, running=1, queued=3)
    assert "Сейчас: монтируется 1, в очереди 3" in videos
    assert "<b>Сегодня</b> — 25 · у 14 чел. · пересборок 4 · не вышло 2" in videos
    assert "<b>Вчера</b> — 0\n" in videos


class Chat:
    """Сообщение из группы для обработчика: ответы и поставленное меню копятся."""

    def __init__(self, chat_id: int):
        self.chat = SimpleNamespace(id=chat_id)
        self.answers: list[str] = []
        self.menus: list[tuple[list[str], int]] = []
        self.bot = SimpleNamespace(set_my_commands=self._menu)

    async def answer(self, text):
        self.answers.append(text)

    async def _menu(self, commands, scope):
        self.menus.append(([c.command for c in commands], scope.chat_id))


def _group(monkeypatch, chat_id=-100):
    monkeypatch.setattr(notify, "load_state", lambda: notify.State(chat_id, NOW, NOW))
    monkeypatch.setattr(notify, "_menu_chat", None)


async def test_numbers_are_told_only_in_the_notify_group(monkeypatch):
    _group(monkeypatch)

    async def report(command):
        return f"цифры {command}"

    monkeypatch.setattr(stats, "report", report)
    ours, strangers = Chat(-100), Chat(-200)
    for name in ("stats", "regs", "pays", "videos"):
        await notify.on_stats(ours, SimpleNamespace(command=name))
        await notify.on_stats(strangers, SimpleNamespace(command=name))
    assert ours.answers == ["цифры stats", "цифры regs", "цифры pays", "цифры videos"]
    assert strangers.answers == [] and strangers.menus == []
    # Подсказка команд ставится группе один раз, а не на каждый ответ.
    assert ours.menus == [(["stats", "regs", "pays", "videos"], -100)]


async def test_a_database_failure_is_said_out_loud(monkeypatch):
    _group(monkeypatch)

    async def report(command):
        raise RuntimeError("база легла")

    monkeypatch.setattr(stats, "report", report)
    chat = Chat(-100)
    await notify.on_stats(chat, SimpleNamespace(command="stats"))
    assert len(chat.answers) == 1 and chat.answers[0].startswith("⚠")


async def test_a_group_turned_supergroup_keeps_its_commands(tmp_path, monkeypatch):
    path = tmp_path / "notify.json"
    notify.save_state(notify.State(-100, NOW, NOW), path)
    load, save = notify.load_state, notify.save_state
    monkeypatch.setattr(notify, "load_state", lambda: load(path))
    monkeypatch.setattr(notify, "save_state", lambda state: save(state, path))
    moved = SimpleNamespace(chat=SimpleNamespace(id=-100), migrate_to_chat_id=-100500)
    await notify.on_migrate(moved)
    assert load(path).chat_id == -100500
    # Чужая группа переехала — наша отметка не трогается.
    other = SimpleNamespace(chat=SimpleNamespace(id=-7), migrate_to_chat_id=-8)
    await notify.on_migrate(other)
    assert load(path).chat_id == -100500
