"""Обрыв связи между вторым воркером и главным сервером посреди монтажа.

Очередь, база и хранилище второго воркера — на другом сервере, за ssh-туннелем
(deploy/README.md, «Второй воркер»). Связь там пропадает на минуты, и до этих
правок у обрыва было два исхода, оба плохие: ролик падал на первой же записи
прогресса, а если обрыв приходился на долгий этап без записей — сторож
возвращал токен за ролик, который воркер потом всё равно отдавал.

Теперь: монтаж идёт дальше, готовый ролик ждёт связи, а итог пишется только
если задачу ещё не сняли. База и Redis здесь — двойники: проверяются решения
воркера. Само условие в SQL проверено на настоящем Postgres в `test_money.py`.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from src.core.config import Settings
from src.worker import tasks


class FakeRedis:
    def __init__(self) -> None:
        self.keys: dict[str, tuple[str, float | None]] = {}
        self.down = False

    async def set(self, key, value, ex=None):
        if self.down:
            raise ConnectionRefusedError("туннель лежит")
        self.keys[key] = (value, ex)

    async def delete(self, *keys):
        if self.down:
            raise ConnectionRefusedError("туннель лежит")
        for key in keys:
            self.keys.pop(key, None)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Воркер с готовым «монтажом»: всё вокруг него подменено и записывает,
    что с ним делали."""
    job = SimpleNamespace(
        id="job-1", user_id=42, preset="pulse", options=None, source_local_path=None,
        source_key="sources/job-1/source.mp4", top_source_key=None, edl=None, root_id=None,
    )
    seen = SimpleNamespace(
        job=job, redis=FakeRedis(), uploads=[], deleted=[], finished=[], failed=[],
        refunded=[], bumped=[], sleeps=[], running=True, db_down=False,
    )
    out = tmp_path / "result.mp4"
    out.write_bytes(b"video")

    async def get_job(job_id):
        return job

    async def took(job_id, *, resume=False):
        return True

    async def update_job(job_id, **values):
        if seen.db_down:
            raise ConnectionRefusedError("туннель лежит")

    async def finish_if_running(job_id, **values):
        if seen.db_down:
            raise ConnectionRefusedError("туннель лежит")
        seen.finished.append(values)
        return seen.running

    async def mark_failed(job_id, error, *, code="failed"):
        if seen.db_down:
            raise ConnectionRefusedError("туннель лежит")
        seen.failed.append(code)

    async def refund(job_id):
        seen.refunded.append(job_id)
        return True

    async def bump(user_id):
        seen.bumped.append(user_id)

    async def fetch(j, dst):
        return Path(dst)

    async def no_file(j, dst):
        return None

    async def upload(path, key, *, content_type=None):
        seen.uploads.append(key)
        return key

    async def delete(key):
        seen.deleted.append(key)

    async def process_video(src, work, *, progress, **k):
        await progress("Монтирую", 0.5, "render")
        edl = SimpleNamespace(out_duration=12.0, model_dump_json=lambda: "{}")
        return SimpleNamespace(
            output=out, edl=edl, info=SimpleNamespace(duration=12.0),
            asr=SimpleNamespace(words=[], language="ru"), timings={}, edl_from_llm=True,
            summary=lambda: {},
        )

    async def sleep(seconds):
        seen.sleeps.append(seconds)
        if len(seen.sleeps) >= 3:  # связь вернулась
            seen.db_down = False
            seen.redis.down = False

    monkeypatch.setattr(tasks, "settings", Settings(_env_file=None, work_dir=tmp_path / "work"))
    monkeypatch.setattr(tasks.repo, "get_job", get_job)
    monkeypatch.setattr(tasks.repo, "mark_running", took)
    monkeypatch.setattr(tasks.repo, "update_job", update_job)
    monkeypatch.setattr(tasks.repo, "finish_if_running", finish_if_running)
    monkeypatch.setattr(tasks.repo, "mark_failed", mark_failed)
    monkeypatch.setattr(tasks.repo, "refund_job", refund)
    monkeypatch.setattr(tasks.repo, "bump_videos_done", bump)
    monkeypatch.setattr(tasks, "fetch_source", fetch)
    monkeypatch.setattr(tasks, "fetch_top_source", no_file)
    monkeypatch.setattr(tasks, "fetch_music", no_file)
    monkeypatch.setattr(tasks, "process_video", process_video)
    monkeypatch.setattr(tasks.storage, "upload", upload)
    monkeypatch.setattr(tasks.storage, "delete", delete)
    monkeypatch.setattr(tasks.asyncio, "sleep", sleep)
    return seen


async def run(world):
    return await tasks.process_job({"redis": world.redis}, "job-1")


async def test_a_reel_is_finished_as_before_when_the_link_is_fine(world):
    got = await run(world)
    assert got["result_key"] == world.uploads[0]
    assert world.finished[0]["result_key"] == world.uploads[0]
    assert world.finished[0]["stage"] == "done"
    assert world.bumped == [42]
    assert '"done"' in world.redis.keys[tasks.progress_key("job-1")][0]
    assert world.deleted == [] and world.failed == []


async def test_lost_progress_does_not_cost_the_reel(world, monkeypatch):
    """Полоса в чате — не часть ролика. Обрыв посреди монтажа раньше ронял
    задачу на первой же записи прогресса."""
    monkeypatch.setattr(tasks, "LINK_PATIENCE", 600.0)
    world.db_down = True
    world.redis.down = True
    real_set = world.redis.set

    async def first_beat_gets_through(key, value, ex=None):
        # Обрыв начался уже после того, как задача взята в работу.
        if key == tasks.heartbeat_key("job-1"):
            world.redis.keys[key] = (value, ex)
            return
        await real_set(key, value, ex=ex)

    monkeypatch.setattr(world.redis, "set", first_beat_gets_through)

    got = await run(world)

    assert got.get("result_key"), "ролик не доделан из-за обрыва связи"
    assert world.sleeps, "воркер не ждал связи"
    assert world.failed == [] and world.refunded == []
    assert len(world.finished) == 1


async def test_a_reel_the_watchdog_already_refunded_is_not_handed_over(world):
    """Обрыв длиннее терпения: сторож вернул токен и сказал пользователю про
    неудачу. Готовый ролик поверх этого — видео вдобавок к возврату."""
    world.running = False

    got = await run(world)

    assert got == {"job_id": "job-1", "skipped": "reaped"}
    assert world.deleted == world.uploads, "результат снятой задачи остался в хранилище"
    assert tasks.progress_key("job-1") not in world.redis.keys or '"done"' not in (
        world.redis.keys[tasks.progress_key("job-1")][0]
    ), "наблюдателю сказано «готово» про снятую задачу"
    assert world.bumped == []
    assert world.failed == [], "приговор сторожа переписан"


async def test_without_patience_a_dead_database_fails_at_once(world):
    """Главный сервер: база рядом, ждать нечего — поведение прежнее."""
    assert tasks.LINK_PATIENCE == 0

    async def dead(job_id, **values):
        raise ConnectionRefusedError("базы нет")

    tasks.repo.finish_if_running = dead  # world уже подменил — меняем двойника
    with pytest.raises(ConnectionRefusedError):
        await run(world)
    assert world.sleeps == []


async def test_a_failure_during_an_outage_does_not_hide_the_real_error(world, monkeypatch):
    """Ролик упал, а базы нет: наружу выходит ошибка ролика, задачу снимет сторож."""

    async def broken(src, work, **k):
        raise tasks.JobError("нет речи", "no_speech")

    monkeypatch.setattr(tasks, "process_video", broken)
    world.db_down = True
    monkeypatch.setattr(tasks.asyncio, "sleep", lambda s: _never_back(world, s))

    with pytest.raises(tasks.JobError):
        await run(world)
    assert world.refunded == [], "возврат без записи отказа — сторож вернул бы второй раз"


async def _never_back(world, seconds):
    world.sleeps.append(seconds)


async def test_waiting_gives_up_after_the_patience(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(tasks, "LINK_PATIENCE", 600.0)
    monkeypatch.setattr(tasks.time, "monotonic", lambda: clock[0])

    async def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(tasks.asyncio, "sleep", sleep)
    calls = []

    async def dead():
        calls.append(1)
        raise ConnectionResetError("обрыв")

    with pytest.raises(ConnectionResetError):
        await tasks.through_outage("проба", dead)
    assert clock[0] >= 600 + tasks.JOB_HEARTBEAT_TTL
    assert len(calls) > 10


async def test_a_missing_file_is_not_an_outage(monkeypatch):
    monkeypatch.setattr(tasks, "LINK_PATIENCE", 600.0)
    calls = []

    async def gone():
        calls.append(1)
        raise FileNotFoundError("sources/x/source.mp4")

    with pytest.raises(FileNotFoundError):
        await tasks.through_outage("проба", gone)
    assert calls == [1]


async def test_the_pulse_of_a_remote_worker_outlives_the_outage(monkeypatch):
    """Сторож судит по пульсу: у второго воркера он живёт всё терпение."""
    redis = FakeRedis()
    async with tasks.heartbeat(redis, "job-1"):
        assert redis.keys[tasks.heartbeat_key("job-1")][1] == tasks.JOB_HEARTBEAT_TTL
    monkeypatch.setattr(tasks, "LINK_PATIENCE", 600.0)
    async with tasks.heartbeat(redis, "job-1"):
        assert redis.keys[tasks.heartbeat_key("job-1")][1] == 600
