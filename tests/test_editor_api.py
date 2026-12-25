"""Редактор сцен, сторона сервера: сцены ролика и «Собрать» (новая версия).

База, очередь и бот — двойники: проверяется, что именно сервер списывает, что
кладёт в новую задачу и что отказывает до списания. Сами правки листа —
`tests/test_edit.py`.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.core.config import REPO_ROOT, Settings
from src.db.models import JobStatus
from src.webapp.auth import sign_init_data
from tests.test_edl import base_edl

TOKEN = "123456:TEST-token"
JOB_ID = "11111111-1111-1111-1111-111111111111"
ROOT_ID = "22222222-2222-2222-2222-222222222222"


def auth(user_id: int = 42) -> dict[str, str]:
    data = sign_init_data(
        {"auth_date": str(int(time.time())), "user": json.dumps({"id": user_id, "first_name": "Т"})}, TOKEN
    )
    return {"Authorization": f"tma {data}"}


def done_job(**extra):
    edl = base_edl()
    fields = dict(
        id=uuid.UUID(JOB_ID), user_id=42, status=JobStatus.DONE, stage=None, progress=1.0, preset="glass",
        options={"cut": True}, created_at=datetime(2026, 11, 24, tzinfo=timezone.utc),
        finished_at=datetime(2026, 11, 24, tzinfo=timezone.utc), source_duration=5.0, result_duration=4.9,
        error=None, error_code=None, delivered=True, result_key="results/x/result.mp4",
        files_purged_at=None, edl=json.loads(edl.model_dump_json()), kind="video", root_id=None, version=1,
        music_key=None,
    )
    fields.update(extra)
    return SimpleNamespace(**fields)


@pytest.fixture
async def stand(tmp_path, monkeypatch):
    """Клиент и журнал того, что сервер сделал с базой, очередью и чатом."""
    from src.bot.handlers import video
    from src.db import audit, repo
    from src.webapp.server import create_app
    from src.worker import tasks

    log = SimpleNamespace(created=[], queued=[], said=[], watched=[], refunded=[], balance=100, jobs={},
                          no_balance=False, blocked=False, admin=False, active=0, queue=0)
    log.jobs[JOB_ID] = done_job()

    async def upsert(user_id, **fields):
        return SimpleNamespace(id=user_id, balance=log.balance, videos_done=1, preset="glass", settings={},
                               lang="ru", ref_credit=0, partner_since=None, username=None, first_name="Т", language_code="ru",
                               is_admin=log.admin, is_blocked=log.blocked)

    async def active_jobs_count(user_id=None):
        return log.active if user_id is not None else log.queue

    async def get_job(job_id):
        return log.jobs.get(str(job_id))

    async def create_job(user_id, **kw):
        if log.no_balance:
            raise repo.InsufficientBalance(user_id)
        log.created.append(kw)
        # Номер версии в настоящей базе считает `create_job` (version=None).
        version = 3 if kw.get("version", 1) is None else kw.get("version", 1)
        made = done_job(id=uuid.uuid4(), status=JobStatus.QUEUED, result_key=None, version=version,
                        root_id=kw.get("root_id"), edl=kw.get("edl"), options=kw["options"], preset=kw["preset"],
                        kind=kw.get("kind", "video"), music_key=kw.get("music_key"))
        log.jobs[str(made.id)] = made
        return made

    async def nothing(*a, **k):
        return None

    async def refund(job_id):
        log.refunded.append(str(job_id))
        return True

    class Queue:
        async def enqueue_job(self, name, job_id, **kw):
            log.queued.append((name, job_id))

        async def close(self):
            pass

    async def get_queue(*a, **k):
        return Queue()

    async def send_message(chat_id, text, **kw):
        log.said.append(text)
        return SimpleNamespace(message_id=7)

    async def me():
        return SimpleNamespace(username="bot", first_name="Бот")

    monkeypatch.setattr(audit, "record", nothing)
    monkeypatch.setattr(repo, "upsert_user", upsert)
    async def unlocked(_user_id):
        return log.admin
    monkeypatch.setattr(repo, "clean_export_unlocked", unlocked)
    monkeypatch.setattr(repo, "get_job", get_job)
    monkeypatch.setattr(repo, "active_jobs_count", active_jobs_count)
    monkeypatch.setattr(repo, "create_job", create_job)
    monkeypatch.setattr(repo, "update_job", nothing)
    monkeypatch.setattr(repo, "mark_failed", nothing)
    monkeypatch.setattr(repo, "refund_job", refund)
    monkeypatch.setattr(tasks, "get_queue", get_queue)
    monkeypatch.setattr(video, "watch_job", lambda *a: log.watched.append(a[3]))

    cfg = Settings(_env_file=None, bot_token=TOKEN, work_dir=tmp_path, tokens_per_edit=4,
                   free_videos=False, audio_post_enabled=True, music_dir=REPO_ROOT / "assets" / "music")
    app = create_app(bot=SimpleNamespace(me=me, send_message=send_message), cfg=cfg)  # type: ignore[arg-type]
    async with TestClient(TestServer(app)) as client:
        yield client, log


async def test_the_editor_gets_the_scenes_of_a_finished_reel(stand):
    client, _ = stand
    r = await client.get(f"/api/jobs/{JOB_ID}/scenes", headers=auth())
    assert r.status == 200
    body = await r.json()
    assert [s["text"] for s in body["scenes"]] == ["w0 w1 w2", "w3 w4 w5", "w6 w7 w8"]
    assert body["cost"] == 4 and body["preset"] == "glass" and body["job"]["editable"] is True
    assert body["job"]["version"] == 1 and body["job"]["kind"] == "video"


async def test_a_reel_without_music_can_preview_and_add_a_library_track(stand):
    from src.core.edit import MUSIC_STEP_QUIET
    from src.core.preset import load_preset
    from src.pipeline.music import load_catalog, music_spec
    from src.webapp.server import CFG_KEY

    client, log = stand
    response = await client.get(f"/api/jobs/{JOB_ID}/scenes", headers=auth())
    data = await response.json()
    assert data["music"] is None
    choice = data["music_catalog"][0]
    assert set(choice) == {"key", "title", "url"}
    preview = await client.get(choice["url"], headers={"Range": "bytes=0-15"})
    assert preview.status == 206 and preview.content_type.startswith("audio/")
    assert len(await preview.read()) == 16

    response = await client.post(f"/api/jobs/{JOB_ID}/edit", headers=auth(), json={
        "edits": {"music_track": choice["key"], "music": "quiet"},
    })
    assert response.status == 200, await response.text()
    track = next(track for track in load_catalog(client.app[CFG_KEY]) if track.key == choice["key"])
    spec = music_spec(track, target_lufs=load_preset("glass").audio.target_lufs)
    assert log.created[0]["edl"]["music"] == {
        **spec.model_dump(), "gain_db": spec.gain_db + MUSIC_STEP_QUIET,
    }
    assert log.jobs[JOB_ID].edl["music"] is None
    version = log.jobs[(await response.json())["job"]["id"]]
    version.status = JobStatus.DONE
    response = await client.get(f"/api/jobs/{version.id}/scenes", headers=auth())
    assert (await response.json())["music"] == {"source": "asset", "off": False, "track": choice["key"], "volume": 20}


async def test_an_unknown_track_cannot_be_played_or_added(stand):
    client, log = stand
    assert (await client.get("/music-preview/unknown-track")).status == 404
    response = await client.post(f"/api/jobs/{JOB_ID}/edit", headers=auth(), json={
        "edits": {"music_track": "../outside.m4a"},
    })
    assert response.status == 400 and log.created == [] and log.queued == []


async def test_uploaded_music_is_private_and_survives_editing_a_version(stand, tmp_path, monkeypatch):
    from src.core.proc import affmpeg
    from src.storage.s3 import LocalStorage
    from src.webapp import server

    client, log = stand
    local = LocalStorage(Settings(_env_file=None, storage_dir=tmp_path / "storage"))
    monkeypatch.setattr(server, "storage", local)
    source = tmp_path / "own.wav"
    await affmpeg(["-f", "lavfi", "-i", "sine=frequency=900:duration=1", str(source)], timeout=15)
    route = f"/api/jobs/{JOB_ID}"
    uploaded = await client.post(route + "/music-upload", headers=auth(), data=source.read_bytes())
    assert uploaded.status == 200, await uploaded.text()
    track = await uploaded.json()
    assert (await client.get(track["url"].split("?")[0])).status == 403
    preview = await client.get(track["url"], headers={"Range": "bytes=0-15"})
    assert preview.status == 206 and preview.content_type == "audio/mp4"
    assert b"ftyp" in await preview.read()

    # Даже тому же человеку ID загрузки нельзя подставить в другой редактор.
    log.jobs[ROOT_ID] = done_job(id=uuid.UUID(ROOT_ID))
    edits = {"edits": {"music_upload": track["id"]}}
    assert (await client.post(f"/api/jobs/{ROOT_ID}/edit", headers=auth(), json=edits)).status == 400
    response = await client.post(route + "/edit", headers=auth(), json=edits)
    assert response.status == 200, await response.text()
    made = log.jobs[(await response.json())["job"]["id"]]
    assert made.edl["music"]["source"] == "reel" and await local.exists(made.music_key)
    assert log.jobs[JOB_ID].music_key is None

    made.status = JobStatus.DONE
    edited_route = f"/api/jobs/{made.id}"
    data = await (await client.get(edited_route + "/scenes", headers=auth())).json()
    saved = await client.get(data["music"]["upload_url"])
    assert saved.status == 200 and b"ftyp" in (await saved.read())[:16]
    response = await client.post(edited_route + "/edit", headers=auth(), json={"edits": {"music": "quiet"}})
    assert response.status == 200, await response.text()
    inherited = log.created[-1]["music_key"]
    assert inherited != made.music_key and await local.exists(inherited)


async def test_non_audio_files_are_rejected_before_editing(stand):
    client, log = stand
    response = await client.post(f"/api/jobs/{JOB_ID}/music-upload", headers=auth(), data=b"not audio")
    assert response.status == 415 and log.created == []


async def test_somebody_elses_reel_is_not_found(stand):
    client, _ = stand
    r = await client.get(f"/api/jobs/{JOB_ID}/scenes", headers=auth(user_id=77))
    assert r.status == 404


async def test_a_reel_without_a_saved_edit_cannot_be_opened(stand):
    client, log = stand
    log.jobs[JOB_ID] = done_job(edl=None)
    assert (await client.get(f"/api/jobs/{JOB_ID}/scenes", headers=auth())).status == 409
    log.jobs[JOB_ID] = done_job(status=JobStatus.RUNNING)
    assert (await client.get(f"/api/jobs/{JOB_ID}/scenes", headers=auth())).status == 409


async def test_a_version_whose_source_is_gone_says_so_before_any_editing(stand):
    """Исходник версии лежит у исходной задачи; удалён по сроку — собирать не из чего."""
    client, log = stand
    log.jobs[JOB_ID] = done_job(root_id=uuid.UUID(ROOT_ID), version=2)
    log.jobs[ROOT_ID] = done_job(id=uuid.UUID(ROOT_ID), files_purged_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert (await client.get(f"/api/jobs/{JOB_ID}/scenes", headers=auth())).status == 410
    r = await client.post(f"/api/jobs/{JOB_ID}/edit", json={"edits": {"scenes": {"0": {"text": "а б в"}}}},
                          headers=auth())
    assert r.status == 410 and log.created == []


async def test_building_a_version_creates_a_charged_job_from_the_edited_list(stand):
    client, log = stand
    edits = {"scenes": {"0": {"text": "Эта тачка лям", "size": "l"}, "1": {"cut": [4]}}}
    r = await client.post(f"/api/jobs/{JOB_ID}/edit", json={"edits": edits}, headers=auth())
    assert r.status == 200, await r.text()
    made = log.created[0]
    # Версия ссылается на исходную задачу, своих файлов исходника у неё нет.
    assert str(made["root_id"]) == JOB_ID and made["version"] is None, "номер считает база"
    assert made["source_key"] is None and made["source_duration"] == 5.0
    assert made["charge"] is True and made["cost"] == 4
    assert [w["text"] for w in made["edl"]["words"][:3]] == ["Эта", "тачка", "лям"]
    assert made["edl"]["captions"][0]["size"] == "l"
    assert [cw["word_idx"] for cw in made["edl"]["captions"][1]["words"]] == [3, 5]
    assert made["options"]["cut"] is True
    # В работу версия идёт той же задачей воркера, что и ролик, и за ней следит чат.
    assert [name for name, _ in log.queued] == ["process_job"]
    assert log.said == ["Собираю версию 3…"] and len(log.watched) == 1
    body = await r.json()
    assert body["job"]["version"] == 3 and body["job"]["status"] == "queued"


async def test_a_piece_cut_by_time_goes_into_the_version(stand):
    """«Вырезать кусок» по секундам с миллисекундами (владелец 10.12.2026)."""
    client, log = stand
    r = await client.post(f"/api/jobs/{JOB_ID}/edit", json={"edits": {"trim": [[0.905, 0.985]]}}, headers=auth())
    assert r.status == 200, await r.text()
    kept = [(c["src_in"], c["src_out"]) for c in log.created[0]["edl"]["cuts"] if c["reason"] != "drop_silence"]
    assert (0.905 in [b for _, b in kept]) and (0.985 in [a for a, _ in kept])
    assert log.created[0]["options"]["cut"] is True


async def test_a_too_short_piece_is_refused_with_its_own_message(stand):
    client, log = stand
    r = await client.post(f"/api/jobs/{JOB_ID}/edit", json={"edits": {"trim": [[1.0, 1.01]]}}, headers=auth())
    assert r.status == 400 and log.created == []
    assert "0.04" in (await r.json())["error"]


async def test_a_version_of_a_version_keeps_the_original_root(stand):
    client, log = stand
    log.jobs[JOB_ID] = done_job(root_id=uuid.UUID(ROOT_ID), version=2)
    log.jobs[ROOT_ID] = done_job(id=uuid.UUID(ROOT_ID))
    r = await client.post(f"/api/jobs/{JOB_ID}/edit", json={"edits": {"scenes": {"0": {"position": "top"}}}},
                          headers=auth())
    assert r.status == 200
    assert str(log.created[0]["root_id"]) == ROOT_ID


async def test_a_name_fixed_in_an_earlier_version_reaches_the_chips_of_the_next_one(stand):
    """Кирилл 13.12.2026: в версии исправил «CJ» на «SJ», а плашка осталась «CJ»."""
    from src.core.overlay_models import Overlay, Visuals

    client, log = stand
    original = base_edl()
    original.words[1].text = "CJ"
    original.visuals = Visuals(overlays=[Overlay(kind="chip", word_idx=4, text="МАГАЗИН CJ")])
    version = original.model_copy(deep=True)
    version.words[1].text = "SJ"
    log.jobs[ROOT_ID] = done_job(id=uuid.UUID(ROOT_ID), edl=json.loads(original.model_dump_json()))
    log.jobs[JOB_ID] = done_job(root_id=uuid.UUID(ROOT_ID), version=2, edl=json.loads(version.model_dump_json()))
    r = await client.post(f"/api/jobs/{JOB_ID}/edit", json={"edits": {"scenes": {"2": {"size": "l"}}}},
                          headers=auth())
    assert r.status == 200
    assert log.created[0]["edl"]["visuals"]["overlays"][0]["text"] == "МАГАЗИН SJ"


async def test_changing_only_the_style_is_a_version_too(stand):
    client, log = stand
    r = await client.post(f"/api/jobs/{JOB_ID}/edit", json={"edits": {}, "preset": "bold"}, headers=auth())
    assert r.status == 200
    assert log.created[0]["preset"] == "bold" and log.created[0]["edl"]["preset"] == "bold"


async def test_switching_the_colour_correction_off_is_a_version_too(stand):
    """Кирилл 11.12.2026: цветокоррекцию — «через общие настройки», после сборки."""
    client, log = stand
    r = await client.get(f"/api/jobs/{JOB_ID}/scenes", headers=auth())
    body = await r.json()
    assert body["grade"] is True and body["layouts"] == [] and body["music"] is None
    r = await client.post(f"/api/jobs/{JOB_ID}/edit", json={"edits": {}, "grade": False}, headers=auth())
    assert r.status == 200
    assert log.created[0]["options"]["grade"] is False


async def test_nothing_changed_costs_nothing(stand):
    client, log = stand
    r = await client.post(f"/api/jobs/{JOB_ID}/edit", json={"edits": {"scenes": {}}}, headers=auth())
    assert r.status == 400 and log.created == [] and log.queued == []
    # Неизвестный стиль — не правка.
    r = await client.post(f"/api/jobs/{JOB_ID}/edit", json={"edits": {}, "preset": "нет-такого"}, headers=auth())
    assert r.status == 400 and log.created == []


async def test_bad_edits_are_refused_before_charging(stand):
    client, log = stand
    r = await client.post(f"/api/jobs/{JOB_ID}/edit", json={"edits": {"scenes": {"0": {"cut": [8]}}}},
                          headers=auth())
    assert r.status == 400 and log.created == []


async def test_a_picture_must_be_the_users_own_upload(stand):
    client, log = stand
    foreign = "edit-media/2026/11/27/77/" + "a" * 32 + ".jpg"
    r = await client.post(
        f"/api/jobs/{JOB_ID}/edit",
        json={"edits": {"scenes": {"0": {"media": {"op": "set", "key": foreign}}}}}, headers=auth(),
    )
    assert r.status == 400 and log.created == []
    own = "edit-media/2026/11/27/42/" + "a" * 32 + ".jpg"
    r = await client.post(
        f"/api/jobs/{JOB_ID}/edit",
        json={"edits": {"scenes": {"0": {"media": {"op": "set", "key": own}}}}}, headers=auth(),
    )
    assert r.status == 200
    assert log.created[0]["edl"]["broll"][0]["asset_key"] == own


async def test_no_tokens_no_version(stand):
    client, log = stand
    log.no_balance = True
    r = await client.post(f"/api/jobs/{JOB_ID}/edit", json={"edits": {"scenes": {"0": {"size": "s"}}}},
                          headers=auth())
    assert r.status == 402 and log.queued == [] and log.said == []


async def test_an_uploaded_picture_becomes_a_jpeg_under_the_users_key(stand, monkeypatch):
    import io

    from PIL import Image

    from src.webapp import server as mod

    client, _ = stand
    stored = {}

    async def upload(path, key, **kw):
        stored[key] = open(path, "rb").read()
        return key

    monkeypatch.setattr(mod.storage, "upload", upload)
    buf = io.BytesIO()
    Image.new("RGB", (3000, 1500), (200, 80, 40)).save(buf, "PNG")
    r = await client.post("/api/edit-media", data=buf.getvalue(), headers=auth())
    assert r.status == 200, await r.text()
    body = await r.json()
    assert mod._own_media_key(42, body["key"]) and body["aspect"] == 2.0
    with Image.open(io.BytesIO(stored[body["key"]])) as img:
        assert img.format == "JPEG" and max(img.size) == 1600

    r = await client.post("/api/edit-media", data=b"not a picture", headers=auth())
    assert r.status == 415


# ------------------------------------------------------------------ обложки


async def test_ordering_a_cover_creates_a_charged_cover_job(stand):
    client, log = stand
    r = await client.post("/api/covers", json={"job_id": JOB_ID, "style": "neon", "text": "  Топ 3   ошибки "},
                          headers=auth())
    assert r.status == 200, await r.text()
    made = log.created[0]
    assert made["kind"] == "cover" and str(made["root_id"]) == JOB_ID
    assert made["charge"] is True and made["cost"] == 5
    assert made["options"] == {"cover": {"style": "neon", "text": "Топ 3 ошибки", "photo_key": None}}
    assert [name for name, _ in log.queued] == ["process_job"] and log.said == ["Рисую обложку…"]


async def test_a_cover_of_a_version_takes_the_frame_from_the_original_source(stand):
    """У версии из редактора своих файлов нет: кадр берётся из исходной задачи."""
    client, log = stand
    log.jobs[JOB_ID] = done_job(root_id=uuid.UUID(ROOT_ID), version=2)
    log.jobs[ROOT_ID] = done_job(id=uuid.UUID(ROOT_ID))
    r = await client.post("/api/covers", json={"job_id": JOB_ID, "style": "plate", "text": ""}, headers=auth())
    assert r.status == 200 and str(log.created[0]["root_id"]) == ROOT_ID


async def test_an_unknown_style_falls_back_and_a_long_caption_is_cut(stand):
    from src.pipeline.cover import MAX_TEXT, style_keys

    client, log = stand
    r = await client.post("/api/covers", json={"job_id": JOB_ID, "style": "нет", "text": "я" * 300}, headers=auth())
    assert r.status == 200
    spec = log.created[0]["options"]["cover"]
    assert spec["style"] == style_keys()[0] and len(spec["text"]) == MAX_TEXT


async def test_a_cover_needs_the_source_or_an_own_photo(stand):
    client, log = stand
    log.jobs[JOB_ID] = done_job(files_purged_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    r = await client.post("/api/covers", json={"job_id": JOB_ID, "style": "plate", "text": "а"}, headers=auth())
    assert r.status == 410 and log.created == []
    # Со своим фото исходник не нужен; чужое фото не подставить.
    own = "edit-media/2026/11/27/42/" + "b" * 32 + ".jpg"
    r = await client.post("/api/covers", json={"job_id": JOB_ID, "style": "plate", "text": "а", "photo_key": own},
                          headers=auth())
    assert r.status == 200 and log.created[0]["options"]["cover"]["photo_key"] == own
    foreign = own.replace("/42/", "/77/")
    r = await client.post("/api/covers", json={"job_id": JOB_ID, "style": "plate", "text": "а", "photo_key": foreign},
                          headers=auth())
    assert r.status == 400 and len(log.created) == 1


async def test_a_cover_is_not_made_for_somebody_elses_or_unfinished_reel(stand):
    client, log = stand
    r = await client.post("/api/covers", json={"job_id": JOB_ID, "style": "plate"}, headers=auth(user_id=77))
    assert r.status == 404
    log.jobs[JOB_ID] = done_job(status=JobStatus.RUNNING)
    r = await client.post("/api/covers", json={"job_id": JOB_ID, "style": "plate"}, headers=auth())
    assert r.status == 404 and log.created == []


async def test_bootstrap_lists_the_cover_styles_with_previews(stand):
    from src.pipeline.cover import style_keys
    from src.webapp.server import STATIC

    client, _ = stand
    body = await (await client.get("/api/bootstrap", headers=auth())).json()
    assert [s["key"] for s in body["cover"]["styles"]] == style_keys()
    assert body["cover"]["cost"] == 5 and body["cover"]["max_text"] == 80 and body["edit_cost"] == 4
    for style in body["cover"]["styles"]:
        assert (STATIC / "covers" / f"{style['key']}.jpg").is_file(), style["key"]


def test_a_cover_job_is_shown_as_a_picture_not_a_video():
    from src.webapp.server import _job_view

    cfg = Settings(_env_file=None, bot_token=TOKEN, storage_retention_days=30)
    job = done_job(kind="cover", edl=None, options={"cover": {"style": "neon", "text": "Привет"}},
                   result_key="results/x/cover.jpg")
    view = _job_view(job, live=None, secret=TOKEN, lang="ru", cfg=cfg)
    assert view["kind"] == "cover" and view["editable"] is False
    assert view["video_url"] is None and view["image_url"].startswith(f"/cover/{JOB_ID}.jpg?t=")
    assert view["thumb_url"] and view["cover"] == {"style": "neon", "text": "Привет"}


# ------------------------------------------------------------ найдено ревью 28.11.2026


@pytest.mark.parametrize("path,body", [
    (f"/api/jobs/{JOB_ID}/edit", {"edits": {"scenes": {"0": {"size": "l"}}}}),
    ("/api/covers", {"job_id": JOB_ID, "style": "plate", "text": "а"}),
])
async def test_versions_and_covers_pass_the_same_gate_as_a_new_reel(stand, path, body):
    """Заблокированный, второй ролик в работе, полная очередь — отказ до списания."""
    client, log = stand
    log.blocked = True
    assert (await client.post(path, json=body, headers=auth())).status == 403
    log.blocked, log.active = False, 1
    assert (await client.post(path, json=body, headers=auth())).status == 429
    log.active, log.queue = 0, 10_000
    assert (await client.post(path, json=body, headers=auth())).status == 503
    assert log.created == [] and log.queued == []
    # Владелец не ограничен одним роликом в работе — как и при загрузке.
    log.queue, log.active, log.admin = 0, 3, True
    assert (await client.post(path, json=body, headers=auth())).status == 200


@pytest.mark.parametrize("bad", [
    {"edits": {"scenes": {"0": {"cut": [{}]}}}},
    {"edits": {"scenes": {"0": {"cut": ["1"]}}}},
    {"edits": {"scenes": {"0": {"size": "l"}}}, "accent": ["red"]},
    {"edits": {"scenes": {"0": {"size": "l"}}}, "preset": {"x": 1}},
])
async def test_malformed_edits_are_a_clear_refusal_not_a_crash(stand, bad):
    client, log = stand
    r = await client.post(f"/api/jobs/{JOB_ID}/edit", json=bad, headers=auth())
    assert r.status in (200, 400), await r.text()
    if r.status == 200:
        # Негодный стиль или цвет игнорируются, правка размера — нет.
        assert log.created[0]["preset"] == "glass"


async def test_the_editor_timeline_of_an_uncut_reel_is_the_whole_source(stand):
    """Ролик «без нарезки»: сцены стоят на полном исходнике, и шкала обязана
    быть той же длины, а не суммой резов."""
    from src.core.edl import Cut

    client, log = stand
    edl = base_edl(cuts=[Cut(src_in=0.0, src_out=1.0, reason="keep"), Cut(src_in=1.0, src_out=3.0, reason="drop_silence"),
                         Cut(src_in=3.0, src_out=4.9, reason="keep")])
    log.jobs[JOB_ID] = done_job(options={"cut": False}, edl=json.loads(edl.model_dump_json()), result_duration=2.9)
    body = await (await client.get(f"/api/jobs/{JOB_ID}/scenes", headers=auth())).json()
    assert body["duration"] == pytest.approx(edl.source_duration)
    assert max(s["end"] for s in body["scenes"]) <= body["duration"]


async def test_a_version_whose_original_is_gone_is_not_offered_the_editor(stand, monkeypatch):
    from src.db import repo

    client, log = stand
    version = done_job(id=uuid.UUID("33333333-3333-3333-3333-333333333333"), root_id=uuid.UUID(ROOT_ID), version=2)
    origin = done_job(id=uuid.UUID(ROOT_ID), files_purged_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    log.jobs[ROOT_ID] = origin

    async def user_jobs(user_id, limit=30):
        return [version]

    async def no_user(user_id):
        return None

    async def no_live(ids):
        return {}

    from src.webapp import server as mod

    monkeypatch.setattr(repo, "user_jobs", user_jobs)
    monkeypatch.setattr(repo, "get_user", no_user)
    monkeypatch.setattr(mod, "_live_progress", no_live)
    body = await (await client.get("/api/jobs", headers=auth())).json()
    assert body["jobs"][0]["editable"] is False


async def test_a_reel_without_its_own_captions_opens_with_scenes_over_its_speech(stand):
    """Вшитые субтитры исходника: блоков в листе нет, а редактор был пуст (04.12.2026)."""
    client, log = stand
    bare = base_edl(captions=[], source_captions=True)
    log.jobs[JOB_ID] = done_job(edl=json.loads(bare.model_dump_json()))
    body = await (await client.get(f"/api/jobs/{JOB_ID}/scenes", headers=auth())).json()
    assert [(s["i"], s["hidden"]) for s in body["scenes"]] == [("w0", True), ("w4", True), ("w8", True)]

    edits = {"scenes": {"w0": {"show": True}, "w4": {"cut": [5]}}}
    r = await client.post(f"/api/jobs/{JOB_ID}/edit", json={"edits": edits}, headers=auth())
    assert r.status == 200, await r.text()
    made = log.created[0]["edl"]
    assert [[cw["word_idx"] for cw in b["words"]] for b in made["captions"]] == [[0, 1, 2, 3]]
    assert len(made["cuts"]) == 2


# ------------------------------------------------------------------ ролик по описанию


@pytest.fixture
def wish_model(monkeypatch):
    """Двойник модели: что спросили и что она «ответила». Платных вызовов нет."""
    from src.core.wish import Understood
    from src.pipeline import wish as mod

    seen = SimpleNamespace(calls=[], answer=Understood(switches={"music": True, "broll": False}, preset="glass",
                                                        accent="amber", note="Начни с цены",
                                                        unsupported=["поменять голос"]))

    async def understand(text, **kw):
        seen.calls.append((text, kw))
        return seen.answer

    monkeypatch.setattr(mod, "understand", understand)
    return seen


async def test_a_description_becomes_settings_the_app_can_show(stand, wish_model):
    client, log = stand
    body = {"text": "  без картинок,\n с музыкой, жёлтый текст ", "preset": "spotlight",
            "options": {"broll": True, "wish": "старое пожелание"}}
    r = await client.post("/api/wish", json=body, headers=auth())
    assert r.status == 200, await r.text()
    got = await r.json()
    assert got["options"]["music"] is True and got["options"]["broll"] is False
    assert got["preset"] == "glass" and got["accent"] == "amber" and got["wish"] == "Начни с цены"
    assert got["options"]["wish"] == "Начни с цены"
    assert got["summary"][0] == "стиль субтитров: «Крупные субтитры»" and "без картинок" in got["summary"]
    assert got["unsupported"] == ["поменять голос"]
    text, kw = wish_model.calls[0]
    assert text == "без картинок, с музыкой, жёлтый текст" and kw["preset"] == "spotlight"
    assert kw["current"].wish == "", "прошлое пожелание в новый разбор не идёт"
    # Разбор ничего не создаёт и не списывает.
    assert log.created == [] and log.queued == []


async def test_a_description_is_refused_before_the_model_when_it_cannot_help(stand, wish_model):
    client, log = stand
    for body in ({"text": "   ", "preset": "glass"}, {"preset": "glass"}, {"text": "ярко", "preset": "нет такого"}):
        assert (await client.post("/api/wish", json=body, headers=auth())).status == 400
    log.blocked = True
    assert (await client.post("/api/wish", json={"text": "ярко", "preset": "glass"}, headers=auth())).status == 403
    assert wish_model.calls == []


async def test_the_model_that_did_not_answer_changes_nothing(stand, wish_model):
    client, _ = stand
    wish_model.answer = None
    r = await client.post("/api/wish", json={"text": "ярко", "preset": "glass"}, headers=auth())
    assert r.status == 502 and "вручную" in (await r.json())["error"]


async def test_descriptions_are_limited_per_person_per_hour(stand, wish_model):
    from src.webapp.server import WISH_PER_HOUR

    client, _ = stand
    body = {"text": "ярко", "preset": "glass"}
    for _ in range(WISH_PER_HOUR):
        assert (await client.post("/api/wish", json=body, headers=auth())).status == 200
    assert (await client.post("/api/wish", json=body, headers=auth())).status == 429
    assert len(wish_model.calls) == WISH_PER_HOUR
    # Счёт у каждого свой.
    assert (await client.post("/api/wish", json=body, headers=auth(7))).status == 200


def test_the_strip_grid_keeps_the_sprite_small_and_covers_the_reel():
    from src.webapp.server import STRIP_COLS, STRIP_MAX, strip_grid

    assert strip_grid(30.0) == (0.5, STRIP_COLS, 60)
    step, cols, count = strip_grid(600.0)
    assert count <= STRIP_MAX and step * count >= 600.0 and cols == STRIP_COLS
    assert strip_grid(1.2) == (0.5, 3, 3)


async def test_six_photos_upload_preview_and_edit_with_ownership(stand, monkeypatch):
    import base64
    import io
    from pathlib import Path
    from PIL import Image
    from src.webapp import server as mod

    client, log = stand
    stored = {}

    async def upload(path, key, **kw):
        stored[key] = Path(path).read_bytes()
        return key

    async def download(key, path):
        Path(path).write_bytes(stored[key])

    monkeypatch.setattr(mod.storage, "upload", upload)
    monkeypatch.setattr(mod.storage, "download", download)
    keys = []
    for i in range(6):
        buf = io.BytesIO()
        Image.new("RGB", (300, 150), (i * 30, 80, 40)).save(buf, "PNG")
        r = await client.post("/api/edit-media", data=buf.getvalue(), headers=auth())
        assert r.status == 200
        body = await r.json()
        keys.append(body["key"])
        with Image.open(io.BytesIO(base64.b64decode(body["thumb"].split(",", 1)[1]))) as image:
            assert max(image.size) == 128

    r = await client.get("/api/edit-media", params={"key": keys[0]}, headers=auth())
    assert r.status == 200 and (await r.json())["thumb"].startswith("data:image/jpeg;base64,")
    r = await client.get("/api/edit-media", params={"key": keys[0]}, headers=auth(77))
    assert r.status == 404

    foreign = "edit-media/2026/11/27/77/" + "a" * 32 + ".jpg"
    r = await client.post(
        f"/api/jobs/{JOB_ID}/edit",
        json={"edits": {"scenes": {"0": {"media": {"op": "set", "keys": keys[:-1] + [foreign]}}}}}, headers=auth(),
    )
    assert r.status == 400 and log.created == []
    r = await client.post(
        f"/api/jobs/{JOB_ID}/edit",
        json={"edits": {"scenes": {"0": {"media": {"op": "set", "keys": keys[::-1]}}}}}, headers=auth(),
    )
    assert r.status == 200
    broll = log.created[0]["edl"]["broll"][0]
    assert [broll["asset_key"], *[p["asset_key"] for p in broll["extra_photos"]]] == keys[::-1]


@pytest.mark.parametrize("source,format,photo", [
    ("graphic", "landscape", None),
    ("photo", "square", "edit-media/2026/11/27/42/" + "a" * 32 + ".jpg"),
])
async def test_standalone_banner_orders_without_a_reel(stand, source, format, photo):
    client, log = stand
    log.jobs.clear()
    r = await client.post("/api/covers", json={"source": source, "format": format,
                          "text": "Новый выпуск", "photo_key": photo}, headers=auth())
    assert r.status == 200
    made = log.created[0]
    assert made["kind"] == "cover" and made["root_id"] is None
    assert made["cost"] == 5 and made["charge"]
    assert made["options"]["cover"]["source"] == source
    assert made["options"]["cover"]["format"] == format
    assert len(log.queued) == 1


@pytest.mark.parametrize("body", [
    {"source": "graphic", "format": "9000x9000", "text": "Hello"},
    {"source": "graphic", "format": "square", "text": "  "},
    {"source": "photo", "format": "square"},
    {"source": "photo", "format": "square", "photo_key": "edit-media/2026/11/27/77/" + "a" * 32 + ".jpg"},
])
async def test_invalid_standalone_banner_does_not_charge(stand, body):
    client, log = stand
    r = await client.post("/api/covers", json=body, headers=auth())
    assert r.status == 400 and not log.created and not log.queued

async def test_editor_link_and_auto_music_keep_absolute_volume(stand, tmp_path, monkeypatch):
    from src.core.proc import affmpeg
    from src.pipeline import reel_audio
    from src.storage.s3 import LocalStorage
    from src.webapp import server
    client, log = stand
    local = LocalStorage(Settings(_env_file=None, storage_dir=tmp_path / "storage"))
    monkeypatch.setattr(server, "storage", local)
    src = tmp_path / "synthetic.wav"
    await affmpeg(["-f", "lavfi", "-i", "sine=frequency=660:duration=1", str(src)], timeout=15)
    calls = []

    async def fetch(url, folder, *, authorized_only):
        assert authorized_only
        calls.append(url)
        path = folder / "track.bin"
        path.write_bytes(src.read_bytes())
        return reel_audio.ReelTrack(path, 1.0)

    monkeypatch.setattr(reel_audio, "fetch_file_audio", fetch)
    route = f"/api/jobs/{JOB_ID}"
    body = {"url": "https://cdn.example.com/own.wav", "rights_confirmed": True}
    assert (await client.post(route + "/music-link", headers=auth(77), json=body)).status == 404
    assert calls == []
    r = await client.post(route + "/music-link", headers=auth(), json=body)
    assert r.status == 200, await r.text()
    track = await r.json()
    r = await client.post(route + "/edit", headers=auth(),
        json={"edits": {"music_upload": track["id"], "music_volume": 37}})
    assert r.status == 200, await r.text()
    made = log.jobs[(await r.json())["job"]["id"]]
    assert made.edl["music"]["volume"] == 37 and await local.exists(made.music_key)
    made.status = JobStatus.DONE
    data = await (await client.get(f"/api/jobs/{made.id}/scenes", headers=auth())).json()
    assert data["music"]["volume"] == 37 and data["music_auto"]
    r = await client.post(f"/api/jobs/{made.id}/edit", headers=auth(),
        json={"edits": {"music_auto": True, "music_volume": 50}})
    assert r.status == 200, await r.text()
    assert log.created[-1]["edl"]["music"]["source"] == "asset"
    assert log.created[-1]["edl"]["music"]["volume"] == 50
