"""Trial entitlement, immutable master, and every external delivery path."""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from src.core.config import Settings
from src.core.proc import affmpeg
from src.db import repo
from src.pipeline import trial_preview
from src.storage.s3 import LocalStorage, Storage
from src.webapp import server

TOKEN = "123456:TEST-token"


async def test_entitlement_requires_actual_top_up_not_trial_or_grant(db):
    from src.db import admin

    user = await repo.upsert_user(8123, first_name="Trial", language_code="en")
    assert not await repo.clean_export_unlocked(user.id)
    await admin.grant_tokens(user.id, 23, actor_id=0, request_id="trial-test-grant")
    assert not await repo.clean_export_unlocked(user.id)
    assert await repo.credit_payment(user.id, charge_id="test-first-paid-star",
                                     stars=1, tokens=1, payload="test")
    assert await repo.clean_export_unlocked(user.id)


async def test_first_sbp_top_up_unlocks_at_any_positive_amount(db):
    user = await repo.upsert_user(8124, first_name="Trial", language_code="ru")
    assert not await repo.clean_export_unlocked(user.id)
    assert await repo.credit_payment(user.id, charge_id="wata:trial-test",
                                     stars=0, tokens=1, payload="test", rub=1)
    assert await repo.clean_export_unlocked(user.id)


async def test_signed_video_route_enforces_entitlement_even_with_forged_variant(tmp_path, monkeypatch):
    jid = uuid4()
    job = SimpleNamespace(id=jid, user_id=8123, result_key="results/test/result.mp4",
                          files_purged_at=None, kind="video")
    unlocked = False
    master = b"original clean master"
    cfg = Settings(_env_file=None, bot_token=TOKEN, work_dir=tmp_path / "work", storage_dir=tmp_path / "storage")
    local = LocalStorage(cfg)
    clean_file = cfg.storage_dir / job.result_key
    clean_file.parent.mkdir(parents=True)
    clean_file.write_bytes(master)
    preview = tmp_path / "trial.mp4"
    preview.write_bytes(b"watermarked rendition")

    async def entitlement(uid):
        assert uid == job.user_id
        return unlocked

    async def get_job(job_id):
        return job if str(job_id) == str(jid) else None

    async def ensure_preview(key, cfg):
        assert key == job.result_key
        return preview

    async def unexpected_copy(*args, **kwargs):
        raise AssertionError("playback must not download the local master")

    monkeypatch.setattr(repo, "get_job", get_job)
    monkeypatch.setattr(repo, "clean_export_unlocked", entitlement)
    monkeypatch.setattr(trial_preview, "ensure_preview", ensure_preview)
    monkeypatch.setattr(local, "download", unexpected_copy)
    monkeypatch.setattr(server, "storage", local)
    app = server.create_app(bot=None, cfg=cfg)
    async with TestClient(TestServer(app)) as client:
        token = server.media_token(str(jid), TOKEN)
        url = f"/media/{jid}.mp4?t={token}"
        for suffix in ("", "&v=clean&dl=1", "&v=trial"):
            response = await client.get(url + suffix)
            assert response.status == 200
            assert await response.read() == b"watermarked rendition"
        assert (await client.get(f"/media/{jid}.mp4?t=invalid")).status == 403
        unlocked = True
        response = await client.get(url + "&v=clean&dl=1")
        assert await response.read() == master
        assert "trial" not in response.headers["Content-Disposition"]
        response = await client.get(url, headers={"Range": "bytes=2-6"})
        assert response.status == 206
        assert response.headers["Content-Range"] == f"bytes 2-6/{len(master)}"
        assert await response.read() == master[2:7]
        response = await client.head(url)
        assert response.status == 200 and response.content_length == len(master)
        assert not (cfg.work_dir / "media-cache").exists()
        assert await (await client.get(url + "&v=trial")).read() == b"watermarked rendition"
        job.files_purged_at = object()
        assert (await client.get(url)).status == 404


async def test_paid_s3_video_streams_range_without_a_disk_copy(tmp_path, monkeypatch):
    jid = uuid4()
    job = SimpleNamespace(id=jid, user_id=8123, result_key="results/test/result + ready.mp4",
                          files_purged_at=None, kind="video")
    methods = []
    master = b"original clean master"

    async def get_job(job_id):
        assert job_id == str(jid)
        return job

    async def entitlement(uid):
        assert uid == job.user_id
        return True

    async def upstream_object(request):
        methods.append(request.method)
        assert request.rel_url.raw_path.endswith("/results/test/result%20%2B%20ready.mp4")
        assert request.query["X-Amz-Algorithm"] == "AWS4-HMAC-SHA256"
        assert "X-Amz-Signature" in request.query
        assert "Authorization" not in request.headers
        if request.method == "HEAD":
            return web.Response(body=master)
        if request.headers.get("Range") == "bytes=2-6":
            return web.Response(status=206, body=master[2:7],
                                headers={"Content-Range": f"bytes 2-6/{len(master)}"})
        return web.Response(status=416, headers={"Content-Range": f"bytes */{len(master)}"})

    upstream = web.Application()
    upstream.router.add_get("/{bucket}/results/test/{name}", upstream_object)
    async with TestServer(upstream) as objects:
        cfg = Settings(_env_file=None, bot_token=TOKEN, work_dir=tmp_path,
                       s3_endpoint=str(objects.make_url("/")), s3_bucket="cliply-test",
                       s3_access_key="synthetic", s3_secret_key="synthetic-test-only")
        monkeypatch.setattr(repo, "get_job", get_job)
        monkeypatch.setattr(repo, "clean_export_unlocked", entitlement)
        monkeypatch.setattr(server, "storage", Storage(cfg))
        async with TestClient(TestServer(server.create_app(bot=None, cfg=cfg))) as client:
            url = f"/media/{jid}.mp4?t={server.media_token(str(jid), TOKEN)}&dl=1"
            response = await client.get(url, headers={"Range": "bytes=2-6"})
            assert response.status == 206 and await response.read() == master[2:7]
            assert response.headers["Content-Range"] == f"bytes 2-6/{len(master)}"
            assert response.headers["Cache-Control"] == "private, no-store"
            assert response.headers["Content-Disposition"].startswith("attachment;")
            assert "Location" not in response.headers
            response = await client.head(url)
            assert response.status == 200 and response.content_length == len(master)
            response = await client.get(url, headers={"Range": "bytes=99-"})
            assert response.status == 416
            assert response.headers["Content-Range"] == f"bytes */{len(master)}"
    assert methods == ["GET", "HEAD", "GET"]
    assert not (tmp_path / "media-cache").exists()


async def test_bot_delivery_checks_paid_entitlement_and_never_falls_back_to_master(tmp_path, monkeypatch):
    from src.bot.handlers import video

    job = SimpleNamespace(id=uuid4(), user_id=8123, result_key="results/x.mp4")
    target = tmp_path / "delivery.mp4"
    preview = tmp_path / "trial.mp4"
    preview.write_bytes(b"watermarked")
    paid = False

    async def entitlement(uid):
        return paid

    async def ensure_preview(key, cfg):
        return preview

    async def clean(key, dst):
        dst.write_bytes(b"master")
        return False

    monkeypatch.setattr(repo, "clean_export_unlocked", entitlement)
    monkeypatch.setattr(trial_preview, "ensure_preview", ensure_preview)
    monkeypatch.setattr(video, "_fetch_for_chat", clean)
    assert await video._fetch_delivery(job, job.result_key, target) == (False, True)
    assert target.read_bytes() == b"watermarked"
    paid = True
    assert await video._fetch_delivery(job, job.result_key, target) == (False, False)
    assert target.read_bytes() == b"master"


@pytest.mark.parametrize(("width", "height", "background"), [
    (360, 640, "black"),
    (640, 360, "black"),
    (360, 360, "black"),
    (640, 360, "white"),
])
async def test_real_ffmpeg_burns_visible_grid_and_keeps_master(tmp_path, width, height, background):
    master = tmp_path / "master.mp4"
    trial = tmp_path / "trial.mp4"
    frame = tmp_path / "trial.png"
    await affmpeg(["-f", "lavfi", "-i", f"color=c={background}:s={width}x{height}:r=24:d=1",
                  "-c:v", "libx264", "-pix_fmt", "yuv420p", str(master)], timeout=60)
    before = hashlib.sha256(master.read_bytes()).digest()
    cfg = Settings(_env_file=None, work_dir=tmp_path)
    await trial_preview.make_preview(master, trial, cfg.fonts_dir)
    assert hashlib.sha256(master.read_bytes()).digest() == before
    await affmpeg(["-ss", "0.5", "-i", str(trial), "-frames:v", "1", str(frame)], timeout=60)
    with Image.open(frame) as image:
        assert image.size == (width, height)
        gray = image.convert("L")
        # Every third of the frame, including its center and four corners,
        # must contain both a legible mark and mostly-undisturbed footage.
        for row in range(3):
            for col in range(3):
                region = gray.crop((col * width // 3, row * height // 3,
                                    (col + 1) * width // 3, (row + 1) * height // 3))
                histogram = region.histogram()
                changed = sum(histogram[75:]) if background == "black" else sum(histogram[:215])
                assert 30 < changed < region.width * region.height // 4, (row, col, changed)


def test_trial_grid_invalidates_corner_label_cache(tmp_path):
    key = "results/example/result.mp4"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    assert trial_preview.cache_path(key, tmp_path) == tmp_path / "media-cache" / f"trial-v2-{digest}.mp4"
