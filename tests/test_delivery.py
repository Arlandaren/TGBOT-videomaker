"""Отдача готового ролика: обрыв связи не должен стоить пользователю монтажа."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter

from src.bot.handlers import video as mod
from src.db.models import Job

pytestmark = pytest.mark.anyio


@dataclass
class FakeJob:
    id: uuid.UUID
    user_id: int = 1
    preset: str = "glass"
    source_duration: float | None = 30.0
    result_duration: float | None = 20.0
    result_key: str | None = "results/r.mp4"


class FakeBot:
    """Бот, который падает первые `fail` раз, а потом отправляет."""

    def __init__(self, fail: int = 0, error: Exception | None = None) -> None:
        self.fail = fail
        self.error = error or TelegramNetworkError(method=None, message="reset by peer")
        self.calls = 0

    async def send_video(self, **kw):
        self.calls += 1
        if self.calls <= self.fail:
            raise self.error
        return "отправлено"


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Тесты не должны спать по-настоящему — но паузы всё равно замеряем."""
    slept: list[float] = []

    async def fake_sleep(sec: float) -> None:
        slept.append(sec)

    monkeypatch.setattr(mod.asyncio, "sleep", fake_sleep)
    return slept


def job() -> FakeJob:
    return FakeJob(id=uuid.uuid4())


async def test_sends_on_first_try(tmp_path):
    bot = FakeBot(fail=0)
    await mod._send_video(bot, 1, job(), tmp_path / "r.mp4", "glass")
    assert bot.calls == 1


async def test_survives_connection_reset(tmp_path, no_waiting):
    """Ровно тот случай, что был на живом ролике."""
    bot = FakeBot(fail=2)
    await mod._send_video(bot, 1, job(), tmp_path / "r.mp4", "glass")
    assert bot.calls == 3
    assert no_waiting == [mod.DELIVERY_BACKOFF, mod.DELIVERY_BACKOFF * 2]  # пауза растёт


async def test_gives_up_after_limit_and_raises(tmp_path, no_waiting):
    """Сдались — значит наверх летит ошибка, и задача остаётся неотданной."""
    bot = FakeBot(fail=99)
    with pytest.raises(TelegramNetworkError):
        await mod._send_video(bot, 1, job(), tmp_path / "r.mp4", "glass")
    assert bot.calls == mod.DELIVERY_ATTEMPTS
    assert len(no_waiting) == mod.DELIVERY_ATTEMPTS - 1  # после последней попытки не ждём


async def test_honours_retry_after(tmp_path, no_waiting):
    """Флуд-контроль сам называет паузу — слушаемся его, а не своей формулы."""
    bot = FakeBot(fail=1, error=TelegramRetryAfter(method=None, message="flood", retry_after=17))
    await mod._send_video(bot, 1, job(), tmp_path / "r.mp4", "glass")
    assert no_waiting == [17.0]


async def test_logic_errors_are_not_retried(tmp_path):
    """Не тот чат или слишком большой файл от повтора не починятся."""
    bot = FakeBot(fail=99, error=TelegramBadRequest(method=None, message="chat not found"))
    with pytest.raises(TelegramBadRequest):
        await mod._send_video(bot, 1, job(), tmp_path / "r.mp4", "glass")
    assert bot.calls == 1


async def test_the_video_is_sent_with_its_real_frame(tmp_path, monkeypatch):
    """Без ширины и высоты iPhone показывал вертикальный ролик растянутым почти в квадрат."""
    from src.pipeline import probe as probe_mod

    class Info:
        width, height, duration = 1080, 1920, 31.77

    monkeypatch.setattr(probe_mod, "probe", lambda _p: Info())
    sent = {}

    class Bot:
        async def send_video(self, **kw):
            sent.update(kw)

    await mod._send_video(Bot(), 1, job(), tmp_path / "r.mp4", "glass")
    assert (sent["width"], sent["height"], sent["duration"]) == (1080, 1920, 32)


async def test_an_unreadable_file_is_still_sent(tmp_path):
    """Не прочитали размеры — отправляем как раньше, а не теряем ролик."""
    bot = FakeBot(fail=0)
    await mod._send_video(bot, 1, job(), tmp_path / "missing.mp4", "glass")
    assert bot.calls == 1


async def test_a_failure_report_survives_the_html_parser(tmp_path, monkeypatch):
    """Бот говорит с Telegram в режиме HTML, а текст исключения HTML не знает.

    Угловая скобка из `<class 'aiohttp...'>` делала сообщение невалидной
    разметкой, Telegram его отклонял, а `_safe_edit` ошибку глотал — и
    пользователь оставался смотреть на полосу прогресса, так и не узнав, что
    ролик готов и его можно забрать кнопкой.
    """
    edits: list[str] = []

    class Bot:
        async def edit_message_text(self, text, **kw):
            # Как сам Telegram: незакрытый тег — отказ.
            import re

            tags = re.findall(r"<[^>]*>?", text)
            bad = [tag for tag in tags if not re.fullmatch(r"</?(b|i|u|s|code|pre|a)[^<]*>", tag)]
            if bad:
                raise TelegramBadRequest(method=None, message=f"can't parse entities: {bad}")
            edits.append(text)

    async def one_job(_id):
        return FakeJob(id=uuid.uuid4())

    monkeypatch.setattr(mod.repo, "get_job", one_job)
    monkeypatch.setattr(mod.repo, "clean_export_unlocked", AsyncMock(return_value=True))
    monkeypatch.setattr(mod.repo, "get_user", lambda _id: _none())
    monkeypatch.setattr(
        mod.storage, "download", lambda *a, **k: _boom("<class 'aiohttp.Timeout'> & co")
    )

    await mod._deliver(Bot(), 1, 2, "job-1", "glass")

    assert edits, "сообщение пользователю не прошло разметку и потерялось"
    # Причина — в лог, не покупателю: сырое исключение в чате выглядит как
    # сломанный продукт (16.11.2026).
    assert "aiohttp" not in edits[-1]
    assert edits[-1] == mod.t("video.not_sent", None)


async def _none():
    return None


async def _boom(message: str):
    raise RuntimeError(message)


# ------------------------------------------------------------ музыка из рилса


def _job_for_caption(**over):
    base = dict(user_id=1, source_duration=30.0, result_duration=25.0, preset="pulse", music_key=None, edl={})
    base.update(over)
    return SimpleNamespace(**base)


def test_the_caption_says_when_the_reel_music_was_lost():
    from src.bot.handlers.video import _caption
    from src.core.i18n import t

    lost = t("video.caption_music_lost", "ru")
    assert lost in _caption(_job_for_caption(music_key="k", edl={"music": None}), "ru")
    used = {"music": {"source": "reel", "track": "reel", "gain_db": 0.0, "duck_db": -12.0}}
    assert lost not in _caption(_job_for_caption(music_key="k", edl=used), "ru")
    assert lost not in _caption(_job_for_caption(), "ru")


def test_the_caption_counts_processing_not_time_in_the_queue():
    created = datetime(2026, 12, 16, tzinfo=timezone.utc)
    started = created + timedelta(minutes=15)
    job = Job(
        created_at=created, started_at=started, finished_at=started + timedelta(seconds=134),
        source_duration=16, result_duration=15, preset="heavyweight",
    )

    details = "16 с → 15 с · вырезано 1 с пауз · стиль: Очень крупный"
    assert mod._caption(job, "ru") == f"Время генерации: 2 мин 14 с\nДетали:\n{details}"
    assert mod._caption(job, "en").startswith("Generation time: 2 min 14 s\nDetails:\n")

    job.started_at = None
    assert mod._caption(job, "ru") == details


async def test_the_rerender_caption_uses_its_own_time(tmp_path, monkeypatch):
    job = _job_for_caption(id=uuid.uuid4(), duration_seconds=970)
    progress = json.dumps({"stage": "done", "result_key": "rerender.mp4", "duration_seconds": 15})
    queue = SimpleNamespace(get=AsyncMock(return_value=progress), close=AsyncMock())
    monkeypatch.setattr(mod.settings, "work_dir", tmp_path)
    monkeypatch.setattr(mod, "get_queue", AsyncMock(return_value=queue))
    monkeypatch.setattr(mod, "_lang_for_job", AsyncMock(return_value="ru"))
    monkeypatch.setattr(mod.repo, "get_job", AsyncMock(return_value=job))
    monkeypatch.setattr(mod, "_fetch_for_chat", AsyncMock(return_value=False))
    monkeypatch.setattr(mod.repo, "clean_export_unlocked", AsyncMock(return_value=True))
    bot = SimpleNamespace(send_video=AsyncMock(), edit_message_text=AsyncMock())

    await mod._watch_rerender(bot, 1, 2, str(job.id), "glass")

    assert bot.send_video.call_args.kwargs["caption"].startswith("Время генерации: 15 с\nДетали:\n")


# ------------------------------------------------------------------ мастер и копия для чата
#
# Кирилл 13.12.2026: «как будто качество чуть похуже стало». Мастер — в полном
# качестве, в чат уходит копия под 50 МБ и честно говорит об этом в подписи.


class Shelf:
    """Хранилище: ключ → байты."""

    def __init__(self, **files: bytes) -> None:
        self.files = dict(files)

    async def exists(self, key):
        return key in self.files

    async def download(self, key, path):
        if key not in self.files:
            raise FileNotFoundError(key)
        path.write_bytes(self.files[key])
        return path


async def test_the_cover_caption_includes_its_generation_time(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.settings, "work_dir", tmp_path)
    monkeypatch.setattr(mod, "storage", Shelf(**{"cover.jpg": b"cover"}))
    job = SimpleNamespace(id=uuid.uuid4(), result_key="cover.jpg", duration_seconds=3.2)
    bot = SimpleNamespace(send_document=AsyncMock())

    await mod._send_cover(bot, 1, job, "en", tag="deliver")

    assert "Generation time: 3 s" in bot.send_document.call_args.kwargs["caption"]


async def test_the_chat_gets_the_copy_and_is_told_where_the_full_quality_is(tmp_path, monkeypatch):
    shelf = Shelf(**{"results/r.mp4": b"master", "results/r.chat.mp4": b"chat"})
    monkeypatch.setattr(mod, "storage", shelf)
    dst = tmp_path / "d.mp4"
    assert await mod._fetch_for_chat("results/r.mp4", dst) is True
    assert dst.read_bytes() == b"chat"

    sent: list[dict] = []

    class Bot(FakeBot):
        async def send_video(self, **kw):
            sent.append(kw)
            return "ok"

    await mod._send_video(Bot(), 1, job(), dst, "glass", "ru", squeezed=True)
    assert "В полном качестве ролик доступен в приложении" in sent[0]["caption"]


async def test_without_a_copy_the_master_goes_and_the_caption_stays_plain(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "storage", Shelf(**{"results/r.mp4": b"master"}))
    dst = tmp_path / "d.mp4"
    assert await mod._fetch_for_chat("results/r.mp4", dst) is False
    assert dst.read_bytes() == b"master"
    sent: list[dict] = []

    class Bot(FakeBot):
        async def send_video(self, **kw):
            sent.append(kw)
            return "ok"

    await mod._send_video(Bot(), 1, job(), dst, "glass", "ru")
    assert "полном качестве" not in sent[0]["caption"]
