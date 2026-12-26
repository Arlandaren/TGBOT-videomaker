"""HTTP-сторона Mini App: авторизация, протокол загрузки кусками, ссылки на ролик.

Сюда вынесено то, что проверяется без базы и хранилища. Постановка задачи в
очередь (списание, S3, Redis) проверена прогоном на живом стенде.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.core.config import Settings
from src.webapp.auth import sign_init_data
from src.webapp.server import check_media_token, create_app, media_token

TOKEN = "123456:TEST-token"


def init_data(user_id: int = 42) -> str:
    return sign_init_data(
        {"auth_date": str(int(time.time())), "user": json.dumps({"id": user_id, "first_name": "Т"})},
        TOKEN,
    )


def auth(user_id: int = 42) -> dict[str, str]:
    return {"Authorization": f"tma {init_data(user_id)}"}


@pytest.fixture
async def client(tmp_path, monkeypatch):
    from src.db import repo

    async def no_user(_user_id):  # язык ответа — по клиенту; база этим ручкам не нужна
        return None

    monkeypatch.setattr(repo, "get_user", no_user)
    async def locked(_user_id):
        return False
    monkeypatch.setattr(repo, "clean_export_unlocked", locked)
    cfg = Settings(_env_file=None, bot_token=TOKEN, work_dir=tmp_path, webapp_chunk_mb=1,
                   webapp_max_upload_mb=5)
    app = create_app(bot=None, cfg=cfg)  # type: ignore[arg-type] — бот этим ручкам не нужен
    async with TestClient(TestServer(app)) as c:
        yield c


async def test_api_without_signature_is_refused(client):
    r = await client.post("/api/uploads", json={"size": 10})
    assert r.status == 401


async def test_api_with_a_foreign_bot_signature_is_refused(client):
    forged = sign_init_data({"auth_date": str(int(time.time())), "user": '{"id": 42}'}, "1:other")
    r = await client.post("/api/uploads", json={"size": 10}, headers={"Authorization": f"tma {forged}"})
    assert r.status == 401


async def test_the_index_page_is_public(client):
    """Страницу отдаём без подписи: подпись появляется только внутри Telegram."""
    r = await client.get("/")
    assert r.status == 200
    assert "telegram-web-app.js" in await r.text()


async def test_a_file_over_the_limit_is_refused_before_any_byte(client):
    r = await client.post("/api/uploads", json={"size": 6 * 1024 * 1024}, headers=auth())
    assert r.status == 413


async def test_chunks_resume_from_where_the_server_stopped(client):
    body = bytes(range(256)) * 12  # 3072 байта
    r = await client.post("/api/uploads", json={"size": len(body), "name": "a.mp4"}, headers=auth())
    upload_id = (await r.json())["upload_id"]
    url = f"/api/uploads/{upload_id}"

    r = await client.put(f"{url}?offset=0", data=body[:1000], headers=auth())
    assert (await r.json())["received"] == 1000

    # Ответ потерялся, клиент шлёт тот же кусок снова — второй раз не дописываем.
    r = await client.put(f"{url}?offset=0", data=body[:1000], headers=auth())
    assert r.status == 200 and (await r.json())["received"] == 1000

    # Клиент «забежал вперёд» — сервер говорит, откуда продолжать, и не портит файл.
    r = await client.put(f"{url}?offset=2000", data=body[2000:], headers=auth())
    assert r.status == 409 and (await r.json())["received"] == 1000

    r = await client.put(f"{url}?offset=1000", data=body[1000:], headers=auth())
    assert (await r.json())["received"] == len(body)

    from src.webapp.server import CFG_KEY, _upload_dir

    data = (_upload_dir(client.server.app[CFG_KEY], upload_id) / "data").read_bytes()
    assert data == body


async def test_a_chunk_past_the_declared_size_is_refused(client):
    r = await client.post("/api/uploads", json={"size": 100}, headers=auth())
    upload_id = (await r.json())["upload_id"]
    r = await client.put(f"/api/uploads/{upload_id}?offset=0", data=b"x" * 101, headers=auth())
    assert r.status == 400


async def test_someone_elses_upload_is_invisible(client):
    r = await client.post("/api/uploads", json={"size": 100}, headers=auth(42))
    upload_id = (await r.json())["upload_id"]
    r = await client.put(f"/api/uploads/{upload_id}?offset=0", data=b"x" * 10, headers=auth(43))
    assert r.status == 404


async def test_a_removed_video_frees_its_upload_at_once(client):
    """Заливка начинается сразу при выборе файла: убранный из ролика файл не
    должен держать квоту открытых приёмов до конца срока заявки."""
    from src.webapp.server import MAX_OPEN_UPLOADS

    ids = []
    for _ in range(MAX_OPEN_UPLOADS):
        ids.append((await (await client.post("/api/uploads", json={"size": 1024}, headers=auth())).json())["upload_id"])
    # Чужой приём не стереть.
    assert (await client.delete(f"/api/uploads/{ids[0]}", headers=auth(43))).status == 404
    assert (await client.delete(f"/api/uploads/{ids[0]}", headers=auth())).status == 200
    assert (await client.put(f"/api/uploads/{ids[0]}?offset=0", data=b"x", headers=auth())).status == 404
    assert (await client.post("/api/uploads", json={"size": 1024}, headers=auth())).status == 200


async def test_a_user_cannot_keep_opening_uploads(client, tmp_path):
    """Приём файла занимает диск до самого конца загрузки, а брошенную папку
    убирает только почасовая уборка. При разрешённом гигабайте на файл десяток
    брошенных приёмов съедает весь свободный диск сервера — вместе с местом под
    Postgres, который на той же машине. Поэтому приёмов на пользователя
    считанное число. Но сверх него — не отказ, а уход самого давнего: заливка
    начинается при выборе файла, и брошенные приёмы иначе запирали человека на
    весь срок заявки."""
    import os

    from src.core.config import UPLOAD_PREFIX
    from src.webapp.server import MAX_OPEN_UPLOADS

    ids = []
    for n in range(MAX_OPEN_UPLOADS):
        r = await client.post("/api/uploads", json={"size": 1024}, headers=auth())
        assert r.status == 200
        ids.append((await r.json())["upload_id"])
    # Первый — самый давно не тронутый (work_dir клиента — tmp_path).
    for n, upload_id in enumerate(ids):
        os.utime(tmp_path / f"{UPLOAD_PREFIX}{upload_id}" / "data", (time.time() - 600 + n, time.time() - 600 + n))

    r = await client.post("/api/uploads", json={"size": 1024}, headers=auth())
    assert r.status == 200
    # Открытых по-прежнему не больше квоты: давний приём ушёл.
    alive = [i for i in ids if (await client.put(f"/api/uploads/{i}?offset=0", data=b"", headers=auth())).status != 404]
    assert alive == ids[1:]
    # Чужие приёмы в счёт не идут и не вытесняются.
    assert (await client.post("/api/uploads", json={"size": 1024}, headers=auth(43))).status == 200


async def test_an_upload_that_does_not_fit_the_disk_is_refused_up_front(client, monkeypatch):
    """Отказ до первого байта, а не на середине загрузки: пользователь с
    гигабайтным файлом иначе узнаёт о нехватке места через десять минут."""
    import shutil

    from src.webapp import server as mod

    monkeypatch.setattr(
        mod.shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(0, 0, 3 * 1024 * 1024)
    )
    r = await client.post("/api/uploads", json={"size": 2 * 1024 * 1024}, headers=auth())
    assert r.status == 507, "приём на диск, где места нет, разрешили"

    monkeypatch.setattr(
        mod.shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(0, 0, 50 * 1024 * 1024 * 1024)
    )
    assert (await client.post("/api/uploads", json={"size": 2 * 1024 * 1024}, headers=auth())).status == 200


async def test_space_already_promised_to_other_uploads_is_not_promised_twice(client, monkeypatch):
    """Проверка «влезет ли файл» обязана считать и уже обещанное.

    Байты незавершённого приёма на диске ещё не лежат, поэтому свободного места
    по `disk_usage` сколько было, столько и есть. Лимит на пользователя тут не
    спасает: десять человек по два приёма — это двадцать обещанных гигабайт на
    диске, где их нет.
    """
    import shutil

    from src.webapp import server as mod

    free = 12 * 1024 * 1024
    monkeypatch.setattr(mod, "DISK_RESERVE_MB", 0)
    monkeypatch.setattr(
        mod.shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(0, 0, free)
    )
    # Два приёма по 5 МБ от разных людей — обещано 10 из 12 МБ.
    for user in (42, 43):
        r = await client.post("/api/uploads", json={"size": 5 * 1024 * 1024}, headers=auth(user))
        assert r.status == 200

    r = await client.post("/api/uploads", json={"size": 5 * 1024 * 1024}, headers=auth(44))
    assert r.status == 507, "пообещали место, которое уже обещано другим приёмам"
    # А то, что в остаток влезает, принимается.
    assert (await client.post("/api/uploads", json={"size": 1024}, headers=auth(44))).status == 200


async def test_a_reservation_nobody_feeds_stops_holding_space(client, monkeypatch):
    """Заявка на место — не бронь навечно.

    Объявить гигабайт и не прислать ни байта стоит ничего, а место держит до
    уборщика. Пяти аккаунтов хватило бы, чтобы на два часа закрыть загрузку
    всем. Поэтому заявка живёт коротким сроком, который продлевает каждый
    пришедший кусок: кто молчит — место отпускает, и своей же квоты не
    занимает.
    """
    import os
    import shutil
    import time as _time

    from src.webapp import server as mod

    free = 5 * 1024 * 1024
    monkeypatch.setattr(mod, "DISK_RESERVE_MB", 0)
    monkeypatch.setattr(
        mod.shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(0, 0, free)
    )
    cfg = client.server.app[mod.CFG_KEY]

    # Два приёма по 2 МБ — обещано 4 из 5, третий такой же не влезает.
    ids = []
    for user in (42, 43):
        r = await client.post("/api/uploads", json={"size": 2 * 1024 * 1024}, headers=auth(user))
        ids.append((await r.json())["upload_id"])
    assert (await client.post("/api/uploads", json={"size": 2 * 1024 * 1024}, headers=auth(44))).status == 507

    # Старим оба: кусков по ним не было дольше срока заявки.
    old = _time.time() - mod.UPLOAD_LEASE - 60
    for upload_id in ids:
        data = mod._upload_dir(cfg, upload_id) / "data"
        os.utime(data, (old, old))
        os.utime(data.parent, (old, old))

    r = await client.post("/api/uploads", json={"size": 2 * 1024 * 1024}, headers=auth(44))
    assert r.status == 200, "молчащая заявка продолжает держать место"
    # И своя же молчащая заявка не запирает квоту пользователя.
    assert (await client.post("/api/uploads", json={"size": 1024}, headers=auth(42))).status == 200


async def test_a_live_upload_keeps_its_reservation(client, monkeypatch):
    """Кусок пришёл — срок заявки пошёл заново, место остаётся за ней."""
    import shutil

    from src.webapp import server as mod

    monkeypatch.setattr(mod, "DISK_RESERVE_MB", 0)
    monkeypatch.setattr(
        mod.shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(0, 0, 5 * 1024 * 1024)
    )
    r = await client.post("/api/uploads", json={"size": 4 * 1024 * 1024}, headers=auth(42))
    upload_id = (await r.json())["upload_id"]
    await client.put(f"/api/uploads/{upload_id}?offset=0", data=b"x" * 1024, headers=auth(42))

    r = await client.post("/api/uploads", json={"size": 2 * 1024 * 1024}, headers=auth(43))
    assert r.status == 507, "живой приём лишился своего места"


async def test_only_one_finisher_can_claim_an_upload(client):
    """Сборку приёма забирает ровно один — переименованием папки.

    Два «Готово» разом (двойной тап, повтор по тайм-ауту) иначе создали бы две
    задачи за один файл, то есть списали бы два ролика. И папка уходит из-под
    уборки на время сборки: дальше ffprobe и заливка, кусков больше не будет, а
    чужой `upload_start` имеет право снести просроченную заявку.
    """
    import asyncio as _asyncio

    from src.webapp import server as mod

    cfg = client.server.app[mod.CFG_KEY]
    r = await client.post("/api/uploads", json={"size": 4}, headers=auth())
    folder = mod._upload_dir(cfg, (await r.json())["upload_id"])

    claims = await _asyncio.gather(
        _asyncio.to_thread(mod._claim_upload, folder),
        _asyncio.to_thread(mod._claim_upload, folder),
    )
    won = [c for c in claims if c is not None]
    assert len(won) == 1, f"приём забрали дважды: {claims}"
    assert won[0].exists() and not folder.exists()


async def test_a_claimed_upload_is_out_of_the_sweepers_reach(client, monkeypatch):
    """Забранную папку уборка приёмов не видит, даже когда срок заявки истёк."""
    import os
    import time as _time

    from src.webapp import server as mod

    cfg = client.server.app[mod.CFG_KEY]
    r = await client.post("/api/uploads", json={"size": 4}, headers=auth())
    claimed = mod._claim_upload(mod._upload_dir(cfg, (await r.json())["upload_id"]))
    assert claimed is not None
    old = _time.time() - mod.UPLOAD_LEASE - 60
    os.utime(claimed / "data", (old, old))
    os.utime(claimed, (old, old))

    assert mod._sweep_stale_uploads(cfg) == []
    assert claimed.exists(), "уборка снесла приём, который прямо сейчас собирают"


async def test_a_refused_finish_leaves_no_folder_behind(client):
    """Отказ на сборке обязан убирать за собой файл.

    Забранная папка не попадает ни в квоту пользователя, ни под уборку заявок —
    в этом и смысл, пока сборка идёт. Но если отказ случился ПОСЛЕ того, как её
    забрали (не та тема, нет баланса, очередь полна), папка оставалась лежать до
    почасовой уборки и места не занимала ни в одном счёте. Цикл «залил —
    получил отказ» тогда кладёт на диск сколько угодно гигабайт.
    """
    from src.webapp import server as mod

    cfg = client.server.app[mod.CFG_KEY]
    r = await client.post("/api/uploads", json={"size": 4}, headers=auth())
    upload_id = (await r.json())["upload_id"]
    await client.put(f"/api/uploads/{upload_id}?offset=0", data=b"abcd", headers=auth())

    r = await client.post(
        f"/api/uploads/{upload_id}/finish",
        json={"preset": "такой-темы-нет", "options": {}},
        headers=auth(),
    )
    assert r.status == 400

    left = list(Path(cfg.work_dir).glob("*"))
    assert left == [], f"после отказа на диске осталось: {[p.name for p in left]}"


async def test_an_abandoned_upload_is_swept_sooner_than_a_work_folder(tmp_path, monkeypatch):
    """Брошенная папка приёма — не папка задачи: за ней никто не придёт, а
    держит она до гигабайта. Сутки для неё слишком долго."""
    import os
    import time as _time

    from src.worker import tasks

    monkeypatch.setattr(tasks.settings, "work_dir", tmp_path)
    job_dir = tmp_path / "0000-job"
    upload_dir = tmp_path / "upload-deadbeef"
    for d in (job_dir, upload_dir):
        d.mkdir()
        (d / "data").write_bytes(b"x")
    # Папку, забранную под сборку, тоже подбираем по короткому сроку: сюда она
    # попадает только если процесс умер на середине, и ждать сутки нечего.
    claimed_dir = tmp_path / "taking-deadbeef"
    claimed_dir.mkdir()
    (claimed_dir / "data").write_bytes(b"x")
    # Всем по три часа: папка задачи обязана дожить до суток, приёмы — нет.
    old = _time.time() - 3 * 3600
    for d in (job_dir, upload_dir, claimed_dir):
        os.utime(d, (old, old))

    assert await tasks.cleanup_old_files({}) == 2
    assert job_dir.exists(), "уборка снесла папку живой задачи"
    assert not upload_dir.exists(), "брошенный приём остался занимать диск"
    assert not claimed_dir.exists(), "брошенная сборка осталась занимать диск"


@pytest.mark.parametrize("upload_id", ["../../etc", "zz", "0" * 31])
async def test_upload_ids_cannot_escape_the_work_dir(client, upload_id: str):
    r = await client.put(f"/api/uploads/{upload_id}?offset=0", data=b"x", headers=auth())
    assert r.status == 404


def test_media_links_expire_and_bind_to_the_job():
    now = 1_800_000_000
    t = media_token("job-1", TOKEN, ttl_s=60, now=now)
    assert check_media_token("job-1", t, TOKEN, now=now + 30)
    assert not check_media_token("job-1", t, TOKEN, now=now + 61), "ссылка обязана протухать"
    assert not check_media_token("job-2", t, TOKEN, now=now), "чужой ролик по той же ссылке"
    assert not check_media_token("job-1", t, "1:other", now=now)
    assert not check_media_token("job-1", "garbage", TOKEN, now=now)


async def test_errors_speak_the_users_language(client, monkeypatch):
    """Ответ API — на языке пользователя, а не русский всем подряд."""
    from src.db import repo

    class EnglishUser:
        lang = "en"
        language_code = "ru"

    async def english(_user_id):
        return EnglishUser()

    monkeypatch.setattr(repo, "get_user", english)
    r = await client.post("/api/uploads", json={"size": 0}, headers=auth())
    assert r.status == 400
    assert (await r.json())["error"] == "The file is empty."


async def test_a_dead_tunnel_restarts_the_bot_and_a_stopped_one_does_not(monkeypatch, tmp_path):
    """Туннель умер сам — процесс бота завершается, чтобы systemd поднял его с новым адресом.

    Остановленный нами туннель (штатное завершение бота) так делать не должен.
    """
    import os
    import signal

    from src.webapp import tunnel as mod

    fake = tmp_path / "cloudflared"
    fake.write_text("#!/bin/sh\necho 'INF https://abc-def.trycloudflare.com' >&2\nsleep \"$SLEEP\"\n")
    fake.chmod(0o755)
    kills = []
    # Подменяется только перезапуск бота: `os.kill` трогать нельзя — через него
    # asyncio останавливает сам дочерний процесс.
    monkeypatch.setattr(mod, "restart_self", lambda: kills.append((os.getpid(), signal.SIGTERM)))

    monkeypatch.setenv("SLEEP", "0.3")
    t = mod.Tunnel(fake, "http://127.0.0.1:1")
    assert await t.start(timeout_s=5) == "https://abc-def.trycloudflare.com"
    await t._pump
    assert kills == [(os.getpid(), signal.SIGTERM)]

    kills.clear()
    monkeypatch.setenv("SLEEP", "5")
    t = mod.Tunnel(fake, "http://127.0.0.1:1")
    await t.start(timeout_s=5)
    await t.stop()
    assert kills == []


# ------------------------------------------------------------------ шрифты


@pytest.fixture
async def booted(tmp_path, monkeypatch):
    """Клиент с ботом-двойником: `/api/bootstrap` спрашивает у бота его имя.

    База тоже двойник, и это не экономия: `upsert_user` держит движок
    SQLAlchemy глобально, привязанным к тому циклу событий, в котором его
    создали. Второй тест с этой фикстурой получал «Future attached to a
    different loop» и 500 — то есть проверки бутстрапа работали, пока он был
    ровно один. Постгрес нужен денежным тестам, а не этим.
    """
    from types import SimpleNamespace

    from src.db import repo
    from src.webapp.server import create_app

    async def no_user(_user_id):
        return None

    async def upsert(user_id, **fields):
        return SimpleNamespace(
            id=user_id, balance=3, videos_done=1, preset="pulse", settings={}, lang=None, ref_credit=0,
            partner_since=None,
            is_blocked=False, username=fields.get("username"), first_name=fields.get("first_name"),
            language_code=fields.get("language_code"), is_admin=fields.get("is_admin", False),
        )

    async def me():
        return SimpleNamespace(username="bot", first_name="Бот")

    monkeypatch.setattr(repo, "get_user", no_user)
    async def locked(_user_id):
        return False
    monkeypatch.setattr(repo, "clean_export_unlocked", locked)
    monkeypatch.setattr(repo, "upsert_user", upsert)
    cfg = Settings(_env_file=None, bot_token=TOKEN, work_dir=tmp_path, webapp_chunk_mb=1,
                   webapp_max_upload_mb=5)
    app = create_app(bot=SimpleNamespace(me=me), cfg=cfg)  # type: ignore[arg-type]
    async with TestClient(TestServer(app)) as c:
        yield c


async def test_bootstrap_offers_no_font_choice(booted):
    """Отдельный выбор шрифта убран: шрифт задаёт стиль.

    Пока массив шрифтов приходил, приложение рисовало по нему вкладку, а
    выбранный там вариант перекрывал шрифт у ВСЕХ стилей — они выглядели
    одинаково."""
    r = await booted.get("/api/bootstrap", headers=auth())
    assert r.status == 200
    assert "fonts" not in await r.json()


async def test_the_font_route_serves_the_whole_library(client):
    """Раньше список собирался только из пресетов. Шрифт, который не назвала ни
    одна тема, браузер бы не получил — и чип выбора показывал бы не тот шрифт."""
    from src.core.options import FONTS

    for key, (_, choice) in FONTS.items():
        if choice is None:
            continue
        r = await client.get(f"/fonts/{choice.file}")
        assert r.status == 200, f"{key}: шрифт не отдаётся приложению"
        assert (await r.read())[:4] in (b"\x00\x01\x00\x00", b"true", b"OTTO")


async def test_the_font_route_still_refuses_anything_else(client):
    for name in ("../../etc/passwd", "secret.env", "Unknown-Bold.ttf"):
        assert (await client.get(f"/fonts/{name}")).status == 404


async def test_fonts_travel_compressed(client):
    """Библиотека выбора — восемнадцать начертаний, и все рисуются на первом
    экране: плитка темы её шрифтом, чип образцом «Аа». В TTF это 3.1 МБ на
    открытие, в gzip — вдвое меньше. Распакованное обязано совпасть с файлом
    байт в байт: раскладку Python считает по ЭТОМУ файлу."""
    import gzip

    from src.core.config import REPO_ROOT

    name = "Forum-Regular.ttf"
    r = await client.get(f"/fonts/{name}", headers={"Accept-Encoding": "gzip"})
    assert r.status == 200
    # aiohttp распаковывает сам, поэтому сжатие видно по заголовку, а не по телу.
    assert r.headers.get("Content-Encoding") == "gzip"
    body = await r.read()
    raw = (REPO_ROOT / "assets" / "fonts" / name).read_bytes()
    assert body == raw
    assert len(gzip.compress(raw, 9)) < len(raw) * 0.75, "сжатие не окупается — проверить формат"

    plain = await client.get(f"/fonts/{name}", headers={"Accept-Encoding": "identity"})
    assert plain.status == 200 and await plain.read() == raw


# ------------------------------------------------------------------ темы


async def test_bootstrap_describes_every_theme_the_way_the_preview_draws_it(booted):
    """Превью рисует тему ЭТИМИ числами, а не своими.

    Пока их не было, картинка в приложении показывала одну композицию на все
    темы: один кегль, одно место в кадре, одно выделение. Тем стало
    семнадцать, и расхождение превью с роликом перестало быть мелочью —
    человек выбирает по картинке. Числа обязаны быть числами ТЕМЫ, иначе
    приложение обещает не то, что соберёт воркер.
    """
    from src.core.geometry import load_metrics
    from src.core.preset import available, load_preset

    data = await (await booted.get("/api/bootstrap", headers=auth())).json()
    assert {p["name"] for p in data["presets"]} == set(available())
    for item in data["presets"]:
        p = load_preset(item["name"])
        assert item["size"] == p.font.size, item["name"]
        assert item["uppercase"] == p.font.uppercase, item["name"]
        assert item["letter_spacing"] == p.font.letter_spacing, item["name"]
        # Зазор между словами превью берёт у темы, а не из своей константы:
        # иначе у темы с узким пробелом превью обещает широкий.
        space = load_metrics(p.font.file).advance(" ") / load_metrics(p.font.file).units_per_em
        assert item["word_gap"] == pytest.approx(
            space + p.font.letter_spacing + p.font.word_spacing, abs=1e-4
        ), item["name"]
        assert item["line_height"] == p.caption.line_height, item["name"]
        assert item["position"] == p.caption.position, item["name"]
        assert item["margin"] == p.caption.margin, item["name"]
        assert item["accent_scale"] == p.animation.accent_scale, item["name"]
        assert item["panel"]["enabled"] == p.panel.enabled, item["name"]
        assert item["panel"]["opacity"] == p.panel.opacity, item["name"]
        # Высота прописных — из выгруженных метрик, а не из числа, переписанного
        # руками: по ней приложение пересчитывает кегль при смене шрифта ровно
        # так же, как это делает `options.apply_font` в пайплайне.
        m = load_metrics(p.font.file)
        assert item["cap_em"] == pytest.approx(m.cap_height / m.units_per_em, abs=1e-4)
        # Второй шрифт темы: без него превью рисует пару одним шрифтом.
        if p.accent_font is None:
            assert item["accent_font"] is None, item["name"]
        else:
            assert item["accent_font"] == {
                "family": p.accent_font.family,
                "file": p.accent_font.file,
                "weight": p.accent_font.weight,
                "scale": p.accent_font.scale,
            }, item["name"]
    assert any(item["accent_font"] for item in data["presets"])


async def test_the_font_route_serves_the_second_font_of_a_theme(client):
    """Второго шрифта нет в каталоге выбора — его называет только тема."""
    from src.core.options import FONTS
    from src.core.preset import available, load_preset

    catalogued = {choice.file for _, choice in FONTS.values() if choice}
    files = {
        load_preset(n).accent_font.file for n in available() if load_preset(n).accent_font
    }
    assert files and not files <= catalogued
    for name in files:
        r = await client.get(f"/fonts/{name}")
        assert r.status == 200, f"{name}: второй шрифт темы не отдаётся приложению"


async def test_themes_come_in_one_order_for_the_app_and_the_chat(booted):
    """Порядок тем — свойство данных (`order`), и он один на оба входа.

    В чате и в приложении список один и тот же; разойдись они, «третья слева»
    значило бы разное. Тема по умолчанию при этом всегда первая — с неё
    начинает тот, кто ничего не выбирал.
    """
    from src.bot.keyboards import _titles
    from src.core.preset import load_preset

    data = await (await booted.get("/api/bootstrap", headers=auth())).json()
    names = [p["name"] for p in data["presets"]]
    assert names[0] == Settings(_env_file=None, bot_token=TOKEN).default_preset
    assert names[1:] == [n for n, _ in _titles() if n != names[0]]
    assert [load_preset(n).order for n in names[1:]] == sorted(
        load_preset(n).order for n in names[1:]
    )


def test_today_starts_at_the_users_midnight_not_the_servers():
    """«+N сегодня» в приглашениях считается от полуночи человека."""
    from datetime import datetime, timezone

    from aiohttp.test_utils import make_mocked_request

    from src.webapp.server import _day_start

    now = datetime(2026, 11, 3, 20, 30, tzinfo=timezone.utc)
    # Владивосток (UTC+10): там уже 4 ноября, 06:30 — сутки начались в 14:00 UTC.
    vlad = make_mocked_request("GET", "/api/referrals?tz=-600")
    assert _day_start(vlad, now) == datetime(2026, 11, 3, 14, 0, tzinfo=timezone.utc)
    # Нью-Йорк (UTC−5): 15:30 3 ноября — сутки начались в 05:00 UTC.
    ny = make_mocked_request("GET", "/api/referrals?tz=300")
    assert _day_start(ny, now) == datetime(2026, 11, 3, 5, 0, tzinfo=timezone.utc)
    # Мусор и смещения больше суток — как UTC.
    for junk in ("abc", "99999"):
        bad = make_mocked_request("GET", f"/api/referrals?tz={junk}")
        assert _day_start(bad, now) == datetime(2026, 11, 3, 0, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------------ два видео


async def _uploaded(client, body: bytes, user_id: int = 42) -> str:
    r = await client.post("/api/uploads", json={"size": len(body)}, headers=auth(user_id))
    upload_id = (await r.json())["upload_id"]
    await client.put(f"/api/uploads/{upload_id}?offset=0", data=body, headers=auth(user_id))
    return upload_id


@pytest.fixture
def finish_env(client, monkeypatch):
    """Всё, что `finish` трогает до списания: пользователь, очередь, ffprobe.

    Нижний файл читается как видео со звуком, верхний (`TOP!`) — нет.
    """
    from types import SimpleNamespace

    from src.db import repo
    from src.pipeline import probe as probe_mod

    seen = {"created": 0}

    async def upsert_user(*a, **k):
        return SimpleNamespace(id=42, is_blocked=False, is_admin=False, balance=3, lang="ru",
                               language_code="ru", interface_lang=None)

    async def no_jobs(*a, **k):
        return 0

    async def create_job(*a, **k):
        seen["created"] += 1
        raise AssertionError("списали ролик за отказ")

    def fake_probe(path):
        if Path(path).read_bytes() == b"TOP!":
            raise RuntimeError("не видео")
        return SimpleNamespace(duration=20.0, has_audio=True)

    monkeypatch.setattr(repo, "upsert_user", upsert_user)
    monkeypatch.setattr(repo, "active_jobs_count", no_jobs)
    monkeypatch.setattr(repo, "create_job", create_job)
    monkeypatch.setattr(probe_mod, "probe", fake_probe)
    return seen


async def test_a_foreign_top_upload_is_not_found(client, finish_env):
    """Чужой верхний файл — 404, а свой нижний не забран и цел: его можно
    отправить снова с правильным верхним."""
    from src.webapp import server as mod

    cfg = client.server.app[mod.CFG_KEY]
    bottom = await _uploaded(client, b"abcd")
    foreign = await _uploaded(client, b"efgh", user_id=43)

    r = await client.post(
        f"/api/uploads/{bottom}/finish",
        json={"preset": "glass", "options": {}, "top_upload_id": foreign},
        headers=auth(),
    )
    assert r.status == 404
    assert (mod._upload_dir(cfg, bottom) / "data").read_bytes() == b"abcd"
    assert finish_env["created"] == 0


async def test_an_unreadable_top_is_refused_before_charging(client, finish_env):
    from src.webapp import server as mod

    cfg = client.server.app[mod.CFG_KEY]
    bottom = await _uploaded(client, b"abcd")
    top = await _uploaded(client, b"TOP!")

    r = await client.post(
        f"/api/uploads/{bottom}/finish",
        json={"preset": "glass", "options": {}, "top_upload_id": top},
        headers=auth(),
    )
    assert r.status == 415
    assert "верхнее" in (await r.json())["error"], "отказ не про верхнее видео — нижнее не прочиталось?"
    assert finish_env["created"] == 0
    left = list(Path(cfg.work_dir).glob("*"))
    assert left == [], f"после отказа на диске осталось: {[p.name for p in left]}"


# ------------------------------------------------------------------ ролик из нескольких видео


async def test_too_many_clips_are_refused_and_nothing_is_taken(client, finish_env):
    """Шестое видео — отказ до того, как забрано первое: загрузки целы."""
    from src.pipeline.join import MAX_CLIPS
    from src.webapp import server as mod

    cfg = client.server.app[mod.CFG_KEY]
    first = await _uploaded(client, b"abcd")
    r = await client.post(
        f"/api/uploads/{first}/finish",
        json={"preset": "glass", "options": {}, "extra_upload_ids": ["0" * 32] * MAX_CLIPS},
        headers=auth(),
    )
    assert r.status == 400
    assert (mod._upload_dir(cfg, first) / "data").read_bytes() == b"abcd"
    assert finish_env["created"] == 0


async def test_the_same_upload_twice_is_not_two_clips(client, finish_env):
    """Один и тот же приём дважды (или сам первый) — не два куска ролика."""
    first = await _uploaded(client, b"abcd")
    second = await _uploaded(client, b"efgh")
    for extra in ([first], [second, second]):
        r = await client.post(
            f"/api/uploads/{first}/finish",
            json={"preset": "glass", "options": {}, "extra_upload_ids": extra},
            headers=auth(),
        )
        assert r.status == 404, extra
    assert finish_env["created"] == 0


async def test_clips_do_not_mix_with_two_videos_mode(client, finish_env):
    first = await _uploaded(client, b"abcd")
    second = await _uploaded(client, b"efgh")
    top = await _uploaded(client, b"ijkl")
    r = await client.post(
        f"/api/uploads/{first}/finish",
        json={"preset": "glass", "options": {}, "top_upload_id": top, "extra_upload_ids": [second]},
        headers=auth(),
    )
    assert r.status == 400
    assert finish_env["created"] == 0


async def test_an_unreadable_clip_is_refused_before_charging(client, finish_env):
    """Второй файл — не видео: отказ называет его номер, баланс не тронут, на
    диске ничего не осталось."""
    from src.webapp import server as mod

    cfg = client.server.app[mod.CFG_KEY]
    first = await _uploaded(client, b"abcd")
    second = await _uploaded(client, b"TOP!")
    r = await client.post(
        f"/api/uploads/{first}/finish",
        json={"preset": "glass", "options": {}, "extra_upload_ids": [second]},
        headers=auth(),
    )
    assert r.status == 415
    assert "№2" in (await r.json())["error"]
    assert finish_env["created"] == 0
    left = list(Path(cfg.work_dir).glob("*"))
    assert left == [], f"после отказа на диске осталось: {[p.name for p in left]}"


async def test_the_length_limit_is_for_all_clips_together(client, finish_env, monkeypatch):
    """Каждый кусок короче предела, вместе — длиннее: отказ, как у одного
    длинного видео. Иначе пределом длины был бы только размер кошелька."""
    from types import SimpleNamespace

    from src.pipeline import probe as probe_mod
    from src.pipeline import split
    from src.webapp import server as mod

    cfg = client.server.app[mod.CFG_KEY]
    each = cfg.max_video_seconds * 0.6
    monkeypatch.setattr(probe_mod, "probe", lambda path: SimpleNamespace(duration=each, has_audio=True))
    monkeypatch.setattr(split, "top_video_seconds", lambda path: each)

    first = await _uploaded(client, b"abcd")
    second = await _uploaded(client, b"efgh")
    r = await client.post(
        f"/api/uploads/{first}/finish",
        json={"preset": "glass", "options": {}, "extra_upload_ids": [second]},
        headers=auth(),
    )
    assert r.status == 400
    assert "длиннее" in (await r.json())["error"]
    assert finish_env["created"] == 0


async def test_several_clips_become_one_job_with_parts(client, finish_ok, monkeypatch):
    """Три файла — одна задача; воркер получит остальные куски по порядку."""
    from src.pipeline import split
    from src.webapp import server as mod
    from src.worker import tasks

    monkeypatch.setattr(split, "top_video_seconds", lambda path: 20.0)
    ids = [await _uploaded(client, body) for body in (b"one!", b"two!!", b"three!")]
    r = await client.post(
        f"/api/uploads/{ids[0]}/finish",
        json={"preset": "glass", "options": {}, "extra_upload_ids": ids[1:]},
        headers=auth(),
    )
    assert r.status == 200
    job_id = (await r.json())["job"]["id"]
    assert len(finish_ok["created"]) == 1
    assert finish_ok["created"][0]["source_size"] == len(b"one!two!!three!")
    assert finish_ok["updates"]["source_parts"] == 2
    assert finish_ok["updates"]["source_duration"] == 60.0
    uploaded = finish_ok["uploads"]
    source_key = finish_ok["updates"]["source_key"]
    assert uploaded[source_key] == b"one!"
    assert uploaded[tasks.part_key(job_id, 1, source_key=source_key)] == b"two!!"
    assert uploaded[tasks.part_key(job_id, 2, source_key=source_key)] == b"three!"
    cfg = client.server.app[mod.CFG_KEY]
    assert list(Path(cfg.work_dir).glob("*")) == []


async def test_mini_app_queues_a_second_video_before_the_first_finishes(client, finish_ok, monkeypatch):
    import asyncio

    from src.webapp import server as mod

    notified = asyncio.Event()
    release_notice = asyncio.Event()
    notices = []

    async def slow_notification(bot, job, *rest):
        notices.append(str(job.id))
        if len(notices) == 2:
            notified.set()
        await release_notice.wait()

    monkeypatch.setattr(mod, "_notify_queued_job", slow_notification)
    ids = []
    try:
        for payload in (b"one!", b"two!"):
            upload_id = await _uploaded(client, payload)
            response = await asyncio.wait_for(client.post(
                f"/api/uploads/{upload_id}/finish", json={"preset": "glass", "options": {}}, headers=auth(),
            ), timeout=5)
            assert response.status == 200
            job = (await response.json())["job"]
            assert job["status"] == "queued"
            ids.append(job["id"])
        await asyncio.wait_for(notified.wait(), timeout=5)
    finally:
        release_notice.set()

    assert ids[0] != ids[1]
    assert finish_ok["job_ids"] == ids
    assert notices == ids
    assert finish_ok["enqueued"] == 2


async def _none():
    return None


async def test_a_user_can_open_two_uploads_for_one_reel(client):
    """Два файла одного ролика и один брошенный приём не упираются в квоту."""
    for _ in range(3):
        r = await client.post("/api/uploads", json={"size": 1024}, headers=auth())
        assert r.status == 200


async def test_a_picture_as_the_top_is_refused(client, finish_env, tmp_path):
    """Картинка проходит ffprobe, но верх из неё — ролик без верха."""
    import subprocess

    img = tmp_path / "a.jpg"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=64x64",
                    "-frames:v", "1", str(img)], check=True)
    bottom = await _uploaded(client, b"abcd")
    top = await _uploaded(client, img.read_bytes())
    r = await client.post(
        f"/api/uploads/{bottom}/finish",
        json={"preset": "glass", "options": {}, "top_upload_id": top},
        headers=auth(),
    )
    assert r.status == 415
    assert finish_env["created"] == 0


async def test_a_finished_bottom_outlives_a_long_top_upload(client):
    """Нижнее догружено, верхнее идёт дольше срока заявки — нижнее обязано
    дожить до «Готово». Иначе пользователь залил два файла и получил 404."""
    import os
    import time as _time

    from src.webapp import server as mod

    cfg = client.server.app[mod.CFG_KEY]
    bottom = await _uploaded(client, b"abcd")
    r = await client.post("/api/uploads", json={"size": 8}, headers=auth())
    top = (await r.json())["upload_id"]

    # Нижний кусок пришёл давно, верхнее с тех пор всё грузится.
    old = _time.time() - mod.UPLOAD_LEASE - 300
    os.utime(mod._upload_dir(cfg, bottom) / "data", (old, old))
    await client.put(f"/api/uploads/{top}?offset=0", data=b"efgh", headers=auth())

    await client.post("/api/uploads", json={"size": 1}, headers=auth(43))  # чья-то загрузка запускает уборку
    assert (mod._upload_dir(cfg, bottom) / "data").exists(), "уборка снесла догруженное нижнее"


async def test_an_abandoned_finished_upload_still_expires(client):
    """Продление — только пока у хозяина идёт другая загрузка: брошенный
    догруженный файл по-прежнему уходит по сроку."""
    import os
    import time as _time

    from src.webapp import server as mod

    cfg = client.server.app[mod.CFG_KEY]
    bottom = await _uploaded(client, b"abcd")
    old = _time.time() - mod.UPLOAD_LEASE - 300
    os.utime(mod._upload_dir(cfg, bottom) / "data", (old, old))
    await client.post("/api/uploads", json={"size": 1}, headers=auth(43))
    assert not mod._upload_dir(cfg, bottom).exists()


# ------------------------------------------------------------------ токены


async def test_bootstrap_sells_token_packages(booted):
    """Тарифы как у Brandly: токены, «до N роликов», популярный, честная выгода."""
    body = await (await booted.get("/api/bootstrap", headers=auth())).json()
    assert body["video_cost"] == 23
    starter, *packs = body["packages"]
    assert starter == {"tokens": 23, "stars": 136, "rub": 199, "videos": 1, "popular": False, "save": 0, "starter": True}
    assert [(p["tokens"], p["stars"], p["rub"], p["videos"]) for p in packs] == [
        (240, 879, 1290, 10), (590, 2029, 2990, 25), (1170, 3729, 5490, 50),
    ]
    assert [p["popular"] for p in packs] == [False, True, False]
    # Выгода — от цены токена в самом маленьком пакете: 5,375 ₽ за токен в
    # 240 за 1290 ₽, 5,07 ₽ в 590 за 2990 ₽ (−6 %), 4,69 ₽ в 1170 за 5490 ₽ (−13 %).
    assert [p["save"] for p in packs] == [0, 6, 13]


async def test_an_invoice_is_for_tokens_at_the_current_price(booted, monkeypatch):
    from src.db import repo
    from src.webapp import server as mod

    seen = {}

    async def create_invoice_link(**k):
        seen.update(k)
        return "https://t.me/$inv"

    booted.server.app[mod.BOT_KEY].create_invoice_link = create_invoice_link
    r = await booted.post("/api/invoice", json={"tokens": 590}, headers=auth())
    assert r.status == 200 and (await r.json())["link"] == "https://t.me/$inv"
    assert seen["payload"] == "tokens:590" and seen["currency"] == "XTR"
    assert seen["prices"][0].amount == 2029
    assert "590 токенов" in seen["title"]

    r = await booted.post("/api/invoice", json={"tokens": 300}, headers=auth())
    assert r.status == 400

    user = await repo.upsert_user(42)
    user.is_blocked = True

    async def blocked_user(*args, **kwargs):
        return user

    monkeypatch.setattr(repo, "upsert_user", blocked_user)
    seen.clear()
    r = await booted.post("/api/invoice", json={"tokens": 590}, headers=auth())
    assert r.status == 403 and not seen


# ------------------------------------------------------------------ WATA


class FakeWataClient:
    def __init__(self):
        self.created = []
        self.since = []
        self.transactions_result = []

    async def create_link(self, **k):
        from src.payments.wata import Link

        self.created.append(k)
        return Link(link_id=f"link-{len(self.created)}", url="https://payment.wata.pro/pay-form/x")

    async def transactions(self, *, since):
        self.since.append(since)
        return self.transactions_result


@pytest.fixture
async def paying(tmp_path, monkeypatch):
    """Приложение с токеном WATA, двойником её API и базы."""
    import uuid
    from types import SimpleNamespace

    from src.db import repo
    from src.webapp import server as mod
    from src.webapp.server import create_app

    store: dict = {"orders": {}}

    async def upsert(user_id, **f):
        return SimpleNamespace(id=user_id, balance=0, videos_done=0, preset="pulse", settings={},
                               lang="ru", ref_credit=0, is_blocked=False, partner_since=None,
                               username=None, first_name="Т", language_code="ru",
                               is_admin=False)

    async def no_user(_):
        return None

    async def create_order(**k):
        order = SimpleNamespace(id=uuid.uuid4(), link_id=None, expires_at=None, status="created",
                                credited=False, **k)
        store["orders"][order.id] = order
        return order

    async def set_link(order_id, link_id, expires_at):
        order = store["orders"][uuid.UUID(str(order_id))]
        order.link_id, order.expires_at = link_id, expires_at

    async def get_order(order_id):
        return store["orders"].get(uuid.UUID(str(order_id)))

    async def me():
        return SimpleNamespace(username="ClipLy_app", first_name="ClipLy")

    monkeypatch.setattr(repo, "upsert_user", upsert)
    monkeypatch.setattr(repo, "get_user", no_user)
    async def locked(_user_id):
        return False
    monkeypatch.setattr(repo, "clean_export_unlocked", locked)
    monkeypatch.setattr(repo, "create_wata_order", create_order)
    monkeypatch.setattr(repo, "set_wata_link", set_link)
    monkeypatch.setattr(repo, "get_wata_order", get_order)

    async def no_recent_orders(user_id, *, since):
        return 0

    monkeypatch.setattr(repo, "count_wata_orders", no_recent_orders)
    fake = FakeWataClient()
    cfg = Settings(_env_file=None, bot_token=TOKEN, work_dir=tmp_path, wata_token="eyJ.test",
                   wata_poll_s=0, brand_name="ClipLy")
    app = create_app(bot=SimpleNamespace(me=me), cfg=cfg)  # type: ignore[arg-type]
    app[mod.WATA_KEY] = fake
    async with TestClient(TestServer(app)) as c:
        yield c, fake, store


async def test_bootstrap_lists_sbp_then_stars(paying):
    c, _, _ = paying
    body = await (await c.get("/api/bootstrap", headers=auth())).json()
    assert [(m["key"], m["kind"]) for m in body["pay_methods"]] == [("sbp", "wata"), ("stars", "stars")]


async def test_bootstrap_tells_the_app_how_big_a_file_the_chat_takes(booted):
    """Облачный Bot API отдаёт боту файлы до 20 МБ: крупнее приложение в чат не шлёт."""
    body = await (await booted.get("/api/bootstrap", headers=auth())).json()
    assert body["limits"]["chat_mb"] == 20


async def test_bootstrap_without_a_token_offers_only_stars(booted):
    body = await (await booted.get("/api/bootstrap", headers=auth())).json()
    assert [m["key"] for m in body["pay_methods"]] == ["stars"]


async def test_an_order_is_billed_in_the_package_rubles(paying):
    from datetime import datetime, timedelta, timezone

    c, fake, store = paying
    r = await c.post("/api/wata/orders", json={"tokens": 240}, headers=auth())
    assert r.status == 200
    body = await r.json()
    assert body["url"] == "https://payment.wata.pro/pay-form/x"
    [order] = store["orders"].values()
    assert str(order.id) == body["order_id"]
    assert (order.user_id, order.tokens, order.rub, order.amount_minor) == (42, 240, 1290, 129000)
    assert order.link_id == "link-1"
    [k] = fake.created
    assert k["order_id"] == str(order.id) and k["amount_minor"] == 129000
    assert k["description"] == "ClipLy: 240 токенов"
    assert k["return_url"] == "https://t.me/ClipLy_app"
    # Ссылка живёт час (настройка по умолчанию), и тот же срок записан в заказ.
    left = k["expires_at"] - datetime.now(timezone.utc)
    assert timedelta(minutes=59) < left <= timedelta(minutes=60)
    assert order.expires_at == k["expires_at"]


@pytest.mark.parametrize("body", [
    {"tokens": 300},     # нет такого пакета
    {"tokens": "x"},
    {},
])
async def test_a_wrong_order_is_refused_before_wata(paying, body):
    c, fake, store = paying
    r = await c.post("/api/wata/orders", json=body, headers=auth())
    assert r.status == 400
    assert fake.created == [] and store["orders"] == {}


async def test_without_a_token_there_is_no_ruble_order(booted):
    r = await booted.post("/api/wata/orders", json={"tokens": 240}, headers=auth())
    assert r.status == 400


async def test_the_order_status_comes_from_our_base(paying):
    """WATA тут не спрашивается: её GET — раз в 45 секунд, опрос ведёт фон."""
    c, fake, store = paying
    order_id = (await (await c.post("/api/wata/orders", json={"tokens": 240},
                                    headers=auth())).json())["order_id"]
    body = await (await c.get(f"/api/wata/orders/{order_id}", headers=auth())).json()
    assert body == {"status": "created", "final": False, "credited": False}
    order = next(iter(store["orders"].values()))
    order.status, order.credited = "paid", True
    body = await (await c.get(f"/api/wata/orders/{order_id}", headers=auth())).json()
    assert body == {"status": "paid", "final": True, "credited": True}
    order.status, order.credited = "expired", False
    assert (await (await c.get(f"/api/wata/orders/{order_id}", headers=auth())).json())["final"] is True
    assert fake.since == []


async def test_someone_elses_order_is_not_found(paying):
    c, _, _ = paying
    order_id = (await (await c.post("/api/wata/orders", json={"tokens": 240},
                                    headers=auth())).json())["order_id"]
    assert (await c.get(f"/api/wata/orders/{order_id}", headers=auth(43))).status == 404
    assert (await c.get("/api/wata/orders/not-a-uuid", headers=auth())).status == 404


async def test_a_wata_refusal_is_a_clear_error(paying):
    from src.payments.wata import WataError

    c, fake, store = paying

    async def refuse(**k):
        raise WataError("http_401")

    fake.create_link = refuse
    r = await c.post("/api/wata/orders", json={"tokens": 240}, headers=auth())
    assert r.status == 503, "502 Cloudflare подменяет своей страницей"
    assert "не ответила" in (await r.json())["error"]


async def test_the_background_poll_credits_and_tells_the_user(paying, monkeypatch):
    """Человек оплатил и закрыл приложение — токены всё равно придут, и бот скажет.
    И весь проход — один запрос к WATA, сколько бы заказов ни ждало."""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from src.db import repo
    from src.payments import orders
    from src.payments.orders import Settled
    from src.webapp import server as mod

    c, fake, store = paying
    app = c.server.app
    sent = []

    async def send_message(chat_id, text):
        sent.append((chat_id, text))

    app[mod.BOT_KEY].send_message = send_message
    now = datetime.now(timezone.utc)
    o1, o2, o3 = (SimpleNamespace(id=f"o{i}", created_at=now - timedelta(minutes=i)) for i in range(3))

    async def to_check(*, since):
        return [o1, o2, o3]

    seen = []

    async def settle(order, transactions, *, now=None):
        seen.append((order.id, transactions))
        if order.id == "o1":
            raise RuntimeError("битый заказ")
        if order.id == "o0":
            return Settled("paid", True, True, 240, 42)
        return Settled("pending", False, False, 240, 42)

    fake.transactions_result = ["tx"]
    monkeypatch.setattr(repo, "wata_orders_to_check", to_check)
    monkeypatch.setattr(orders, "settle", settle)
    assert await mod.wata_poll_once(app) == 1
    assert len(sent) == 1 and sent[0][0] == 42 and "240" in sent[0][1]
    assert [oid for oid, _ in seen] == ["o0", "o1", "o2"]
    assert all(t == ["tx"] for _, t in seen)
    # Один запрос — с самого старого заказа, с запасом на расхождение часов.
    assert fake.since == [o3.created_at - mod.WATA_CLOCK_SLACK]


async def test_no_open_orders_no_request_to_wata(paying, monkeypatch):
    from src.db import repo
    from src.webapp import server as mod

    c, fake, store = paying

    async def to_check(*, since):
        return []

    monkeypatch.setattr(repo, "wata_orders_to_check", to_check)
    assert await mod.wata_poll_once(c.server.app) == 0
    assert fake.since == []


async def test_wata_not_answering_credits_nothing_and_breaks_nothing(paying, monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from src.db import repo
    from src.payments.wata import WataError
    from src.webapp import server as mod

    c, fake, store = paying

    async def to_check(*, since):
        return [SimpleNamespace(id="o", created_at=datetime.now(timezone.utc))]

    async def limited(*, since):
        raise WataError("http_429", retry_after=45)

    monkeypatch.setattr(repo, "wata_orders_to_check", to_check)
    fake.transactions = limited
    assert await mod.wata_poll_once(c.server.app) == 0


async def test_expired_links_are_polled_rarely_not_never(paying, monkeypatch):
    """Живые ссылки — каждый проход; истёкшие — раз в несколько проходов, но до
    недели: оплата, подтверждённая поздно или пока бот лежал, всё равно дойдёт."""
    from datetime import datetime, timedelta, timezone

    from src.db import repo
    from src.webapp import server as mod

    c, fake, store = paying
    now = datetime.now(timezone.utc)
    windows = []

    async def to_check(*, since):
        windows.append(now - since)
        return []

    monkeypatch.setattr(repo, "wata_orders_to_check", to_check)
    for n in range(mod.WATA_SLOW_EVERY):
        await mod.wata_poll_once(c.server.app, pass_no=n)
    wide = [w for w in windows if w >= timedelta(days=6)]
    assert len(wide) == 1, "истёкшие заказы — раз в WATA_SLOW_EVERY проходов"
    narrow = [w for w in windows if w < timedelta(days=6)]
    # Живая ссылка (час) плюс запас на попытку последних секунд.
    assert all(timedelta(minutes=60) < w < timedelta(minutes=80) for w in narrow)


async def test_too_many_orders_in_a_row_are_refused(paying, monkeypatch):
    """Каждый заказ — настоящая ссылка в WATA и работа для фонового опроса."""
    from src.db import repo

    c, fake, store = paying

    async def count(user_id, *, since):
        return len(store["orders"])

    monkeypatch.setattr(repo, "count_wata_orders", count)
    for _ in range(5):
        assert (await c.post("/api/wata/orders", json={"tokens": 240}, headers=auth())).status == 200
    assert (await c.post("/api/wata/orders", json={"tokens": 240}, headers=auth())).status == 429
    assert len(fake.created) == 5


async def test_orders_sent_all_at_once_still_respect_the_limit(paying, monkeypatch):
    """Проверка лимита и запись заказа разделены походом в базу. Десять
    запросов разом не должны все пройти проверку до первой записи."""
    import asyncio

    from src.db import repo

    c, fake, store = paying

    async def count(user_id, *, since):
        n = len(store["orders"])
        await asyncio.sleep(0.01)  # как настоящая база: пока считаем, приходят соседние запросы
        return n

    real_create = fake.create_link

    async def slow_create(**k):
        await asyncio.sleep(0.05)
        return await real_create(**k)

    monkeypatch.setattr(repo, "count_wata_orders", count)
    fake.create_link = slow_create
    got = await asyncio.gather(*(
        c.post("/api/wata/orders", json={"tokens": 240}, headers=auth()) for _ in range(10)
    ))
    assert sorted(r.status for r in got) == [200] * 5 + [429] * 5
    assert len(fake.created) == 5


# ------------------------------------------------------------ музыка из рилса

REEL_URL = "https://cdn.example.com/own-audio.m4a"


@pytest.fixture
def reel_fetch(monkeypatch):
    """Instagram без сети: «скачанный» трек — пара байт в папке приёма."""
    from src.pipeline import reel_audio
    from src.pipeline.reel_audio import ReelAudioError, ReelTrack

    from types import SimpleNamespace

    from src.db import repo

    seen = {"urls": [], "fail": None, "extractors": [], "files": []}

    async def upsert_user(user_id, **k):
        return SimpleNamespace(id=user_id, is_blocked=False, is_admin=False, balance=3, lang="ru",
                               language_code="ru", interface_lang=None)

    monkeypatch.setattr(repo, "upsert_user", upsert_user)

    async def fake_fetch(url, dst_dir, extractors="Instagram"):
        seen["urls"].append(url)
        seen["extractors"].append(extractors)
        if seen["fail"]:
            raise ReelAudioError(seen["fail"])
        path = Path(dst_dir) / "track.m4a"
        path.write_bytes(b"m4a!")
        return ReelTrack(path=path, duration=36.155)

    async def fake_file(url, dst_dir, client=None, authorized_only=False):
        assert authorized_only
        seen["files"].append(url)
        if seen["fail"]:
            raise ReelAudioError(seen["fail"])
        path = Path(dst_dir) / "track.bin"
        path.write_bytes(b"mp3!")
        return ReelTrack(path=path, duration=12.0)

    async def normalize(cfg, raw, audio):
        assert raw.is_file()
        audio.write_bytes(b"m4a!")
        return 12.0

    from src.webapp import server as mod
    monkeypatch.setattr(mod, "_normalize_music", normalize)
    monkeypatch.setattr(reel_audio, "fetch_reel_audio", fake_fetch)
    monkeypatch.setattr(reel_audio, "fetch_file_audio", fake_file)
    return seen


async def _music(client, url=REEL_URL, user_id=42):
    return await client.post("/api/music", json={"url": url, "rights_confirmed": True}, headers=auth(user_id))


async def test_an_authorized_file_link_gives_a_music_id(client, reel_fetch):
    from src.webapp import server as mod

    r = await _music(client)
    assert r.status == 200
    body = await r.json()
    assert body["duration"] == pytest.approx(12.0)
    folder = mod._music_dir(client.server.app[mod.CFG_KEY], body["music_id"])
    assert (folder / "track.m4a").read_bytes() == b"m4a!"
    assert json.loads((folder / "meta.json").read_text())["user_id"] == 42
    assert reel_fetch["files"] == [REEL_URL] and reel_fetch["urls"] == []
    assert (await client.get(body["url"].split("?")[0])).status == 403
    assert (await client.get(body["url"])).status == 200


@pytest.mark.parametrize("url", ["ftp://example.com/a.mp3", "file:///etc/passwd", "https://example.com"])
async def test_a_link_we_cannot_use_is_refused_without_downloading(client, reel_fetch, url):
    """Любая http(s)-ссылка на файл теперь допустима (её качает свой загрузчик с
    проверкой адресов), а не-http и ссылки без пути — нет."""
    r = await _music(client, url)
    assert r.status == 400
    assert reel_fetch["urls"] == [] and reel_fetch["files"] == []


@pytest.mark.parametrize("code, status", [
    ("no_audio", 422), ("unavailable", 422), ("instagram_down", 503), ("too_big", 413),
])
async def test_each_reel_failure_has_its_own_message(client, reel_fetch, code, status):
    from src.core.i18n import t
    from src.webapp import server as mod

    reel_fetch["fail"] = code
    r = await _music(client)
    assert r.status == status
    assert (await r.json())["error"] == t(f"music.{code}", "ru")
    assert not list(Path(client.server.app[mod.CFG_KEY].work_dir).glob("music-*"))


async def test_the_seventh_check_in_a_minute_is_refused(client, reel_fetch):
    for _ in range(6):
        assert (await _music(client)).status == 200
    assert (await _music(client)).status == 429
    assert (await _music(client, user_id=43)).status == 200, "лимит одного задел другого"


@pytest.fixture
def finish_ok(client, monkeypatch):
    """`finish`, который доходит до очереди: задача создаётся, файлы «заливаются»."""
    import uuid
    from types import SimpleNamespace

    from src.db import repo
    from src.db.models import Job, JobStatus
    from src.pipeline import probe as probe_mod
    from src.webapp import server as mod
    from src.worker import tasks

    seen = {"uploads": {}, "updates": {}, "enqueued": 0, "created": [], "job_ids": []}
    async def upsert_user(*a, **k):
        return SimpleNamespace(id=42, is_blocked=False, is_admin=False, balance=3, lang="ru",
                               language_code="ru", interface_lang=None)

    async def active_jobs_count(user_id=None):
        return seen["enqueued"]

    async def create_job(user_id, **options):
        job = Job(id=uuid.uuid4(), user_id=user_id, status=JobStatus.QUEUED, preset="glass", options={},
                  progress=0.0, delivered=False, source_duration=options.get("source_duration"))
        seen["created"].append(options)
        return job

    async def update_job(job_id, **k):
        seen["updates"].update(k)

    async def noop(*a, **k):
        return None

    async def upload(path, key, **k):
        seen["uploads"][key] = Path(path).read_bytes()
        return key

    class Queue:
        async def enqueue_job(self, name, job_id, **options):
            assert name == "process_job" and options["_job_id"] == job_id
            seen["enqueued"] += 1
            seen["job_ids"].append(job_id)

        async def close(self):
            return None

    async def get_queue(*a, **k):
        return Queue()

    monkeypatch.setattr(repo, "upsert_user", upsert_user)
    monkeypatch.setattr(repo, "active_jobs_count", active_jobs_count)
    monkeypatch.setattr(repo, "create_job", create_job)
    monkeypatch.setattr(repo, "update_job", update_job)
    monkeypatch.setattr(repo, "set_user_preset", noop)
    monkeypatch.setattr(repo, "set_user_settings", noop)
    monkeypatch.setattr(mod.storage, "upload", upload)
    monkeypatch.setattr(mod, "_notify_queued_job", noop)
    monkeypatch.setattr(tasks, "get_queue", get_queue)
    monkeypatch.setattr(probe_mod, "probe", lambda p: SimpleNamespace(duration=20.0, has_audio=True))
    return seen


async def test_finish_attaches_the_music_to_the_job(client, reel_fetch, finish_ok):
    from src.webapp import server as mod

    music_id = (await (await _music(client)).json())["music_id"]
    bottom = await _uploaded(client, b"abcd")
    r = await client.post(f"/api/uploads/{bottom}/finish",
                          json={"preset": "glass", "options": {}, "music_id": music_id},
                          headers=auth())
    assert r.status == 200
    body = await r.json()
    assert not body.get("music_dropped")
    key = finish_ok["updates"]["music_key"]
    assert key.endswith("/music.m4a")
    assert finish_ok["uploads"][key] == b"m4a!"
    assert not mod._music_dir(client.server.app[mod.CFG_KEY], music_id).exists()


@pytest.mark.parametrize("which", ["foreign", "missing", "junk"])
async def test_a_bad_music_id_only_drops_the_music(client, reel_fetch, finish_ok, which):
    """Монтаж запущен, пока трек ещё проверялся, или папку трека уже убрали:
    видео не перезаливается, ролик просто без музыки."""
    music_id = {
        "foreign": (await (await _music(client, user_id=43)).json())["music_id"],
        "missing": "0" * 32,
        "junk": "../x",
    }[which]
    bottom = await _uploaded(client, b"abcd")
    r = await client.post(f"/api/uploads/{bottom}/finish",
                          json={"preset": "glass", "options": {}, "music_id": music_id},
                          headers=auth())
    assert r.status == 200
    assert (await r.json())["music_dropped"] is True
    assert finish_ok["updates"].get("music_key") is None
    assert finish_ok["enqueued"] == 1


async def test_a_music_upload_failure_costs_only_the_music(client, reel_fetch, finish_ok, monkeypatch):
    from src.webapp import server as mod

    real = mod.storage.upload

    async def flaky(path, key, **k):
        if key.endswith("music.m4a"):
            raise RuntimeError("хранилище легло")
        return await real(path, key, **k)

    monkeypatch.setattr(mod.storage, "upload", flaky)
    music_id = (await (await _music(client)).json())["music_id"]
    bottom = await _uploaded(client, b"abcd")
    r = await client.post(f"/api/uploads/{bottom}/finish",
                          json={"preset": "glass", "options": {}, "music_id": music_id},
                          headers=auth())
    assert r.status == 200
    assert (await r.json())["music_dropped"] is True
    assert finish_ok["enqueued"] == 1


async def test_an_abandoned_music_folder_is_swept_like_an_upload(tmp_path, monkeypatch):
    import os
    import time as _time

    from src.worker import tasks

    monkeypatch.setattr(tasks.settings, "work_dir", tmp_path)
    old_dir, fresh_dir = tmp_path / "music-old", tmp_path / "music-fresh"
    for d, age in ((old_dir, 3 * 3600), (fresh_dir, 3600)):
        d.mkdir()
        (d / "track.m4a").write_bytes(b"x")
        t = _time.time() - age
        os.utime(d, (t, t))
    await tasks.cleanup_old_files({})
    assert not old_dir.exists(), "брошенный трек пролежал бы сутки"
    assert fresh_dir.exists()


async def test_a_new_track_replaces_the_users_previous_one(client, reel_fetch):
    """Шесть проверок в минуту по 25 МБ за два часа до уборки — гигабайты чужих
    треков. У человека живёт только последний: прежние ему уже не нужны."""
    from src.webapp import server as mod

    cfg = client.server.app[mod.CFG_KEY]
    first = (await (await _music(client)).json())["music_id"]
    other = (await (await _music(client, user_id=43)).json())["music_id"]
    second = (await (await _music(client)).json())["music_id"]
    assert not mod._music_dir(cfg, first).exists()
    assert mod._music_dir(cfg, second).exists()
    assert mod._music_dir(cfg, other).exists(), "снесли трек другого человека"


async def test_a_blocked_user_cannot_check_links(client, reel_fetch, monkeypatch):
    from types import SimpleNamespace

    from src.db import repo

    async def blocked(*a, **k):
        return SimpleNamespace(id=42, is_blocked=True, is_admin=False, balance=0, lang="ru",
                               language_code="ru", interface_lang=None)

    monkeypatch.setattr(repo, "upsert_user", blocked)
    r = await _music(client)
    assert r.status == 403
    assert reel_fetch["urls"] == []


async def test_no_track_is_fetched_onto_a_full_disk(client, reel_fetch, monkeypatch):
    import shutil as _shutil
    from collections import namedtuple

    from src.webapp import server as mod

    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(_shutil, "disk_usage", lambda p: usage(1, 1, mod.DISK_RESERVE_MB * 1024 * 1024))
    r = await _music(client)
    assert r.status == 507
    assert reel_fetch["urls"] == []


async def test_a_slow_earlier_check_does_not_delete_the_newer_track(client, reel_fetch, monkeypatch):
    """Ссылку A заменили на B; B скачалась первой и показана «Трек ✓», A —
    позже. A не имеет права снести B: в `finish` уйдёт именно B."""
    import asyncio

    from src.pipeline import reel_audio
    from src.pipeline.reel_audio import ReelTrack
    from src.webapp import server as mod

    release_a = asyncio.Event()

    async def fake_fetch(url, dst_dir, **kwargs):
        if "AAAAAAA" in url:
            await release_a.wait()
        path = Path(dst_dir) / "track.bin"
        path.write_bytes(b"m4a!")
        return ReelTrack(path=path, duration=10.0)

    monkeypatch.setattr(reel_audio, "fetch_file_audio", fake_fetch)
    slow = asyncio.ensure_future(_music(client, "https://cdn.example.com/AAAAAAA.m4a"))
    await asyncio.sleep(0.05)
    b = (await (await _music(client, "https://cdn.example.com/BBBBBBB.m4a")).json())["music_id"]
    release_a.set()
    assert (await slow).status == 200
    assert mod._music_dir(client.server.app[mod.CFG_KEY], b).exists(), "медленная A снесла свежую B"


async def test_typing_a_link_does_not_use_up_the_limit(client, reel_fetch):
    """Недописанная ссылка — не поход в Instagram и в лимит не идёт."""
    for partial in ["h", "https://www.insta", "https://www.instagram.com/re", "x", "y", "z", "w"]:
        assert (await _music(client, partial)).status == 400
    assert (await _music(client)).status == 200



@pytest.mark.parametrize("url", [
    "https://www.tiktok.com/@example/video/7537416115673173278",
    "https://www.instagram.com/reel/AAAAAAA/",
    "https://music.yandex.ru/album/1/track/2",
    "http://cdn.example.com/track.mp3",
])
async def test_social_streaming_and_non_https_links_do_not_fetch_audio(client, reel_fetch, url):
    r = await _music(client, url)
    assert r.status == 422
    assert reel_fetch["urls"] == reel_fetch["files"] == []



async def test_a_direct_file_link_is_fetched_by_our_own_downloader(client, reel_fetch):
    r = await _music(client, "https://cdn.example.com/track.mp3")
    assert r.status == 200 and (await r.json())["duration"] == 12.0
    assert reel_fetch["files"] == ["https://cdn.example.com/track.mp3"] and reel_fetch["urls"] == []


async def test_youtube_is_declined_with_a_clear_message(client, reel_fetch):
    from src.core.i18n import t

    r = await _music(client, "https://youtu.be/jNQXAC9IVRw")
    assert r.status == 422
    assert (await r.json())["error"] == t("music.unsupported", "ru")
    assert reel_fetch["urls"] == [] and reel_fetch["files"] == []


async def test_a_new_job_never_takes_a_font_from_the_request(client, finish_ok, monkeypatch):
    """Шрифт, присланный приложением (старая версия в кеше Telegram), не доезжает
    до задачи и стирается из профиля: убрать его человеку уже нечем."""
    from src.db import repo

    seen: dict = {}
    create = repo.create_job

    async def create_job(*a, **k):
        seen["options"] = k.get("options")
        return await create(*a, **k)

    async def set_user_settings(user_id, **k):
        seen["settings"] = k

    monkeypatch.setattr(repo, "create_job", create_job)
    monkeypatch.setattr(repo, "set_user_settings", set_user_settings)
    bottom = await _uploaded(client, b"abcd")
    r = await client.post(
        f"/api/uploads/{bottom}/finish",
        json={"preset": "glass", "options": {"font": "serif", "accent": "red"}},
        headers=auth(),
    )
    assert r.status == 200
    assert seen["options"]["font"] == "theme"
    assert seen["options"]["accent"] == "red", "цвет при этом остаётся выбором человека"
    assert {k: seen["settings"][k] for k in ("accent", "font")} == {"accent": "red", "font": "theme"}


async def test_the_effect_switches_are_remembered_between_reels(client, finish_ok, monkeypatch):
    """Переключатели эффектов пишутся в профиль вместе с цветом: их одиннадцать,
    и выставлять «свои» перед каждым роликом заново никто не станет. Нарезка не
    запоминается — её выбирают под конкретное видео."""
    from src.core.options import REMEMBERED
    from src.db import repo

    seen: dict = {}
    create = repo.create_job

    async def create_job(*a, **k):
        seen["options"] = k.get("options")
        return await create(*a, **k)

    async def set_user_settings(user_id, **k):
        seen["settings"] = k

    monkeypatch.setattr(repo, "create_job", create_job)
    monkeypatch.setattr(repo, "set_user_settings", set_user_settings)
    bottom = await _uploaded(client, b"abcd")
    r = await client.post(
        f"/api/uploads/{bottom}/finish",
        json={"preset": "glass", "options": {"studio": False, "tracking": False, "cut": False}},
        headers=auth(),
    )
    assert r.status == 200
    assert seen["options"]["studio"] is False and seen["options"]["tracking"] is False
    assert seen["options"]["smooth"] is True, "чего в запросе нет — включено"
    assert set(seen["settings"]) == {"accent", "font", *REMEMBERED}
    assert seen["settings"]["studio"] is False and seen["settings"]["tracking"] is False
    assert "cut" not in seen["settings"]


# ------------------------------------------------------------ вид приложения 27.11.2026


JOB_ID = "11111111-1111-1111-1111-111111111111"


def _done_job(**extra):
    """Готовый ролик, каким его отдаёт база: 24 ноября 00:38."""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from src.db.models import JobStatus

    born = datetime(2026, 11, 24, 0, 38, tzinfo=timezone.utc)
    fields = dict(
        id=JOB_ID, user_id=42, status=JobStatus.DONE, stage=None, progress=1.0, preset="glass",
        options={}, created_at=born, finished_at=born, source_duration=60.0, result_duration=40.0,
        error=None, error_code=None, delivered=True, result_key="results/x/result.mp4",
        files_purged_at=None,
    )
    fields.update(extra)
    return SimpleNamespace(**fields)


def test_a_finished_reel_carries_a_thumbnail_and_its_storage_deadline():
    """Строка списка: миниатюра и «хранится до 24 дек.» — срок от окончания
    монтажа, тот же, по которому файлы убирает воркер."""
    from src.webapp.server import _job_view

    cfg = Settings(_env_file=None, bot_token=TOKEN, storage_retention_days=30)
    view = _job_view(_done_job(), live=None, secret=TOKEN, lang="ru", cfg=cfg)
    path, token = view["thumb_url"].split("?t=")
    assert path == f"/media/{JOB_ID}.jpg"
    assert check_media_token(JOB_ID, token, TOKEN), "миниатюра ходит по той же подписи, что ролик"
    assert view["expires_at"].startswith("2026-12-24")


def test_a_reel_without_files_promises_neither():
    """Файлы убраны по сроку — ни кадра, ни даты; срок хранения выключен — даты нет."""
    from datetime import datetime, timezone

    from src.db.models import JobStatus
    from src.webapp.server import _job_view

    cfg = Settings(_env_file=None, bot_token=TOKEN, storage_retention_days=30)
    purged = _done_job(files_purged_at=datetime(2026, 12, 24, tzinfo=timezone.utc))
    view = _job_view(purged, live=None, secret=TOKEN, lang="ru", cfg=cfg)
    assert view["thumb_url"] is None and view["expires_at"] is None and view["purged"] is True

    running = _done_job(status=JobStatus.RUNNING, result_key=None, finished_at=None)
    view = _job_view(running, live=None, secret=TOKEN, lang="ru", cfg=cfg)
    assert view["thumb_url"] is None and view["expires_at"] is None

    forever = Settings(_env_file=None, bot_token=TOKEN, storage_retention_days=0)
    view = _job_view(_done_job(), live=None, secret=TOKEN, lang="ru", cfg=forever)
    assert view["thumb_url"] and view["expires_at"] is None


async def test_the_thumbnail_needs_a_signed_link(client):
    r = await client.get(f"/media/{JOB_ID}.jpg?t=garbage")
    assert r.status == 403


async def test_the_thumbnail_is_a_frame_of_the_reel(client, monkeypatch, tmp_path):
    """Кадр снимается ffmpeg-ом и кладётся в кеш; сам ролик ради кадра в кеше
    не остаётся — список из тридцати роликов иначе удвоил бы их место на диске."""
    import shutil
    import subprocess

    if shutil.which("ffmpeg") is None:
        pytest.skip("нужен ffmpeg")
    from src.db import repo
    from src.webapp import server as mod

    sample = tmp_path / "sample.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=270x480:rate=30",
         "-t", "1", "-pix_fmt", "yuv420p", str(sample)],
        check=True,
    )
    calls = []

    async def get_job(job_id):
        return _done_job() if str(job_id) == JOB_ID else None

    async def download(key, path):
        calls.append(key)
        shutil.copyfile(sample, path)
        return Path(path)

    monkeypatch.setattr(repo, "get_job", get_job)
    monkeypatch.setattr(mod.storage, "download", download)
    url = f"/media/{JOB_ID}.jpg?t={media_token(JOB_ID, TOKEN)}"

    r = await client.get(url)
    assert r.status == 200 and r.content_type == "image/jpeg"
    assert (await r.read())[:2] == b"\xff\xd8", "это JPEG"
    cache = tmp_path / "media-cache"
    assert sorted(f.name for f in cache.iterdir()) == [f"{JOB_ID}.jpg"], "ни ролика, ни недописанных файлов"

    assert (await client.get(url)).status == 200
    assert calls == ["results/x/result.mp4"], "второй запрос отдаёт готовый кадр из кеша"

    purged = await client.get(f"/media/22222222-2222-2222-2222-222222222222.jpg?t="
                              f"{media_token('22222222-2222-2222-2222-222222222222', TOKEN)}")
    assert purged.status == 404


async def test_bootstrap_carries_the_profile_links_and_the_referral_share(booted):
    """Строки профиля «Официальный канал», «Поддержка», «Публичная оферта» ведут
    по ссылкам с сервера; ненастроенная ссылка — пустая, и строки в приложении нет.
    Оферта и политика без своего адреса ведут на страницы самого приложения."""
    body = await (await booted.get("/api/bootstrap", headers=auth())).json()
    assert set(body["links"]) == {"channel", "support", "offer", "privacy"}
    assert body["links"]["channel"] == ""
    assert body["links"]["offer"] == "/legal/offer" and body["links"]["privacy"] == "/legal/privacy"
    # 30 % — и токенами, и партнёру деньгами (просьба владельца 14.12.2026).
    assert body["referral"]["percent"] == 30 and body["referral"]["partner"] is False
    assert body["referral"]["second"] == 10, "процент с друзей друзей (просьба владельца 15.12.2026)"
    assert "partner_percent" not in body


async def test_become_partner_switches_at_once_and_referrals_show_money(booted, monkeypatch):
    """«Стать партнёром» в приложении — статус сразу, без заявки; заработок в копейках."""
    from src.db import repo

    made = []

    async def become_partner(user_id):
        made.append(user_id)

    async def stats(user_id, *, since):
        return {"invited": 1, "invited_today": 0, "paid": 1, "paid_today": 0, "earned": 0,
                "earned_today": 0, "earned_kopecks": 32970, "earned_kopecks_today": 0}

    async def friends(user_id, *, since=None):
        return [{"name": "Друг", "joined_at": None, "earned": 0, "earned_kopecks": 32970, "paid": True}]

    windows = []

    async def summary(user_id, *, since=None):
        windows.append(since)
        return {"came": 60, "paid": 45, "earned": 0, "earned_kopecks": 32970}

    monkeypatch.setattr(repo, "become_partner", become_partner)
    monkeypatch.setattr(repo, "referral_stats", stats)
    monkeypatch.setattr(repo, "referral_friends", friends)
    monkeypatch.setattr(repo, "referral_summary", summary)
    r = await booted.post("/api/partner", headers=auth(42))
    assert r.status == 200 and (await r.json()) == {"partner": True}
    assert made == [42]
    body = await (await booted.get("/api/referrals?days=0", headers=auth(42))).json()
    assert body["stats"]["earned_kopecks"] == 32970
    assert body["friends"][0]["earned_kopecks"] == 32970
    # Сводка над списком — с сервера, по всем приглашённым, а не по показанным 50.
    assert body["summary"] == {"came": 60, "paid": 45, "earned": 0, "earned_kopecks": 32970}
    r = await booted.get("/api/referrals?days=99999999", headers=auth(42))
    assert r.status == 200, "несуразный период — это «всё время», а не 500"
    assert windows == [None, None]


async def test_the_history_tells_a_friend_of_a_friend_bonus_apart(booted, monkeypatch):
    """В «Истории» бонус со второго круга подписан по-своему: он не за своего друга."""
    from datetime import datetime, timedelta, timezone

    from src.db import repo

    now = datetime.now(timezone.utc)

    async def payments(user_id, limit=50):
        return []

    async def bonuses(user_id, limit=50):
        return [(now, 200, 2), (now - timedelta(minutes=1), 600, 1)]

    monkeypatch.setattr(repo, "user_payments", payments)
    monkeypatch.setattr(repo, "referral_bonuses", bonuses)
    items = (await (await booted.get("/api/payments", headers=auth(42))).json())["items"]
    assert [(i["kind"], i["share"], i["second"]) for i in items] == [("bonus", 200, True), ("bonus", 600, False)]


def test_a_support_contact_becomes_a_telegram_link():
    from src.webapp.server import _tg_link

    assert _tg_link("@reel_support") == "https://t.me/reel_support"
    assert _tg_link("https://t.me/reel_support") == "https://t.me/reel_support"
    assert _tg_link("напишите нам") == "", "из произвольного текста ссылку не выдумываем"
    assert _tg_link(None) == "" and _tg_link("  ") == ""


async def test_the_design_step_is_remembered_for_a_video_sent_to_the_chat(booted, monkeypatch):
    """«Отправить через чат»: тема и переключатели запоминаются без видео."""
    from src.core.preset import available
    from src.db import repo

    saved = {}

    async def set_preset(user_id, preset):
        saved["preset"] = (user_id, preset)

    async def set_settings(user_id, **values):
        saved["settings"] = (user_id, values)

    monkeypatch.setattr(repo, "set_user_preset", set_preset)
    monkeypatch.setattr(repo, "set_user_settings", set_settings)
    theme = sorted(available())[0]
    resp = await booted.post(
        "/api/settings", headers=auth(), json={"preset": theme, "options": {"sfx": False, "accent": "theme"}}
    )
    assert resp.status == 200
    assert saved["preset"] == (42, theme)
    user_id, values = saved["settings"]
    assert user_id == 42 and values["sfx"] is False and values["accent"] == "theme"


async def test_an_unknown_theme_is_not_remembered(booted, monkeypatch):
    from src.db import repo

    touched = []

    async def nope(*args, **kwargs):
        touched.append(args)

    monkeypatch.setattr(repo, "set_user_preset", nope)
    monkeypatch.setattr(repo, "set_user_settings", nope)
    resp = await booted.post("/api/settings", headers=auth(), json={"preset": "no-such-theme", "options": {}})
    assert resp.status == 400
    assert touched == []


async def test_chunks_sent_side_by_side_land_in_order(client):
    """Куски одного файла идут в несколько потоков (туннель: один поток 0.65 МБ/с,
    замер 06.12.2026) и приходят не по порядку. Пришедший раньше очереди ждёт и
    дописывается встык; `received` — всегда «принято подряд»."""
    import asyncio as _asyncio

    from src.webapp import server as mod

    body = bytes(range(256)) * 20  # 5120 байт, пять кусков по 1024
    r = await client.post("/api/uploads", json={"size": len(body), "name": "a.mp4"}, headers=auth())
    upload_id = (await r.json())["upload_id"]
    url = f"/api/uploads/{upload_id}"
    folder = mod._upload_dir(client.server.app[mod.CFG_KEY], upload_id)

    async def put(at: int, ahead: bool = True):
        r = await client.put(f"{url}?offset={at}" + ("&ahead=1" if ahead else ""),
                             data=body[at:at + 1024], headers=auth())
        return r.status, (await r.json()).get("received")

    # Третий и второй кусок пришли раньше первого: приняты, но подряд — ноль.
    assert await put(2048) == (200, 0)
    assert await put(1024) == (200, 0)
    assert (folder / "data").stat().st_size == 0
    # Без пометки «в несколько потоков» забежавший вперёд кусок — по-прежнему отказ.
    assert await put(3072, ahead=False) == (409, 0)
    # Первый встал — за ним сразу дописались оба ждавших.
    assert await put(0) == (200, 3072)
    assert not list(folder.glob("part-*"))
    # Остаток — разом, в любом порядке.
    got = await _asyncio.gather(put(4096), put(3072))
    assert max(n for _status, n in got) == len(body)
    assert (folder / "data").read_bytes() == body


async def test_chunks_far_ahead_are_not_stored(client, monkeypatch):
    """Придержанные куски занимают диск: дальше окна и сверх счёта их не берём."""
    from src.webapp import server as mod

    monkeypatch.setattr(mod, "UPLOAD_AHEAD_PARTS", 2)
    cfg = client.server.app[mod.CFG_KEY]
    step = cfg.webapp_chunk_mb * 1024 * 1024
    size = min(cfg.webapp_max_upload_mb * 1024 * 1024, 4 * step)
    r = await client.post("/api/uploads", json={"size": size}, headers=auth())
    upload_id = (await r.json())["upload_id"]
    url = f"/api/uploads/{upload_id}"

    r = await client.put(f"{url}?offset=100&ahead=1", data=b"x" * 10, headers=auth())
    assert r.status == 200
    r = await client.put(f"{url}?offset=200&ahead=1", data=b"x" * 10, headers=auth())
    assert r.status == 200
    r = await client.put(f"{url}?offset=300&ahead=1", data=b"x" * 10, headers=auth())
    assert r.status == 409 and (await r.json())["received"] == 0
    if size > 2 * step + 10:
        r = await client.put(f"{url}?offset={2 * step + 1}&ahead=1", data=b"x", headers=auth())
        assert r.status == 409


async def test_a_file_sent_before_is_not_uploaded_again(client, monkeypatch, tmp_path):
    """Тот же файл для второго ролика (06.12.2026: 639 МБ грузились минуты) берётся
    из хранилища: приём сразу полон. Сверяет сервер сам, по своему отпечатку, и
    только среди роликов этого человека."""
    from types import SimpleNamespace

    from src.webapp import server as mod

    body = bytes(range(256)) * 40
    stored = tmp_path / "stored.mp4"
    stored.write_bytes(body)
    other = tmp_path / "other.mp4"
    other.write_bytes(bytes(reversed(body)))
    files = {"k/same": stored, "k/other": other}
    asked: list[int] = []

    async def user_jobs(user_id, limit=30):
        asked.append(user_id)
        return [
            SimpleNamespace(id="j0", source_key="k/other", source_parts=None, source_size=len(body)),
            SimpleNamespace(id="j1", source_key="k/gone", source_parts=None, source_size=len(body)),
            SimpleNamespace(id="j2", source_key="k/same", source_parts=None, source_size=len(body)),
        ]

    async def download(key, path):
        if key not in files:
            raise FileNotFoundError(key)
        Path(path).write_bytes(files[key].read_bytes())
        return Path(path)

    monkeypatch.setattr(mod.repo, "user_jobs", user_jobs)
    monkeypatch.setattr(mod.storage, "download", download)
    monkeypatch.setattr(mod, "REUSE_CANDIDATES", 3)
    print_ = mod.file_fingerprint(stored)

    r = await client.post("/api/uploads", json={"size": len(body), "fingerprint": print_}, headers=auth())
    got = await r.json()
    assert got["reused"] is True and got["received"] == len(body)
    folder = mod._upload_dir(client.server.app[mod.CFG_KEY], got["upload_id"])
    assert (folder / "data").read_bytes() == body
    assert sorted(p.name for p in folder.iterdir()) == ["data", "meta.json"]
    assert asked and len(set(asked)) == 1, "искали только у этого человека"

    # Другой файл того же размера — обычная загрузка с нуля.
    r = await client.post("/api/uploads", json={"size": len(body), "fingerprint": "0" * 64}, headers=auth())
    got = await r.json()
    assert got["reused"] is False and got["received"] == 0
    # Приложение без отпечатка (старое, из кэша) в базу не ходит вовсе.
    asked.clear()
    r = await client.post("/api/uploads", json={"size": len(body)}, headers=auth())
    assert (await r.json())["received"] == 0 and not asked


def test_the_fingerprint_reads_three_windows_of_a_big_file(tmp_path, monkeypatch):
    from src.webapp import server as mod

    monkeypatch.setattr(mod, "FINGERPRINT_WINDOW", 100)
    a = tmp_path / "a"
    a.write_bytes(bytes(1000))
    same = mod.file_fingerprint(a)
    for at, differs in ((50, True), (520, True), (950, True), (300, False)):
        b = bytearray(1000)
        b[at] = 1
        a.write_bytes(bytes(b))
        assert (mod.file_fingerprint(a) != same) is differs, at
    a.write_bytes(bytes(1001))
    assert mod.file_fingerprint(a) != same, "размер входит в отпечаток"


# ------------------------------------------------------------------ документы


async def test_offer_and_privacy_pages_are_public(client):
    for name, heading in (("offer", "Пользовательское соглашение"), ("privacy", "Политика конфиденциальности")):
        r = await client.get(f"/legal/{name}")
        assert r.status == 200
        page = await r.text()
        assert heading in page
        assert "<h2>1." in page


async def test_unknown_legal_page_is_404(client):
    assert (await client.get("/legal/secrets")).status == 404
    assert (await client.get("/legal/..%2Fserver.py")).status == 404


def test_legal_markdown_escapes_html_and_keeps_only_https_links():
    from src.webapp.server import legal_html

    title, body = legal_html(
        "# Док <b>\n\n## 1. Раздел\n\n**Жирно** и [бот](https://t.me/x), но не [это](javascript:alert(1))."
    )
    assert title == "Док <b>"
    assert "<h1>Док &lt;b&gt;</h1>" in body
    assert "<h2>1. Раздел</h2>" in body
    assert "<strong>Жирно</strong>" in body
    assert '<a href="https://t.me/x">бот</a>' in body
    assert "javascript:" in body and 'href="javascript' not in body



@pytest.mark.parametrize("client_code,chosen,expected", [
    ("en-US", None, "en"), ("ru", None, "ru"),
    ("ru", "en", "en"), ("en-US", "ru", "ru"),
])
async def test_bootstrap_detects_telegram_language_unless_user_chose_one(booted, monkeypatch, client_code, chosen, expected):
    from src.db import repo
    base_upsert = repo.upsert_user

    async def upsert(uid, **fields):
        got = await base_upsert(uid, **fields)
        got.lang = chosen
        return got

    monkeypatch.setattr(repo, "upsert_user", upsert)
    data = sign_init_data(
        {"auth_date": str(int(time.time())),
         "user": json.dumps({"id": 42, "first_name": "T", "language_code": client_code})}, TOKEN,
    )
    r = await booted.get("/api/bootstrap", headers={"Authorization": f"tma {data}"})
    assert r.status == 200
    assert (await r.json())["user"]["lang"] == expected
async def test_direct_music_requires_authorization_before_fetch(client, reel_fetch):
    r = await client.post("/api/music", json={"url": REEL_URL}, headers=auth())
    assert r.status == 400
    assert reel_fetch["files"] == reel_fetch["urls"] == []


async def test_own_music_file_upload_preview_and_volume_submit(client, finish_ok, tmp_path):
    from src.core.proc import affmpeg
    source = tmp_path / "synthetic.wav"
    await affmpeg(["-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(source)], timeout=15)
    bad = await client.post("/api/music-upload", headers=auth(), data=b"not audio")
    assert bad.status == 415
    r = await client.post("/api/music-upload", headers=auth(), data=source.read_bytes())
    assert r.status == 200, await r.text()
    data = await r.json()
    preview = await client.get(data["url"], headers={"Range": "bytes=0-15"})
    assert preview.status == 206 and b"ftyp" in await preview.read()
    bottom = await _uploaded(client, b"abcd")
    r = await client.post(f"/api/uploads/{bottom}/finish",
        json={"preset": "glass", "options": {"music": False, "music_volume": 37}, "music_id": data["music_id"]},
        headers=auth())
    assert r.status == 200, await r.text()
    assert finish_ok["created"][0]["options"]["music_volume"] == 37
    assert finish_ok["updates"]["music_key"].endswith("/music.m4a")
    assert not (await r.json()).get("music_dropped")


async def test_invalid_volume_does_not_consume_video_upload(client, finish_ok):
    bottom = await _uploaded(client, b"abcd")
    path = f"/api/uploads/{bottom}/finish"
    r = await client.post(path, json={"preset": "glass", "options": {"music_volume": 101}}, headers=auth())
    assert r.status == 400 and not finish_ok["created"]
    r = await client.post(path, json={"preset": "glass", "options": {"music_volume": 20, "music": True}}, headers=auth())
    assert r.status == 200 and finish_ok["created"][0]["options"]["music_volume"] == 20


async def test_starter_is_hidden_on_paid_bootstrap(booted, monkeypatch):
    from src.db import repo
    async def unlocked(_): return True
    monkeypatch.setattr(repo, "clean_export_unlocked", unlocked)
    response = await booted.get("/api/bootstrap", headers=auth())
    assert response.status == 200
    assert [p["tokens"] for p in (await response.json())["packages"]] == [240, 590, 1170]


async def test_starter_invoice_eligibility_and_price(booted, monkeypatch):
    from src.db import repo
    from src.webapp import server as mod
    from unittest.mock import AsyncMock
    lookup = AsyncMock(return_value=None)
    invoice = AsyncMock(return_value="https://t.me/invoice/test")
    monkeypatch.setattr(repo, "starter_checkout_reason", lookup)
    booted.server.app[mod.BOT_KEY].create_invoice_link = invoice
    response = await booted.post("/api/invoice", json={"tokens": 23}, headers=auth())
    assert response.status == 200
    lookup.assert_awaited_once_with(42)
    kw = invoice.await_args.kwargs
    assert kw["payload"] == "tokens:23" and kw["currency"] == "XTR"
    assert kw["prices"][0].amount == 136
    lookup.return_value = "pay.starter_used"
    invoice.reset_mock()
    assert (await booted.post("/api/invoice", json={"tokens": 23}, headers=auth())).status == 409
    invoice.assert_not_awaited()


async def test_starter_sbp_uses_server_amount_and_eligibility(paying, monkeypatch):
    from src.db import repo
    from unittest.mock import AsyncMock
    c, fake, store = paying
    create = AsyncMock(side_effect=repo.create_wata_order)
    monkeypatch.setattr(repo, "create_starter_wata_order", create)
    response = await c.post("/api/wata/orders", json={"tokens": 23, "rub": 1}, headers=auth())
    assert response.status == 200
    create.assert_awaited_once_with(user_id=42, tokens=23, rub=199, amount_minor=19900)
    assert fake.created[0]["amount_minor"] == 19900
    create.side_effect = repo.StarterUnavailable("pay.starter_pending")
    bad = await c.post("/api/wata/orders", json={"tokens": 23}, headers=auth())
    assert bad.status == 409 and len(fake.created) == 1


@pytest.mark.parametrize("duration,audio,reason", [
    (4.9, True, "too_short"),
    (900.1, True, "too_long"),
    (30.0, False, "no_audio"),
])
async def test_upload_finish_validation_audit_has_reason_and_duration(client, finish_env, monkeypatch,
                                                                     duration, audio, reason):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src.db import audit
    from src.pipeline import probe as probe_mod
    events = AsyncMock()
    monkeypatch.setattr(audit, "record", events)
    monkeypatch.setattr(probe_mod, "probe", lambda p: SimpleNamespace(duration=duration, has_audio=audio))
    uid = await _uploaded(client, b"abcd")
    resp = await client.post(f"/api/uploads/{uid}/finish", json={"preset": "glass", "options": {}}, headers=auth())
    assert resp.status == 400
    event, = [c.kwargs for c in events.await_args_list if c.kwargs["action"] == "upload_finish"]
    assert event["error_code"] == reason and event["duration_s"] == duration
    assert event["reference_id"] == uid and event["http_status"] == 400
    assert event["size_bytes"] == 4 and finish_env["created"] == 0


async def test_upload_concat_failure_audits_total_measured_duration(client, finish_env, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src.db import audit
    from src.pipeline import probe as probe_mod, split
    events = AsyncMock()
    monkeypatch.setattr(audit, "record", events)
    monkeypatch.setattr(probe_mod, "probe", lambda p: SimpleNamespace(duration=451.0, has_audio=True))
    monkeypatch.setattr(split, "top_video_seconds", lambda p: 451.0)
    first, second = await _uploaded(client, b"one!"), await _uploaded(client, b"two!!")
    resp = await client.post(f"/api/uploads/{first}/finish", json={"preset":"glass", "options":{},
                       "extra_upload_ids":[second]}, headers=auth())
    assert resp.status == 400
    event, = [c.kwargs for c in events.await_args_list if c.kwargs["action"] == "upload_finish"]
    assert event["error_code"] == "too_long" and event["duration_s"] == 902.0
    assert event["size_bytes"] == 9 and finish_env["created"] == 0


@pytest.mark.parametrize("duration", [5.0, 900.0])
async def test_upload_finish_accepts_new_duration_boundaries(client, finish_ok, monkeypatch, duration):
    from types import SimpleNamespace
    from src.pipeline import probe as probe_mod
    from src.webapp import server as mod
    monkeypatch.setattr(probe_mod, "probe", lambda p: SimpleNamespace(duration=duration, has_audio=True,
                                                                    width=720, height=1280, fps=30))
    monkeypatch.setattr(mod, "long_space_ok", lambda *a: True)
    uid = await _uploaded(client, b"abc!")
    resp = await client.post(f"/api/uploads/{uid}/finish", json={"preset":"glass","options":{}}, headers=auth())
    assert resp.status == 200
    assert finish_ok["created"][0]["source_duration"] == duration and finish_ok["enqueued"] == 1


@pytest.mark.parametrize("mode,expected,code", [
    ("format", 400, "long_video_format"),
    ("size", 400, "long_video_size"),
    ("space", 507, "long_video_space"),
])
async def test_long_video_rejected_before_charge(client, finish_env, monkeypatch, mode, expected, code):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src.core import video_limits
    from src.db import audit
    from src.pipeline import probe as probe_mod
    from src.webapp import server as mod
    events = AsyncMock()
    monkeypatch.setattr(audit, "record", events)
    monkeypatch.setattr(probe_mod, "probe", lambda p: SimpleNamespace(duration=240.0, has_audio=True,
                               width=3840 if mode == "format" else 720, height=1280, fps=30))
    if mode == "size":
        # Exercise the real cap path without allocating a 120 MiB test upload.
        monkeypatch.setattr(video_limits, "LONG_VIDEO_MAX_MB", 0)
    monkeypatch.setattr(mod, "long_space_ok", lambda *a: mode != "space")
    uid = await _uploaded(client, b"abc!")
    resp = await client.post(f"/api/uploads/{uid}/finish", json={"preset":"glass","options":{}}, headers=auth())
    assert resp.status == expected and finish_env["created"] == 0
    event, = [c.kwargs for c in events.await_args_list if c.kwargs["action"] == "upload_finish"]
    assert event["error_code"] == code and event["duration_s"] == 240.0


async def test_channel_reward_bootstrap_and_auth_and_single_claim(booted, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src.db import channel_rewards
    from src.webapp import server as mod
    cfg = booted.server.app[mod.CFG_KEY]
    recorded = AsyncMock()
    monkeypatch.setattr(mod.audit, "record", recorded)
    cfg.channel_reward_enabled = True
    cfg.channel_url = "https://t.me/Example_Channel"
    checked = AsyncMock(return_value=False)
    grant = AsyncMock(return_value=(True, 26))
    monkeypatch.setattr(channel_rewards, "claimed", checked)
    monkeypatch.setattr(channel_rewards, "grant_verified", grant)
    bot = booted.server.app[mod.BOT_KEY]
    bot.id = 123
    bot.get_chat_member = AsyncMock(side_effect=[SimpleNamespace(status="administrator"),
                                                SimpleNamespace(status="member")])
    boot = await booted.get("/api/bootstrap", headers=auth())
    assert boot.status == 200
    assert (await boot.json())["channel_reward"] == {
        "enabled": True, "claimed": False, "tokens": 23, "url": cfg.channel_url,
    }
    assert (await booted.post("/api/channel-reward/claim", json={})).status == 401
    bot.get_chat_member.assert_not_awaited()
    got = await booted.post("/api/channel-reward/claim", json={"user_id":999}, headers=auth())
    assert got.status == 200 and (await got.json())["status"] == "granted"
    grant.assert_awaited_once_with(42)
    assert bot.get_chat_member.await_args.kwargs["user_id"] == 42
    checked.return_value = True
    bot.get_chat_member.reset_mock()
    again = await booted.post("/api/channel-reward/claim", json={}, headers=auth())
    assert again.status == 200 and (await again.json())["status"] == "already_claimed"
    bot.get_chat_member.assert_not_awaited()
    grant.assert_awaited_once()
    reward_events = [c.kwargs for c in recorded.await_args_list if c.kwargs["action"] == "channel_reward"]
    assert [(e["source"], e["error_code"]) for e in reward_events] == [
        ("webapp", "granted"), ("webapp", "already_claimed"),
    ]


async def test_channel_reward_disabled_has_no_lookup_or_grant(booted, monkeypatch):
    from unittest.mock import AsyncMock
    from src.db import audit, channel_rewards
    checked = AsyncMock()
    recorded = AsyncMock()
    monkeypatch.setattr(channel_rewards, "claimed", checked)
    monkeypatch.setattr(audit, "record", recorded)
    got = await booted.post("/api/channel-reward/claim", json={}, headers=auth())
    assert got.status == 404
    checked.assert_not_awaited()
    recorded.assert_awaited_once_with(user_id=42, source="webapp", action="channel_reward",
                                     outcome="rejected", error_code="disabled")


@pytest.mark.parametrize("enabled,starting_balance,initial_claimed", [
    (False, 77, False), (True, 0, False), (True, 77, False), (True, 100, True),
])
async def test_channel_reward_browser_boot(booted, monkeypatch, enabled, starting_balance, initial_claimed):
    """Run actual complete HTML/JS, with signed synthetic user + fake Telegram."""
    import os
    import shutil
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    if os.getenv("TEST_BROWSER_REQUIRED"):
        from playwright import async_api as playwright
    else:
        playwright = pytest.importorskip("playwright.async_api")
    executable = (os.getenv("TEST_CHROMIUM_EXECUTABLE") or shutil.which("google-chrome")
                  or shutil.which("chromium") or shutil.which("chromium-browser"))
    if not executable:
        if os.getenv("TEST_BROWSER_REQUIRED"):
            pytest.fail("Chromium/Chrome is required for Mini App boot smoke tests")
        pytest.skip("Chromium/Chrome not installed")

    from src.db import channel_rewards, repo
    from src.webapp import server as mod

    cfg = booted.server.app[mod.CFG_KEY]
    cfg.channel_reward_enabled = enabled
    cfg.channel_url = "https://t.me/Example_Channel"
    user = SimpleNamespace(id=42, balance=starting_balance, videos_done=1, preset="pulse",
                           settings={}, lang=None, ref_credit=0, partner_since=None,
                           is_blocked=False, username="synthetic", first_name="Test",
                           language_code="ru", is_admin=False)
    claimed = initial_claimed
    membership = "left"

    async def was_claimed(user_id):
        assert user_id == 42
        return claimed

    async def grant(user_id):
        nonlocal claimed
        assert user_id == 42
        assert not claimed
        claimed = True
        user.balance += 23
        return True, user.balance

    async def member(*, chat_id, user_id):
        assert chat_id == "@Example_Channel"
        return SimpleNamespace(status="administrator" if user_id == 123 else membership)

    check = AsyncMock(side_effect=was_claimed)
    credit = AsyncMock(side_effect=grant)
    monkeypatch.setattr(channel_rewards, "claimed", check)
    monkeypatch.setattr(channel_rewards, "grant_verified", credit)
    monkeypatch.setattr(repo, "get_user", AsyncMock(return_value=user))
    monkeypatch.setattr(repo, "upsert_user", AsyncMock(return_value=user))
    monkeypatch.setattr(repo, "user_jobs", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "_links", AsyncMock(return_value={}))
    monkeypatch.setattr(mod.audit, "record", AsyncMock())
    bot = booted.server.app[mod.BOT_KEY]
    bot.id = 123
    bot.get_chat_member = AsyncMock(side_effect=member)

    async with playwright.async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=executable, args=["--no-sandbox"])
        try:
            page = await browser.new_page(viewport={"width":390,"height":844})
            exceptions = []
            page.on("pageerror", lambda error: exceptions.append(str(error)))
            origin = str(booted.make_url("/")).rstrip("/")
            signed = json.dumps(init_data())

            async def isolate(route):
                if route.request.url.startswith(origin + "/"):
                    await route.continue_()
                elif route.request.url == "https://telegram.org/js/telegram-web-app.js":
                    await route.fulfill(content_type="application/javascript", body=f"""
                      window.popups = [];
                      window.links = [];
                      window.Telegram = {{WebApp: {{
                        initData: {signed}, initDataUnsafe: {{user: {{id:42, language_code:"ru"}}}},
                        ready() {{}}, expand() {{}},
                        BackButton: {{onClick() {{}}, show() {{}}, hide() {{}}}},
                        showPopup(x) {{ window.popups.push(x); }},
                        openTelegramLink(x) {{ window.links.push(x); }}
                      }}}};
                    """)
                else:
                    await route.abort()

            await page.route("**/*", isolate)
            await page.goto(origin + "/")
            home = page.locator('[data-screen="home"]')
            card = home.locator("[data-channel-reward]")
            tariff_card = page.locator('[data-screen="tariffs"] [data-channel-reward]')
            await home.wait_for(state="visible", timeout=10000)
            await page.locator("#home-recent button").wait_for()
            assert await page.locator(".balance-pill [data-balance-count]").inner_text() == str(starting_balance)
            assert not exceptions
            assert await card.is_visible() == (enabled and not initial_claimed)
            if not enabled or initial_claimed:
                assert await tariff_card.get_attribute("hidden") is not None
                credit.assert_not_awaited()
                bot.get_chat_member.assert_not_awaited()
                if not enabled:
                    check.assert_not_awaited()
                return

            # Both cards are rendered, but only the current screen is visible.
            assert await tariff_card.get_attribute("hidden") is None
            await card.locator("button").first.click()
            assert await page.evaluate("window.links") == [cfg.channel_url]
            # Nonmember sees a localized rejection; no credit is issued.
            await card.locator("button").last.click()
            await page.wait_for_function("window.popups.length === 1")
            assert await card.is_visible()
            assert user.balance == starting_balance
            credit.assert_not_awaited()
            membership = "member"
            # Actual click, authenticated POST, server's verified member path.
            await card.locator("button").last.click()
            await card.wait_for(state="hidden")
            assert await tariff_card.get_attribute("hidden") is not None
            await page.wait_for_function(
                "(n) => document.querySelector('.balance-pill [data-balance-count]').textContent === String(n)",
                arg=starting_balance + 23,
            )
            credit.assert_awaited_once_with(42)
            # Reopening after reload and replaying the signed claim cannot grant again.
            await page.reload()
            await home.wait_for(state="visible")
            await page.locator("#home-recent button").wait_for()
            assert not await card.is_visible()
            assert await page.locator(".balance-pill [data-balance-count]").inner_text() == str(starting_balance + 23)
            replay = await page.evaluate("""async () => await (await fetch('/api/channel-reward/claim', {
                method:'POST', headers:{Authorization:'tma ' + window.Telegram.WebApp.initData}
              })).json()""")
            assert replay == {"status": "already_claimed", "balance": starting_balance + 23}
            credit.assert_awaited_once_with(42)
            assert not exceptions
        finally:
            await browser.close()
