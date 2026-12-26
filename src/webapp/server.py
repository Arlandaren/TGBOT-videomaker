"""HTTP-сторона Mini App: статика и JSON API. Живёт в процессе бота.

Почему в процессе бота, а не отдельным сервисом: приложению нужен тот же `Bot` —
выставить счёт на звёзды, написать пользователю статус, отдать ролик в чат, — и
те же наблюдатели прогресса, что у загрузки из чата. Второй процесс держал бы
второе соединение с Telegram ради того, что здесь уже есть.

Кто пришёл, решает только подпись `initData` (заголовок `Authorization: tma …`).
Ни одному полю из тела запроса про пользователя сервер не верит.

Загрузка идёт кусками. Бесплатный туннель Cloudflare режет тело запроса на
100 МБ, а трёхминутное видео с телефона бывает больше; заодно оборванную на
мобильной сети загрузку можно продолжить с того байта, на котором она встала.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import gzip
import hashlib
import hmac
import io
import json
import math
import os
import logging
import re
import shutil
import tempfile
import time
import uuid
import weakref
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from html import escape as html_escape
from mimetypes import guess_type
from pathlib import Path
from typing import Any

from aiogram import Bot
from aiogram.types import LabeledPrice
from aiohttp import ClientError, ClientSession, ClientTimeout, web
from botocore.exceptions import BotoCoreError, ClientError as S3ClientError
from yarl import URL

from src.core.video_limits import LONG_VIDEO_SECONDS, LONG_VIDEO_MAX_MB, long_video_error, long_space_ok
from src.core import erasure_gate
from src.core.config import CLAIMED_PREFIX, EDIT_MUSIC_PREFIX, MUSIC_PREFIX, UPLOAD_PREFIX, Settings, STARTER_TOKENS, starter_package
from src.core import looks
from src.core.geometry import load_metrics, metrics_for, space_width
from src.core.i18n import LANGS, error_text, lang_of, stage_title, t, tokens_text
from src.core.options import ACCENTS, FONTS, JobOptions, available_switches, theme_label
from src.core.preset import available, load_preset
from src.core.ui_font import unicode_range
from src.core.referral import code_of
from src.db import audit, repo
from src.db.models import Job, JobStatus
from src.payments import wata as wata_mod
from src.pipeline.music import Track, load_catalog, music_spec
from src.pipeline import trial_preview
from src.storage.s3 import SOURCES, LocalStorage, RemoteStorage, storage
from src.webapp.auth import AuthError, WebAppUser, validate_init_data
from src.worker.submission import SubmissionError, VideoSources, enqueue_processing, submit_video

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
_UPLOAD_ID = re.compile(r"^[0-9a-f]{32}$")

BOT_KEY = web.AppKey("bot", Bot)
CFG_KEY = web.AppKey("cfg", Settings)
USER_KEY = web.RequestKey("webapp_user", WebAppUser)
LANG_KEY = web.RequestKey("webapp_lang", str)
ACTIVITY_KEY = web.RequestKey("activity_metadata", dict)


# ------------------------------------------------------------------ вспомогательное


def _json_error(status: int, message: str, **extra: Any) -> web.Response:
    return web.json_response({"error": message, **extra}, status=status)


async def _lang(request: web.Request) -> str:
    """Язык интерфейса пользователя. Читается из БД один раз на запрос и только когда нужен."""
    if LANG_KEY in request:
        return request[LANG_KEY]
    u: WebAppUser = request[USER_KEY]
    try:
        db_user = await repo.get_user(u.id)
    except Exception:  # noqa: BLE001 — нет базы: язык по клиенту Telegram
        db_user = None
    lang = lang_of(db_user) if db_user else lang_of(u)
    request[LANG_KEY] = lang
    return lang


async def _fail(request: web.Request, status: int, key: str, *, extra: dict[str, Any] | None = None,
                **params: Any) -> web.Response:
    # Каждый отказ — в журнал. 09.12.2026 приём файла с iPhone встал на 64 МБ из
    # 87, и по журналу нельзя было сказать, отказывал ли ему сервер или куски
    # просто перестали приходить: отказы не писались никуда.
    user = request.get(USER_KEY)
    request.setdefault(ACTIVITY_KEY, {})["error_code"] = key
    log.info("api: %s %s → %d %s (пользователь %s)", request.method, request.path, status, key,
             getattr(user, "id", "?"))
    return _json_error(status, t(key, await _lang(request), **params), **(extra or {}))


def media_token(job_id: str, secret: str, *, ttl_s: int = 6 * 3600, now: float | None = None) -> str:
    """Подписанная ссылка на ролик для тега <video>.

    Браузер грузит видео сам и заголовок авторизации к нему не приложит, поэтому
    право посмотреть ролик едет в адресе: id задачи, срок и подпись ключом бота.
    """
    exp = int((time.time() if now is None else now) + ttl_s)
    return f"{exp}.{_media_sig(job_id, exp, secret)}"


def _media_sig(job_id: str, exp: int, secret: str) -> str:
    # Ключ выводится из токена, а не равен ему: подпись ссылки — не то место,
    # где сырой токен бота должен работать ключом.
    key = hashlib.sha256(b"reelbot-media:" + secret.encode()).digest()
    return hmac.new(key, f"{job_id}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def check_media_token(job_id: str, token: str, secret: str, *, now: float | None = None) -> bool:
    try:
        exp_s, sig = token.split(".", 1)
        exp = int(exp_s)
    except ValueError:
        return False
    if exp < (time.time() if now is None else now):
        return False
    return hmac.compare_digest(_media_sig(job_id, exp, secret), sig)


def _upload_dir(cfg: Settings, upload_id: str) -> Path:
    # Папка лежит прямо в work_dir: её подберёт почасовая уборка старых папок,
    # если пользователь закрыл приложение посреди загрузки.
    return Path(cfg.work_dir) / f"{UPLOAD_PREFIX}{upload_id}"


# Сколько незавершённых приёмов разрешено одному пользователю. Приём занимает
# диск до самого конца загрузки, а брошенную папку убирает только уборщик.
# При разрешённом гигабайте на файл десяток брошенных приёмов съедает весь
# свободный диск сервера — вместе с местом под Postgres, который там же.
# Два — чтобы повтор на оборванной мобильной сети не упирался в отказ.
# Четыре, а не два: ролик «Два видео» — это два приёма разом, и один
# брошенный приём (закрыли приложение на середине) иначе запирал бы режим до
# истечения заявки.
# Шесть: ролик из нескольких видео — до пяти приёмов разом (`join.MAX_CLIPS`),
# и один брошенный сверху. Место при этом держит не счёт, а учёт обещанных
# байт (`_promised_bytes`).
MAX_OPEN_UPLOADS = 6
# Запас свободного места, который приёму не отдаётся ни при каких условиях:
# под базу, журналы и рабочие папки самого монтажа.
DISK_RESERVE_MB = 500
# Сколько живёт заявка на место без единого нового куска. Заявка держит место
# за собой (иначе учёт обещанного ничего не стоит), а объявить гигабайт и
# ничего не прислать стоит одного запроса: пяти аккаунтов хватило бы, чтобы
# закрыть загрузку всем до прихода уборщика. Срок продлевает каждый кусок,
# поэтому живой загрузке он не мешает. Три четверти часа, а не четверть:
# свёрнутое приложение ставит загрузку на паузу и продолжает её по возвращении
# (`uploadOne` в app.js) — заявка обязана пережить такую паузу.
UPLOAD_LEASE = 45 * 60


def _claim_upload(folder: Path) -> Path | None:
    """Забирает приём себе под сборку. None — его уже забрал кто-то другой.

    Переименование атомарно, и это здесь главное. Два «Готово» разом (двойной
    тап, повтор по тайм-ауту) иначе создали бы две задачи за один файл — то
    есть списали бы два ролика. Выигрывает ровно один вызов `rename`.

    Заодно папка уходит из-под уборки приёмов: дальше идут ffprobe и заливка в
    хранилище, новых кусков не будет, и срок заявки на большом файле мог бы
    истечь прямо посреди сборки.
    """
    claimed = folder.with_name(f"{CLAIMED_PREFIX}{folder.name[len(UPLOAD_PREFIX):]}")
    try:
        folder.rename(claimed)
    except OSError:
        return None
    return claimed


def _sweep_stale_uploads(cfg: Settings) -> list[tuple[Path, dict[str, Any]]]:
    """Сносит заявки с истёкшим сроком и отдаёт живые, старые первыми.

    Снос здесь, а не только в уборщике: просроченная заявка иначе держала бы и
    место, и квоту своего хозяина — то есть пользователь, у которого
    приложение закрылось посреди загрузки, не смог бы начать заново.
    """
    root = Path(cfg.work_dir)
    alive: list[tuple[Path, dict[str, Any]]] = []
    stale_before = time.time() - UPLOAD_LEASE
    for folder in root.glob(f"{UPLOAD_PREFIX}*") if root.exists() else []:
        try:
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
            data = folder / "data"
            # Срок считается по файлу данных: его трогает каждый кусок.
            touched = (data if data.exists() else folder).stat().st_mtime
        except (OSError, ValueError):
            continue  # папка недописана или уже убрана — не наше дело
        if not isinstance(meta, dict):
            continue
        if touched < stale_before:
            shutil.rmtree(folder, ignore_errors=True)
            continue
        alive.append((folder, meta))
    return sorted(alive, key=lambda pair: pair[0].stat().st_mtime)


def _renew_finished_uploads(cfg: Settings, user_id: int, current: Path) -> None:
    """Продлевает срок догруженных приёмов пользователя, пока идёт его другой.

    Ролик «Два видео» — два приёма подряд: нижнее догружено, а верхнее ещё
    идёт, и «Готово» придёт только после него. Срок заявки считается по
    последнему куску, так что большое верхнее на мобильной сети пережило бы
    нижнее, и пользователь получил бы 404, залив оба файла. Продлеваются только
    ДОГРУЖЕННЫЕ и только пока у хозяина есть живая загрузка: брошенный файл
    по-прежнему уходит по сроку.
    """
    root = Path(cfg.work_dir)
    now = time.time()
    for folder in root.glob(f"{UPLOAD_PREFIX}*") if root.exists() else []:
        if folder == current:
            continue
        try:
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
            data = folder / "data"
            if meta.get("user_id") == user_id and data.stat().st_size == meta.get("size"):
                os.utime(data, (now, now))
        except (OSError, ValueError, AttributeError):
            continue  # папку убрали или забрали под сборку — не наше дело


# ------------------------------------------------------------ музыка из рилса

# Сколько ссылок в минуту проверяет один человек. Каждая проверка — поход
# сервера в Instagram: без предела один аккаунт гонял бы его с нашего IP, пока
# Instagram не закроет нам выгрузку для всех. Счёт в памяти: приложение — один
# процесс (служба reelbot-bot).
MUSIC_CHECKS_PER_MINUTE = 6
# Сколько скачиваний идёт разом на весь сервер. Каждое — процесс yt-dlp.
MAX_PARALLEL_FETCHES = 2
MUSIC_CHECKS_KEY = web.AppKey("music_checks", dict)
_fetch_gate = asyncio.Semaphore(MAX_PARALLEL_FETCHES)
_MUSIC_STATUS = {"bad_link": 400, "no_audio": 422, "unavailable": 422,
                 "instagram_down": 503, "too_big": 413, "unsupported": 422, "not_media": 422}


def _music_dir(cfg: Settings, music_id: str) -> Path:
    return Path(cfg.work_dir) / f"{MUSIC_PREFIX}{music_id}"


def _allow_music_check(checks: dict[int, list[float]], user_id: int) -> bool:
    now = time.time()
    recent = [t0 for t0 in checks.get(user_id, []) if now - t0 < 60]
    allowed = len(recent) < MUSIC_CHECKS_PER_MINUTE
    if allowed:
        recent.append(now)
    checks[user_id] = recent
    return allowed


def _own_music(cfg: Settings, user_id: int, music_id: Any) -> Path | None:
    """Файл трека этого пользователя или None — чужой, неизвестный, убранный."""
    if not isinstance(music_id, str) or not _UPLOAD_ID.match(music_id):
        return None
    folder = _music_dir(cfg, music_id)
    try:
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("user_id") != user_id:
        return None
    return next(iter(sorted(folder.glob("track.*"))), None)


def _drop_older_tracks(cfg: Settings, user_id: int, *, keep: Path, started: float) -> None:
    """У человека живёт один трек — последний проверенный.

    Шесть проверок в минуту по 25 МБ, пока уборщик не пришёл через два часа, —
    это гигабайты треков одного человека. Прежние ему уже не нужны: в `finish`
    уходит только последний `music_id`.

    «Последний» — по моменту, когда человек вставил ссылку, а не когда звук
    скачался: медленная проверка прежней ссылки, закончив позже, не имеет права
    снести свежий трек, который приложение уже показало «готов».
    """
    root = Path(cfg.work_dir)
    for folder in root.glob(f"{MUSIC_PREFIX}*"):
        if folder == keep:
            continue
        try:
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # недописанная папка соседней проверки — не трогаем
        if not isinstance(meta, dict) or meta.get("user_id") != user_id:
            continue
        if float(meta.get("started") or 0) < started:
            shutil.rmtree(folder, ignore_errors=True)


async def _music_preflight(request: web.Request, user_id: int):
    """Общий предел проверок, места и включённой обработки звука."""
    from src.pipeline.reel_audio import REEL_MAX_BYTES

    cfg = request.app[CFG_KEY]
    if not cfg.audio_post_enabled:
        return await _fail(request, 409, "api.edit_music_unavailable")
    if not _allow_music_check(request.app[MUSIC_CHECKS_KEY], user_id):
        return await _fail(request, 429, "music.too_many")
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(cfg.work_dir).free < DISK_RESERVE_MB * 1024 * 1024 + 2 * REEL_MAX_BYTES:
        return await _fail(request, 507, "api.no_space")
    return None


async def _authorized_link(request: web.Request):
    from src.pipeline import reel_audio

    try:
        body = await request.json()
    except ValueError:
        body = {}
    raw = str(body.get("url") or "")[:2000] if isinstance(body, dict) else ""
    parsed = reel_audio.parse_link(raw)
    if parsed is None:
        return await _fail(request, 400, "music.bad_link")
    link = reel_audio.authorized_file_link(raw)
    if link is None:
        return await _fail(request, 422, "music.unsupported")
    if body.get("rights_confirmed") is not True:
        return await _fail(request, 400, "music.rights_required")
    return link


async def _normalize_music(cfg: Settings, raw: Path, audio: Path) -> float | None:
    """Безопасно извлекает обычную AAC-дорожку для плеера и сведения."""
    from src.core.proc import ProcError, affmpeg
    from src.pipeline.audio_post import _audio_duration
    from src.pipeline.reel_audio import ALLOWED_FORMATS, REEL_MAX_BYTES

    try:
        await affmpeg([
            "-protocol_whitelist", "file", "-format_whitelist", ",".join(sorted(ALLOWED_FORMATS)),
            "-i", str(raw), "-map", "0:a:0", "-map_metadata", "-1", "-map_chapters", "-1",
            "-t", str(cfg.max_video_seconds), "-ac", "2", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", str(audio),
        ], timeout=45)
        if audio.stat().st_size <= REEL_MAX_BYTES:
            return await asyncio.to_thread(_audio_duration, audio)
    except (ProcError, TimeoutError, OSError):
        return None
    return None


async def _read_audio_upload(request: web.Request, raw: Path) -> web.Response | None:
    from src.pipeline.reel_audio import REEL_MAX_BYTES

    if request.content_length is not None and request.content_length > REEL_MAX_BYTES:
        return await _fail(request, 413, "api.edit_music_too_big")
    size = 0
    with raw.open("wb") as dst:
        async for chunk in request.content.iter_chunked(64 * 1024):
            size += len(chunk)
            if size > REEL_MAX_BYTES:
                return await _fail(request, 413, "api.edit_music_too_big")
            dst.write(chunk)
    return None


async def _initial_music(request: web.Request, *, from_link: bool) -> web.Response:
    from src.pipeline import reel_audio

    cfg = request.app[CFG_KEY]
    user_id = request[USER_KEY].id
    user = await _db_user(request)
    if user.is_blocked:
        return await _fail(request, 403, "api.blocked")
    link = await _authorized_link(request) if from_link else None
    if isinstance(link, web.Response):
        return link
    if not from_link and request.content_length is not None and request.content_length > reel_audio.REEL_MAX_BYTES:
        return await _fail(request, 413, "api.edit_music_too_big")
    denied = await _music_preflight(request, user_id)
    if denied is not None:
        return denied
    music_id = uuid.uuid4().hex
    folder = _music_dir(cfg, music_id)
    started = time.time()
    audio = folder / "track.m4a"
    raw = folder / "input.bin"
    success = False
    try:
        folder.mkdir()
        if from_link:
            async with _fetch_gate:
                track = await reel_audio.fetch_file_audio(link.url, folder, authorized_only=True)
                # Downloader сохраняет track.bin; для работы и браузера нужен AAC.
                raw = track.path
                if raw == audio:
                    raw = raw.rename(folder / "input.bin")
                duration = await _normalize_music(cfg, raw, audio)
        else:
            too_large = await _read_audio_upload(request, raw)
            if too_large is not None:
                return too_large
            async with _fetch_gate:
                duration = await _normalize_music(cfg, raw, audio)
        if duration is None:
            return await _fail(request, 415, "api.edit_music_bad_file")
        raw.unlink(missing_ok=True)
        (folder / "meta.json").write_text(
            json.dumps({"user_id": user_id, "duration": duration, "started": started}), encoding="utf-8",
        )
        _drop_older_tracks(cfg, user_id, keep=folder, started=started)
        success = True
    except reel_audio.ReelAudioError as exc:
        return await _fail(request, _MUSIC_STATUS.get(exc.code, 503), f"music.{exc.code}")
    finally:
        if not success:
            shutil.rmtree(folder, ignore_errors=True)
    token = media_token(f"music-input:{music_id}", cfg.bot_token)
    return web.json_response({"music_id": music_id, "duration": duration,
                              "url": f"/music-input/{music_id}.m4a?t={token}"})


async def music_check(request: web.Request) -> web.Response:
    return await _initial_music(request, from_link=True)


async def music_upload(request: web.Request) -> web.Response:
    return await _initial_music(request, from_link=False)


async def initial_music_preview(request: web.Request) -> web.StreamResponse:
    cfg = request.app[CFG_KEY]
    music_id = request.match_info["music_id"]
    if not _UPLOAD_ID.fullmatch(music_id) or not check_media_token(
        f"music-input:{music_id}", request.query.get("t", ""), cfg.bot_token,
    ):
        raise web.HTTPForbidden()
    path = _music_dir(cfg, music_id) / "track.m4a"
    if not path.is_file():
        raise web.HTTPNotFound()
    return _private_music_file(path)


def _max_clips() -> int:
    from src.pipeline.join import MAX_CLIPS  # отложенно, как и остальной пайплайн

    return MAX_CLIPS


def _promised_bytes(open_uploads: list[tuple[Path, dict[str, Any]]]) -> int:
    """Сколько байт уже обещано приёмам, но ещё не легло на диск.

    Без этого счёта проверка места бессмысленна: байты незавершённого приёма на
    диске не лежат, и `disk_usage` показывает их место свободным. Лимит на
    пользователя тут не помогает — десять человек по два приёма обещают
    двадцать гигабайт на диске, где их нет.
    """
    promised = 0
    for folder, meta in open_uploads:
        try:
            have = (folder / "data").stat().st_size
        except OSError:
            have = 0
        promised += max(0, int(meta.get("size") or 0) - have)
    return promised


def _job_view(
    job: Job, *, live: dict[str, Any] | None, secret: str, lang: str, cfg: Settings, source_gone: bool = False,
    clean_unlocked: bool = False,
) -> dict[str, Any]:
    from src.pipeline.job import STAGE_KEYS_BY_TITLE

    progress = job.progress
    status = job.status.value if isinstance(job.status, JobStatus) else str(job.status)
    stage_key = STAGE_KEYS_BY_TITLE.get(job.stage or "")
    if live and status in (JobStatus.QUEUED.value, JobStatus.RUNNING.value):
        stage_key = live.get("stage_key") or STAGE_KEYS_BY_TITLE.get(live.get("stage") or "") or stage_key
        progress = float(live.get("progress") or progress or 0.0)
    stage = stage_title(stage_key, lang)
    if stage is None and status == JobStatus.QUEUED.value:
        stage = t("stage.queued", lang)
    error = None
    if status == JobStatus.FAILED.value:
        # Пользователю — фраза по коду на его языке, а не русский текст из `jobs.error`.
        error = error_text(job.error_code, lang, min_s=cfg.min_video_seconds, max_m=cfg.max_video_minutes)
    view: dict[str, Any] = {
        "id": str(job.id),
        "status": status,
        "stage": stage,
        "progress": round(float(progress or 0.0), 3),
        "preset": job.preset,
        "options": JobOptions.from_stored(job.options).model_dump(),
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "source_duration": job.source_duration,
        "result_duration": job.result_duration,
        "error": error,
        "delivered": job.delivered,
        # `video` — ролик, `cover` — обложка; у ролика — номер версии
        # («Монтаж · версия 3») и можно ли открыть его в редакторе сцен.
        "kind": getattr(job, "kind", None) or "video",
        "version": int(getattr(job, "version", None) or 1),
        "editable": _editable(job, source_gone=source_gone),
        "video_url": None,
        # Кадр ролика для строки списка: приложение показывает его миниатюрой.
        "thumb_url": None,
        # До какого дня ролик лежит на сервере («хранится до 24 дек.») — тот же
        # счёт, что у уборки (`repo.jobs_with_expired_files`): срок от окончания.
        "expires_at": None,
        "purged": job.files_purged_at is not None,
    }
    if view["kind"] == "cover":
        spec = (job.options or {}).get("cover") if isinstance(job.options, dict) else None
        view["cover"] = {"style": (spec or {}).get("style"), "text": (spec or {}).get("text") or ""}
        view["image_url"] = None
    else:
        # Заголовок ролика — готовая надпись для его обложки.
        edl = getattr(job, "edl", None)
        view["title"] = (edl.get("title") or "") if isinstance(edl, dict) else ""
    if status == JobStatus.DONE.value and job.result_key:
        token = media_token(str(job.id), secret)
        if view["kind"] == "cover":
            if job.files_purged_at is None:
                view["image_url"] = f"/cover/{job.id}.jpg?t={token}"
        else:
            view["watermarked"] = not clean_unlocked
            variant = "clean" if clean_unlocked else "trial"
            # The server independently enforces entitlement; the variant
            # merely prevents stale preview-cache URLs after payment.
            view["video_url"] = f"/media/{job.id}.mp4?t={token}&v={variant}"
        if job.files_purged_at is None:
            view["thumb_url"] = f"/media/{job.id}.jpg?t={token}"
            born = getattr(job, "finished_at", None) or job.created_at
            if cfg.storage_retention_days > 0 and born:
                view["expires_at"] = (born + timedelta(days=cfg.storage_retention_days)).isoformat()
    return view


# ------------------------------------------------------------------ авторизация


@web.middleware
async def auth_middleware(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        job_id = request.match_info.get("job_id")
        cfg = request.app[CFG_KEY]
        if cfg.admin_erasure_enabled and job_id and (request.path.startswith("/media/") or request.path.startswith("/cover/")):
            media_id = f"edit-music:{job_id}" if request.path.endswith(".music.m4a") else job_id
            if check_media_token(media_id, request.query.get("t", ""), cfg.bot_token):
                try:
                    job = await repo.get_job(job_id)
                except ValueError:
                    job = None
                if job is not None:
                    with erasure_gate.request(job.user_id) as allowed:
                        if not allowed:
                            return _json_error(409, t("api.blocked", _browser_lang(request)))
                        return await handler(request)
        return await handler(request)
    cfg = request.app[CFG_KEY]
    header = request.headers.get("Authorization", "")
    init_data = header[4:] if header.startswith("tma ") else ""
    try:
        user = validate_init_data(init_data, cfg.bot_token, max_age_s=cfg.webapp_auth_max_age_s)
    except AuthError as e:
        return _json_error(401, str(e))
    request[USER_KEY] = user
    with erasure_gate.request(user.id) as allowed:
        if not allowed:
            return _json_error(409, t("api.blocked", _browser_lang(request)))
        return await handler(request)


# Only explicit user-facing operations, never the polling GETs, raw paths, query
# strings, HTTP headers, body (including video/authorization) or exception text.
_ACTIVITY_ROUTES = {
    ("GET", "/api/bootstrap"): "open_app",
    ("POST", "/api/uploads"): "upload_start",
    ("POST", "/api/uploads/{upload_id}/finish"): "upload_finish",
    ("DELETE", "/api/uploads/{upload_id}"): "upload_cancel",
    ("PUT", "/api/uploads/{upload_id}"): "upload_chunk_error",
    ("POST", "/api/music"): "music",
    ("POST", "/api/music-upload"): "music_upload",
    ("POST", "/api/jobs/{job_id}/music-link"): "music_upload",
    ("POST", "/api/jobs/{job_id}/send"): "send_video",
    ("GET", "/api/jobs/{job_id}/scenes"): "open_editor",
    ("POST", "/api/jobs/{job_id}/edit"): "edit_video",
    ("POST", "/api/jobs/{job_id}/music-upload"): "music_upload",
    ("POST", "/api/wish"): "wish",
    ("POST", "/api/edit-media"): "edit_media",
    ("POST", "/api/covers"): "cover",
    ("POST", "/api/invoice"): "invoice",
    ("POST", "/api/wata/orders"): "wata_order",
    ("POST", "/api/language"): "language",
    ("POST", "/api/settings"): "settings",
    ("GET", "/api/referrals"): "referral",
    ("POST", "/api/partner"): "partner",
    ("GET", "/api/payments"): "payment_history",
}


@web.middleware
async def activity_middleware(request: web.Request, handler):
    user = request.get(USER_KEY)
    resource = request.match_info.route.resource
    action = _ACTIVITY_ROUTES.get((request.method, resource.canonical if resource else ""))
    if user is None or action is None:
        return await handler(request)

    async def emit(status: int):
        # Individual successful chunks can number in the hundreds for one file;
        # record the upload itself at start/finish, but retain rejected chunks.
        if action == "upload_chunk_error" and status < 400:
            return
        await audit.record(
            user_id=user.id, source="webapp", action=action,
            outcome="failed" if status >= 500 else "rejected" if status >= 400 else "accepted",
            http_status=status, **request.get(ACTIVITY_KEY, {}),
        )

    try:
        response = await handler(request)
    except web.HTTPException as exc:
        await emit(exc.status)
        raise
    except Exception:
        await emit(500)
        raise
    await emit(response.status)
    return response


async def _db_user(request: web.Request):
    u: WebAppUser = request[USER_KEY]
    cfg = request.app[CFG_KEY]
    return await repo.upsert_user(
        u.id,
        username=u.username,
        first_name=u.first_name,
        language_code=u.language_code,
        is_admin=u.id in cfg.admin_ids,
    )


# ------------------------------------------------------------------ API


def cap_em(file: str | None) -> float | None:
    """Высота прописных в долях em — из тех же метрик, что считают кадр.

    Нужна приложению, чтобы показать выбранный шрифт тем кеглем, которым его
    покажет ролик: `options.apply_font` нормирует кегль именно по ней. Второй
    источник правды тут разошёлся бы молча, поэтому число не переписывается в
    каталог руками, а читается из выгрузки.
    """
    if not file:
        return None
    try:
        m = load_metrics(file)
    except Exception:  # noqa: BLE001 — без метрик приложение просто не масштабирует
        return None
    return round(m.cap_height / m.units_per_em, 4) if m.units_per_em else None


async def bootstrap(request: web.Request) -> web.Response:
    """Всё, что приложению нужно для первого экрана, одним запросом."""
    from src.bot.handlers.video import CLOUD_BOT_API_MAX_MB  # отложенно: хендлеры тянут весь бот

    cfg = request.app[CFG_KEY]
    bot = request.app[BOT_KEY]
    user = await _db_user(request)
    lang = lang_of(user)
    request[LANG_KEY] = lang
    me = await bot.me()

    loaded = []
    for name in available():
        try:
            loaded.append((name, load_preset(name)))
        except Exception:  # noqa: BLE001 — битый пресет не должен ронять приложение
            continue
    # Тема по умолчанию — первой: это первая плитка, которую видит пользователь.
    # Дальше порядок задаёт сама тема (`order`), а не алфавит: тем семнадцать, и
    # алфавит перемешал бы наборные с выверенными по эталону.
    loaded.sort(key=lambda item: (item[0] != cfg.default_preset, item[1].order, item[0]))
    presets = [
        {
            "name": name,
            "title": p.title or name,
            # Понятная подпись под названием: «Chisel» не говорит ничего тому,
            # кто видит тему впервые, а «Классика» — говорит.
            "label": theme_label(name, lang, p.title or name),
            "font": p.font.family,
            "font_file": p.font.file,
            "letter_spacing": p.font.letter_spacing,
            # Зазор между словами, em: пробел шрифта + разрядка + поправка темы.
            # Превью ставит его как есть — своя константа врала бы про темы
            # с узким или широким пробелом.
            "word_gap": round(
                space_width(
                    1.0,
                    metrics=metrics_for(p),
                    letter_spacing=p.font.letter_spacing,
                    word_spacing=p.font.word_spacing,
                ),
                4,
            ),
            "uppercase": p.font.uppercase,
            # Второй шрифт темы: им набрано выделенное слово. Превью обязано
            # показать пару, иначе тема выглядит как её соседка без пары.
            "accent_font": (
                {
                    "family": p.accent_font.family,
                    "file": p.accent_font.file,
                    "weight": p.accent_font.weight,
                    "scale": p.accent_font.scale,
                }
                if p.accent_font
                else None
            ),
            # Числа раскладки: превью рисует ТЕМУ, а не одну композицию на всех
            # — кегль, межстрочие, место в кадре, плашку и во сколько раз
            # крупнее выделенное слово. Пиксели тут кадровые (высота 1920), и
            # приложение пересчитывает их в свои само.
            "size": p.font.size,
            "cap_em": cap_em(p.font.file),
            "line_height": p.caption.line_height,
            "position": p.caption.position,
            "margin": p.caption.margin,
            "accent_scale": p.animation.accent_scale,
            "colors": {"text": p.colors.active, "accent": p.colors.accent},
            "panel": {
                "enabled": p.panel.enabled,
                "color": p.panel.color,
                "opacity": p.panel.opacity,
                "radius": p.panel.radius,
                "padding_x": p.panel.padding_x,
                "padding_y": p.panel.padding_y,
            },
            # Числа движения — чтобы превью показывало ту тему, которую
            # выбрали, а не одно и то же для всех. Подъём приводится к
            # ДОЛЕ кегля: превью рисуется своим шрифтом в своём масштабе,
            # и пиксели кадра 1920 там ничего не значат.
            "motion": {
                "word_in_ms": p.animation.word_in_ms,
                "word_rise_em": round(p.animation.word_rise_px / max(1, p.font.size), 3),
                "word_blur_em": round(p.animation.word_blur_px / max(1, p.font.size), 3),
            },
        }
        for name, p in loaded
    ]
    unlocked = await repo.clean_export_unlocked(user.id)
    return web.json_response(
        {
            "user": {
                "id": user.id,
                "first_name": user.first_name,
                "username": user.username,
                "is_admin": user.is_admin,
                "balance": user.balance,
                "clean_export_unlocked": unlocked,
                "videos_done": user.videos_done,
                "preset": user.preset,
                # Запомненные цвет, шрифт и переключатели эффектов. Приложение
                # берёт их вместо умолчаний.
                "settings": {k: v for k, v in (user.settings or {}).items()
                             if not k.startswith(("_starter_checkout", "_admin_erasure_"))},
                "lang": lang,
            },
            "bot_username": me.username,
            # Название — одно на всё (`Settings.brand_name`), а не то, что сейчас
            # записано именем бота в Telegram: эти два места и расходились.
            "bot_name": cfg.brand_name or me.first_name,
            "presets": presets,
            # Шаблоны монтажа: только те, чья тема есть на сервере, и с теми
            # галочками, которые здесь что-то меняют.
            "looks": looks.views(
                lang, presets=[p["name"] for p in presets], switches=available_switches(cfg)
            ),
            "accents": [
                {"key": k, "title": titles.get(lang, titles["ru"]), "color": color}
                for k, (titles, color) in ACCENTS.items()
            ],
            # Какие символы лежат в урезанных начертаниях: приложение
            # объявляет их этим `unicode-range`, и список обязан быть
            # один с тем, которым они нарезаны (`core/ui_font.py`).
            "font_ui_range": unicode_range(),
            "packages": _packages_view(cfg, include_starter=not unlocked and not user.is_admin and not user.is_blocked),
            # Способы оплаты по порядку показа: СБП через WATA (если есть токен) и звёзды.
            "pay_methods": _pay_methods_view(cfg),
            # Цена ролика в токенах: приложение по ней решает, хватает ли баланса.
            "video_cost": cfg.tokens_per_video,
            # Монтаж сейчас бесплатный для всех: кнопка не ведёт в тарифы и не
            # обещает списания.
            "free": cfg.free_videos,
            # Сколько роликов даётся новичку на пробу: первый экран говорит об
            # этом сразу, вместе с ценой следующего.
            "trial": max(0, cfg.trial_videos),
            "trial_tokens": cfg.trial_tokens,
            "limits": {
                "min_seconds": cfg.min_video_seconds,
                "max_minutes": cfg.max_video_minutes,
                "max_upload_mb": cfg.webapp_max_upload_mb,
                "long_video_seconds": LONG_VIDEO_SECONDS,
                "long_video_max_mb": LONG_VIDEO_MAX_MB,
                "chunk_bytes": cfg.webapp_chunk_mb * 1024 * 1024,
                # Сколько видео склеивается в один ролик (`pipeline.join`).
                "max_clips": _max_clips(),
                # Больше этого бот из чата файл не получит (облачный Bot API);
                # null — свой сервер Bot API, лимита нет.
                "chat_mb": None if cfg.bot_api_url else CLOUD_BOT_API_MAX_MB,
            },
            "defaults": JobOptions().model_dump(),
            # Какие переключатели эффектов показывать: только те, что на этом
            # сервере что-то меняют (`options.available_switches`).
            "switches": available_switches(cfg),
            "music_upload": cfg.audio_post_enabled,
            "retention_days": cfg.storage_retention_days,
            # Экран «Обложка»: стили, цена, предел длины надписи.
            "cover": _cover_view(cfg, is_admin=user.is_admin, lang=lang),
            # Цена версии ролика из редактора сцен (ноль — бесплатно).
            "edit_cost": cfg.tokens_per_edit if cfg.charges(is_admin=user.is_admin) else 0,
            # Куда ведут строки профиля: канал, поддержка, оферта. Пустая
            # ссылка — строки нет: кнопка в никуда хуже отсутствующей.
            "links": await _links(cfg),
            # Приглашения. Ссылку собирает приложение из имени бота и кода: так
            # она одна и та же в чате, в «Поделиться» и в поле для копирования.
            # Процент один: обычному — токенами, партнёру — деньгами. `second` —
            # процент с друзей друзей (второй круг), ноль — второго круга нет.
            "referral": (
                {"code": code_of(user.id), "percent": cfg.referral_percent, "credit": user.ref_credit,
                 "partner": user.partner_since is not None, "second": cfg.referral_second_percent}
                if cfg.referral_percent > 0
                else None
            ),
        }
    )


def _tg_link(contact: str | None) -> str:
    """«@name» или готовая ссылка → адрес, который откроет Telegram."""
    contact = (contact or "").strip()
    if not contact:
        return ""
    if contact.startswith(("https://", "http://", "tg://")):
        return contact
    name = contact.lstrip("@")
    return f"https://t.me/{name}" if re.fullmatch(r"[A-Za-z0-9_]{4,32}", name) else ""


async def _links(cfg: Settings) -> dict[str, str]:
    from src.bot.handlers.menu import _support_contact

    try:
        support = await _support_contact()
    except Exception as e:  # noqa: BLE001 — без контакта строка «Поддержка» ведёт в чат с ботом
        log.warning("контакт поддержки для приложения не получен: %s", e)
        support = None
    return {
        "channel": cfg.channel_url.strip(),
        "support": _tg_link(support),
        # Свой адрес из OFFER_URL главнее; без него — страница самого приложения.
        "offer": cfg.offer_url.strip() or "/legal/offer",
        "privacy": "/legal/privacy",
    }


# ------------------------------------------------------------------ документы

# Оферта и политика лежат Markdown-файлами: юрист правит текст, а не вёрстку.
LEGAL = Path(__file__).parent / "legal"
LEGAL_DOCS = ("offer", "privacy")


def _inline_md(text: str) -> str:
    """Экранирует строку и размечает **жирное** и [ссылки](https://…)."""
    out = html_escape(text, quote=True)
    out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out)
    return re.sub(r"\[([^\]]+)\]\((https://[^)\s]+)\)", r'<a href="\2">\1</a>', out)


def legal_html(markdown: str) -> tuple[str, str]:
    """Markdown документа → (заголовок, тело HTML).

    Понимает ровно то, что есть в документах: `#`, `##`, абзацы через пустую
    строку, жирное и ссылки. Полноценный разборщик ради двух файлов не нужен.
    """
    title, parts = "", []
    for block in re.split(r"\n\s*\n", markdown.strip()):
        line = " ".join(block.split())
        if line.startswith("# "):
            title = line[2:]
            parts.append(f"<h1>{_inline_md(title)}</h1>")
        elif line.startswith("## "):
            parts.append(f"<h2>{_inline_md(line[3:])}</h2>")
        elif line:
            parts.append(f"<p>{_inline_md(line)}</p>")
    return title, "\n".join(parts)


LEGAL_PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
:root {{ color-scheme: light dark; --bg: #fff; --fg: #1c1c1e; --muted: #6e6e73; --link: #0a7aff; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg: #111113; --fg: #f2f2f7; --muted: #a1a1a6; --link: #4da3ff; }} }}
body {{ margin: 0; background: var(--bg); color: var(--fg);
  font: 16px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif; }}
main {{ max-width: 720px; margin: 0 auto; padding: 24px 16px 48px; }}
h1 {{ font-size: 24px; line-height: 1.25; margin: 0 0 12px; }}
h2 {{ font-size: 18px; margin: 28px 0 8px; }}
p {{ margin: 0 0 12px; overflow-wrap: anywhere; }}
a {{ color: var(--link); }}
h1 + p {{ color: var(--muted); }}
</style></head>
<body><main>
{body}
</main></body></html>
"""


async def legal_page(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if name not in LEGAL_DOCS:
        raise web.HTTPNotFound()
    title, body = legal_html((LEGAL / f"{name}.md").read_text(encoding="utf-8"))
    return web.Response(
        text=LEGAL_PAGE.format(title=html_escape(title), body=body),
        content_type="text/html",
        headers={"Cache-Control": "no-cache"},
    )


def _packages_view(cfg: Settings, *, include_starter: bool = False) -> list[dict[str, Any]]:
    """Пакеты для «Тарифов»: токены, «до N роликов», цена и выгода.

    Выгода — от цены токена в самом маленьком пакете, в рублях (если они
    заданы у всех пакетов), иначе в звёздах. Отрицательная или нулевая не
    показывается: пакет, где токен дороже, «выгодой» не назовёшь.
    """
    packs = cfg.token_packages
    in_rub = bool(packs) and all(p.rub for p in packs)

    def per_token(p) -> float:
        return (p.rub if in_rub else p.stars) / p.tokens

    base = per_token(packs[0]) if packs else 0.0
    regular = [
        {
            "tokens": p.tokens,
            "stars": p.stars,
            "rub": p.rub,
            "videos": p.tokens // cfg.tokens_per_video,
            "popular": p.popular,
            "save": max(0, round((1 - per_token(p) / base) * 100)) if base else 0,
        }
        for p in packs
    ]
    if include_starter:
        p = starter_package()
        regular.insert(0, {"tokens": p.tokens, "stars": p.stars, "rub": p.rub,
                           "videos": p.tokens // cfg.tokens_per_video, "popular": False,
                           "save": 0, "starter": True})
    return regular


def _pay_methods_view(cfg: Settings) -> list[dict[str, Any]]:
    """Способы в «Тарифах». Цена у WATA — рубли пакета, у звёзд — звёзды."""
    out: list[dict[str, Any]] = []
    if wata_mod.enabled(cfg):
        out.append({"key": "sbp", "kind": "wata", "min_rub": 0})
    out.append({"key": "stars", "kind": "stars", "min_rub": 0})
    return out


def _day_start(request: web.Request, now: datetime | None = None) -> datetime:
    """Начало СЕГОДНЯ у пользователя, а не на сервере.

    «+2 сегодня» на экране приглашений считается от полуночи человека: сервер
    живёт в UTC, и у пользователя из Владивостока «сегодня» иначе начиналось
    бы в десять утра. Смещение — как отдаёт `Date.getTimezoneOffset()` (минуты,
    со знаком «UTC минус местное»); мусор и всё за пределами суток — ноль.
    """
    try:
        offset = int(request.query.get("tz", "0"))
    except ValueError:
        offset = 0
    if abs(offset) > 24 * 60:
        offset = 0
    now = now or datetime.now(timezone.utc)
    local = now - timedelta(minutes=offset)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + timedelta(minutes=offset)


async def referrals(request: web.Request) -> web.Response:
    """Экран «Приглашения»: сводка за всё время и сегодня, список приглашённых."""
    cfg = request.app[CFG_KEY]
    user: WebAppUser = request[USER_KEY]
    if cfg.referral_percent <= 0:
        return _json_error(404, "referrals off")
    since = _day_start(request)
    try:
        days = int(request.query.get("days", "0"))
    except ValueError:
        days = 0
    # Приложение шлёт 7, 30 или 0 (всё время); остальное — не повод для 500.
    days = days if 0 < days <= 3660 else 0
    window = since - timedelta(days=days - 1) if days > 0 else None
    stats = await repo.referral_stats(user.id, since=since)
    friends = await repo.referral_friends(user.id, since=window)
    summary = await repo.referral_summary(user.id, since=window)
    return web.json_response(
        {
            "stats": stats,
            "friends": [
                {
                    # Только имя: ни @username, ни id. Пригласившему достаточно
                    # узнать своего, а чужой контакт ему отдавать незачем.
                    "name": f["name"] or "",
                    "joined_at": f["joined_at"].isoformat() if f["joined_at"] else None,
                    "earned": f["earned"],
                    "earned_kopecks": f["earned_kopecks"],
                    "paid": f["paid"],
                }
                for f in friends
            ],
            # Сводка над списком — по всем приглашённым за период; список — последние.
            "summary": summary,
        }
    )


async def become_partner(request: web.Request) -> web.Response:
    """«Стать партнёром»: статус сразу, без заявки (просьба владельца 14.12.2026).

    Дальше оплаты приглашённых приносят деньги, а не токены. Автовывода нет:
    заработок только показывается, выплачивает его владелец.
    """
    cfg = request.app[CFG_KEY]
    if cfg.referral_percent <= 0:
        return _json_error(404, "referrals off")
    user: WebAppUser = request[USER_KEY]
    await repo.become_partner(user.id)
    log.info("партнёр: %s", user.id)
    return web.json_response({"partner": True})


async def payments_history(request: web.Request) -> web.Response:
    """История в «Тарифах»: покупки и бонусы за приглашённых (и за друзей друзей), свежие сверху."""
    user: WebAppUser = request[USER_KEY]
    paid = await repo.user_payments(user.id)
    bonuses = await repo.referral_bonuses(user.id)
    items = [
        {"kind": "payment", "at": p.created_at.isoformat(), "tokens": p.tokens, "stars": p.stars,
         "rub": p.rub}
        for p in paid
    ] + [
        {"kind": "bonus", "at": at.isoformat(), "share": share, "second": circle == 2}
        for at, share, circle in bonuses
    ]
    items.sort(key=lambda x: x["at"], reverse=True)
    return web.json_response({"items": items[:50]})


# Отпечаток файла: его размер и три окна по мегабайту — начало, середина, конец.
# Не хеш целиком: телефон читал бы гигабайт в память ради одного числа. Считают
# его обе стороны (`fileFingerprint` в app.js), и сервер СВОЕМУ счёту верит, а
# присланному — нет: присланный лишь повод заглянуть в хранилище.
FINGERPRINT_WINDOW = 1024 * 1024
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")
# Сколько прежних роликов того же размера сверяем: каждый — копия файла на диск.
REUSE_CANDIDATES = 2


def file_fingerprint(path: Path) -> str:
    size = path.stat().st_size
    w = FINGERPRINT_WINDOW
    digest = hashlib.sha256(f"{size}:".encode())
    with path.open("rb") as fh:
        if size <= 3 * w:
            digest.update(fh.read())
        else:
            for start in (0, size // 2, size - w):
                fh.seek(start)
                digest.update(fh.read(w))
    return digest.hexdigest()


async def _reuse_source(user_id: int, size: int, fingerprint: str, data_path: Path) -> bool:
    """Тот же файл человек уже присылал — кладём в приём копию из хранилища.

    Просьба владельца 06.12.2026: видео на 639 МБ грузится минуты, а второй
    ролик из того же файла (другой стиль, другие галочки) грузил его заново.
    Ищем только среди роликов САМОГО человека: чужой файл по отпечатку никому
    не выдаётся. Ролик из нескольких кусков не годится — его исходник лежит
    частями. Сбой здесь ничего не стоит: файл просто загрузится как обычно.
    """
    try:
        jobs = await repo.user_jobs(user_id, limit=30)
    except Exception as e:  # noqa: BLE001 — без базы приём всё равно работает
        log.warning("повтор исходника: список роликов не прочитан: %s", e)
        return False
    same = [j for j in jobs if j.source_key and not j.source_parts and j.source_size == size]
    tmp = data_path.with_name("reuse.tmp")
    for job in same[:REUSE_CANDIDATES]:
        try:
            await storage.download(job.source_key, tmp)
            if await asyncio.to_thread(file_fingerprint, tmp) == fingerprint:
                tmp.replace(data_path)
                log.info("приём: файл уже есть (ролик %s) — %d МБ не грузим заново",
                         job.id, size // (1024 * 1024))
                return True
        except Exception as e:  # noqa: BLE001 — файл уже убран по сроку хранения и т. п.
            log.info("повтор исходника: ролик %s не подошёл: %s", job.id, e)
        finally:
            tmp.unlink(missing_ok=True)
    return False


async def upload_start(request: web.Request) -> web.Response:
    cfg = request.app[CFG_KEY]
    user: WebAppUser = request[USER_KEY]
    body = await request.json()
    size = int(body.get("size") or 0)
    request.setdefault(ACTIVITY_KEY, {}).update(size_bytes=size, kind="video")
    if size <= 0:
        return await _fail(request, 400, "api.empty_file")
    if size > cfg.webapp_max_upload_mb * 1024 * 1024:
        return await _fail(request, 413, "api.too_big", mb=cfg.webapp_max_upload_mb)
    open_uploads = _sweep_stale_uploads(cfg)
    # Квота открытых приёмов на пользователя держится, но не отказом: заливка
    # начинается при выборе файла, и брошенные приёмы (закрыл приложение,
    # оборвалась сеть) копились до конца срока заявки — человек 45 минут
    # получал «больше 6 файлов разом», выбрав один. Вместо отказа уходит его
    # самый давно не тронутый приём: в ролик идёт не больше пяти кусков и
    # верхнее видео, а клиент льёт файлы по одному, так что старейший — брошенный.
    mine = [(f, m) for f, m in open_uploads if m.get("user_id") == user.id]
    if len(mine) >= MAX_OPEN_UPLOADS:
        def touched(folder: Path) -> float:
            try:
                return (folder / "data").stat().st_mtime
            except OSError:
                return 0.0

        for folder, _meta in sorted(mine, key=lambda pair: touched(pair[0]))[: len(mine) - MAX_OPEN_UPLOADS + 1]:
            shutil.rmtree(folder, ignore_errors=True)
        open_uploads = [pair for pair in open_uploads if pair[0].exists()]
    # Отказ до первого байта, а не на середине: пользователь с гигабайтным
    # файлом иначе узнаёт о нехватке места через десять минут загрузки.
    #
    # Из свободного места вычитается обещанное другим приёмам: их байты ещё не
    # пришли, и без этого вычета каждый новый приём получал бы одно и то же
    # место заново. Диск может кончиться и снаружи — машина общая, — тогда
    # запись упадёт по ходу загрузки; это уже не наш учёт, а чужой сосед.
    free = shutil.disk_usage(cfg.work_dir).free - DISK_RESERVE_MB * 1024 * 1024
    if size > free - _promised_bytes(open_uploads):
        return await _fail(request, 507, "api.no_space")

    upload_id = uuid.uuid4().hex
    request.setdefault(ACTIVITY_KEY, {})["reference_id"] = upload_id
    folder = _upload_dir(cfg, upload_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "data").touch()
    (folder / "meta.json").write_text(
        json.dumps({"user_id": user.id, "size": size, "name": str(body.get("name") or "")[:200]}),
        encoding="utf-8",
    )
    fingerprint = body.get("fingerprint")
    reused = (
        isinstance(fingerprint, str)
        and bool(_FINGERPRINT.match(fingerprint))
        and await _reuse_source(user.id, size, fingerprint, folder / "data")
    )
    # Начало и конец приёма видны в журнале: «начат» без «принят» — человек
    # бросил загрузку или у него оборвалась сеть (сколько дошло — размер `data`).
    log.info("приём %s: начат, пользователь %s, %s, %d МБ%s", upload_id, user.id,
             str(body.get("name") or "?")[:80], size // (1024 * 1024), " (файл уже был)" if reused else "")
    return web.json_response({
        "upload_id": upload_id,
        "chunk_bytes": cfg.webapp_chunk_mb * 1024 * 1024,
        "received": size if reused else 0,
        "reused": reused,
    })


async def _own_upload(
    request: web.Request, upload_id: str | None = None
) -> tuple[Path, dict[str, Any]] | web.Response:
    """Приём этого пользователя: из адреса или, для верхнего видео, из тела."""
    cfg = request.app[CFG_KEY]
    user: WebAppUser = request[USER_KEY]
    upload_id = upload_id if upload_id is not None else request.match_info["upload_id"]
    if not isinstance(upload_id, str) or not _UPLOAD_ID.match(upload_id):
        return await _fail(request, 404, "api.upload_not_found")
    folder = _upload_dir(cfg, upload_id)
    try:
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return await _fail(request, 404, "api.upload_not_found")
    if meta.get("user_id") != user.id:
        return await _fail(request, 404, "api.upload_not_found")
    event_meta = request.setdefault(ACTIVITY_KEY, {})
    if "reference_id" not in event_meta:
        event_meta.update(reference_id=upload_id, size_bytes=meta.get("size"), kind="video")
    return folder, meta


# Куски одного файла идут в несколько потоков (`UPLOAD_STREAMS` в app.js): через
# туннель Mini App один поток даёт 0.65 МБ/с, три — 1.8, шесть — 3.0 (замер
# 06.12.2026, файл 639 МБ грузился семь с лишним минут). Кусок, пришедший раньше
# своей очереди, ждёт в `part-<смещение>` и дописывается, когда до него дойдёт
# `data`: её размер остаётся «принято подряд» — на нём стоят докачка, проверка
# в `finish` и уборка. Сколько кусков может ждать — потолок на диск и на шалость.
UPLOAD_AHEAD_PARTS = 8
_UPLOAD_LOCKS: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()


def _upload_lock(folder: Path) -> asyncio.Lock:
    lock = _UPLOAD_LOCKS.get(folder.name)
    if lock is None:
        lock = _UPLOAD_LOCKS[folder.name] = asyncio.Lock()
    return lock


def _store_chunk(folder: Path, offset: int, chunk: bytes, *, ahead: bool, window: int) -> tuple[int, bool]:
    """Кладёт кусок в приём. Возвращает (принято подряд, кусок принят).

    Зовётся под замком приёма: два куска разом иначе дописали бы `data` вперемешку.
    """
    data_path = folder / "data"
    have = data_path.stat().st_size
    end = offset + len(chunk)
    if end <= have:
        # Повтор уже принятого куска: ответ потерялся на мобильной сети, а байты дошли.
        return have, True
    if offset > have:
        waiting = sum(1 for _ in folder.glob("part-*"))
        if not ahead or offset - have > window or waiting >= UPLOAD_AHEAD_PARTS:
            return have, False
        tmp = folder / f"tmp-{offset}"
        tmp.write_bytes(chunk)
        tmp.replace(folder / f"part-{offset}")
        return have, True
    if offset < have:
        return have, False
    with data_path.open("ab") as fh:
        fh.write(chunk)
        have = end
        # Следом — всё, что пришло раньше очереди и теперь встало встык.
        while True:
            part = folder / f"part-{have}"
            try:
                body = part.read_bytes()
            except OSError:
                break
            fh.write(body)
            have += len(body)
            part.unlink(missing_ok=True)
    return have, True


async def upload_chunk(request: web.Request) -> web.Response:
    own = await _own_upload(request)
    if isinstance(own, web.Response):
        return own
    folder, meta = own
    cfg = request.app[CFG_KEY]
    try:
        offset = int(request.query.get("offset", "-1"))
    except ValueError:
        return await _fail(request, 400, "api.bad_offset")
    if offset < 0:
        return await _fail(request, 400, "api.bad_offset")

    chunk = await request.read()
    if offset + len(chunk) > meta["size"]:
        return await _fail(request, 400, "api.chunk_too_far")
    try:
        async with _upload_lock(folder):
            have, taken = await asyncio.to_thread(
                _store_chunk, folder, offset, chunk,
                ahead=request.query.get("ahead") == "1",
                window=UPLOAD_AHEAD_PARTS * cfg.webapp_chunk_mb * 1024 * 1024,
            )
    except FileNotFoundError:
        # Приём убрали (отмена, уборщик), пока кусок ехал.
        return await _fail(request, 404, "api.upload_not_found")
    if not taken:
        # Клиент и сервер разошлись в том, сколько принято. Ответ говорит, откуда
        # продолжать, — клиент перешлёт с нужного места, а не с нуля.
        return await _fail(request, 409, "api.offset_mismatch", extra={"received": have})
    await asyncio.to_thread(_renew_finished_uploads, cfg, meta["user_id"], folder)
    return web.json_response({"received": have})


async def upload_cancel(request: web.Request) -> web.Response:
    """Видео убрали из ролика до монтажа: приём стирается сразу.

    Приложение начинает заливку, как только файл выбран, — убранный файл иначе
    держал бы место и квоту открытых загрузок до конца срока заявки.
    """
    own = await _own_upload(request)
    if isinstance(own, web.Response):
        return own
    folder, _meta = own
    await asyncio.to_thread(shutil.rmtree, folder, True)
    return web.json_response({"ok": True})


async def _notify_queued_job(bot: Bot, job: Job, chat_id: int, text: str, preset: str) -> None:
    from src.bot.handlers.video import watch_job

    with erasure_gate.request(job.user_id) as allowed:
        if not allowed:
            return
        from src.core.config import settings as live_settings
        if live_settings.admin_erasure_enabled and await repo.get_job(job.id) is None:
            return
        try:
            sent = await bot.send_message(chat_id, text)
            await repo.update_job(job.id, status_message_id=sent.message_id)
        except Exception:  # чат может быть недоступен, но результат уже виден в Mini App
            log.warning("задача %s: не удалось отправить статус в чат", job.id, exc_info=True)
            return
        watch_job(bot, chat_id, sent.message_id, str(job.id), preset)


JOB_NOTIFICATIONS_KEY = web.AppKey("job_notifications", set)


async def _stop_job_notifications(app: web.Application) -> None:
    tasks = tuple(app[JOB_NOTIFICATIONS_KEY])
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def upload_finish(request: web.Request) -> web.Response:
    """Файл целиком у нас → проверка → списание → очередь. Порядок важен.

    Проверка видео идёт ДО списания: не-видео и видео не той длины отбиваются,
    не трогая баланс. Всё, что может сломаться после списания (хранилище,
    очередь), возвращает ролик на баланс.
    """
    from src.pipeline.join import MAX_CLIPS
    from src.pipeline.probe import probe

    cfg = request.app[CFG_KEY]
    bot = request.app[BOT_KEY]
    own = await _own_upload(request)
    if isinstance(own, web.Response):
        return own
    folder, meta = own
    if (folder / "data").stat().st_size != meta["size"]:
        received = (folder / "data").stat().st_size
        return await _fail(request, 409, "api.incomplete", extra={"received": received})
    body = await request.json()
    if not isinstance(body, dict):
        return await _fail(request, 400, "api.edit_bad")
    requested_options = body.get("options") or {}
    if not isinstance(requested_options, dict):
        return await _fail(request, 400, "api.edit_bad")
    volume = requested_options.get("music_volume")
    if volume is not None and (type(volume) is not int or not 0 <= volume <= 100):
        return await _fail(request, 400, "api.edit_bad")
    # Трек «Музыки из рилса» отказов не порождает: монтаж мог быть запущен, пока
    # ссылка ещё проверялась, или папку трека уже убрали. Тогда ролик просто
    # без музыки, а приложение об этом скажет. Отказ здесь стоил бы человеку
    # повторной заливки видео ради музыки.
    want_music = body.get("music_id") is not None
    music_path = _own_music(cfg, request[USER_KEY].id, body.get("music_id")) if want_music else None
    # «Два видео»: верхний приём проверяется ДО того, как забран нижний. Чужой
    # или недогруженный верхний — отказ, а свой нижний цел, и его можно
    # отправить снова с правильным верхним.
    top: tuple[Path, dict[str, Any]] | None = None
    if body.get("top_upload_id") is not None:
        own_top = await _own_upload(request, body.get("top_upload_id"))
        if isinstance(own_top, web.Response):
            return own_top
        if own_top[0] == folder:
            return await _fail(request, 404, "api.upload_not_found")
        if (own_top[0] / "data").stat().st_size != own_top[1]["size"]:
            return await _fail(request, 409, "api.incomplete",
                               extra={"received": (own_top[0] / "data").stat().st_size})
        top = own_top
    # Ролик из нескольких видео: остальные куски по порядку. Проверяются так же
    # и там же, что верхний, — до того, как забран первый: отказ оставляет все
    # загрузки целыми, и «Готово» можно нажать снова.
    extra_ids = body.get("extra_upload_ids") or []
    extras: list[tuple[Path, dict[str, Any]]] = []
    if extra_ids:
        if not isinstance(extra_ids, list) or len(extra_ids) > MAX_CLIPS - 1:
            return await _fail(request, 400, "api.too_many_clips", n=MAX_CLIPS)
        if top is not None:
            return await _fail(request, 400, "api.clips_with_split")
        seen_folders = {folder}
        for extra_id in extra_ids:
            own_extra = await _own_upload(request, extra_id)
            if isinstance(own_extra, web.Response):
                return own_extra
            if own_extra[0] in seen_folders:
                return await _fail(request, 404, "api.upload_not_found")
            if (own_extra[0] / "data").stat().st_size != own_extra[1]["size"]:
                return await _fail(request, 409, "api.incomplete",
                                   extra={"received": (own_extra[0] / "data").stat().st_size})
            seen_folders.add(own_extra[0])
            extras.append(own_extra)
    # Забираем приём себе ДО всякой долгой работы: это и защита от двух «Готово»
    # разом (две задачи за один файл — два списанных ролика), и уход из-под
    # уборки просроченных заявок на время сборки.
    claimed = _claim_upload(folder)
    if claimed is None:
        return await _fail(request, 404, "api.upload_not_found")
    folder = claimed
    data_path = folder / "data"
    top_folder: Path | None = None
    if top is not None:
        top_folder = _claim_upload(top[0])
        if top_folder is None:
            shutil.rmtree(folder, ignore_errors=True)
            return await _fail(request, 404, "api.upload_not_found")
    extra_folders: list[Path] = []
    for extra_folder, _meta in extras:
        got = _claim_upload(extra_folder)
        if got is None:
            for taken in (folder, *extra_folders):
                shutil.rmtree(taken, ignore_errors=True)
            return await _fail(request, 404, "api.upload_not_found")
        extra_folders.append(got)
    # ВСЁ, что дальше, — под общей уборкой. Отказ после того, как приём забрали
    # (не та тема, нет баланса, очередь полна, упал ffprobe), оставлял папку
    # лежать до почасовой уборки, и в счёт обещанного места она уже не шла:
    # цикл «залил — получил отказ» кладёт на диск сколько угодно гигабайт.
    try:
        preset = str(body.get("preset") or "")
        if preset not in available():
            return await _fail(request, 400, "api.unknown_style")
        options = JobOptions.for_new_job(body.get("options") or {})
        if want_music:
            options = options.model_copy(update={"music": False})

        user = await _db_user(request)
        lang = lang_of(user)
        request[LANG_KEY] = lang
        limits = {"min_s": cfg.min_video_seconds, "max_m": cfg.max_video_minutes}
        if user.is_blocked:
            return await _fail(request, 403, "api.blocked")
        if await repo.active_jobs_count() >= cfg.queue_max_size:
            return await _fail(request, 503, "video.queue_full")

        try:
            info = await asyncio.to_thread(probe, data_path)
        except Exception:  # noqa: BLE001 — ffprobe не прочитал: это не видео или битый файл
            return await _fail(request, 415, "api.unreadable")
        # Пределы длины и звук — у ролика целиком: три дубля по десять секунд
        # вместе проходят, а немой кусок (запись экрана) между говорящими
        # допустим — склейка даст ему тишину.
        duration = info.duration
        infos = [info]
        event_meta = request.setdefault(ACTIVITY_KEY, {})
        event_meta.update(duration_s=duration, kind="video")
        has_audio = info.has_audio
        if extra_folders:
            from src.pipeline.split import top_video_seconds

            for n, extra_folder in enumerate(extra_folders, start=2):
                try:
                    extra_info = await asyncio.to_thread(probe, extra_folder / "data")
                    # Картинка и обложка mp3 проходят ffprobe, а в склейке дали
                    # бы застывший кадр.
                    await asyncio.to_thread(top_video_seconds, extra_folder / "data")
                except Exception:  # noqa: BLE001 — не видео или ffprobe не прочитал
                    return await _fail(request, 415, "api.clip_unreadable", n=n)
                duration += extra_info.duration
                infos.append(extra_info)
                has_audio = has_audio or extra_info.has_audio
        aggregate_size = meta["size"] + sum(int(m["size"]) for _, m in extras) + (int(top[1]["size"]) if top else 0)
        event_meta.update(duration_s=duration, size_bytes=aggregate_size)
        reason = ("too_short" if duration < cfg.min_video_seconds else
                  "too_long" if duration > cfg.max_video_seconds else
                  "no_audio" if not has_audio else long_video_error(duration, aggregate_size, *infos))
        if reason:
            event_meta["error_code"] = reason
            return _json_error(400, error_text(reason, lang, **limits))
        if not long_space_ok(duration, cfg.work_dir):
            event_meta["error_code"] = "long_video_space"
            return _json_error(507, error_text("long_video_space", lang, **limits))
        if top_folder is not None:
            # Верхнему не нужны ни звук, ни пределы длины: он без звука, а
            # короткий просто раньше раскроет нижнее на весь экран. Но он
            # обязан быть ВИДЕО: картинка и обложка mp3 проходят ffprobe и
            # дали бы ролик без верха или с застывшим верхом.
            from src.pipeline.split import top_video_seconds

            try:
                await asyncio.to_thread(top_video_seconds, top_folder / "data")
                if duration > LONG_VIDEO_SECONDS:
                    top_info = await asyncio.to_thread(probe, top_folder / "data")
                    reason = long_video_error(duration, aggregate_size, top_info)
                    if reason:
                        event_meta["error_code"] = reason
                        return _json_error(400, error_text(reason, lang, **limits))
            except Exception:  # noqa: BLE001 — не видео или ffprobe не прочитал
                return await _fail(request, 415, "api.top_unreadable")

        try:
            job = await repo.create_job(
                user.id,
                source_file_id=None,
                source_key=None,
                source_size=meta["size"] + sum(int(m["size"]) for _, m in extras),
                source_duration=duration,
                preset=preset,
                chat_id=user.id,
                options=options.model_dump(),
                charge=cfg.charges(is_admin=user.is_admin),
                queue_limit=cfg.queue_max_size,
            )
        except repo.QueueFull:
            return await _fail(request, 503, "video.queue_full")
        except repo.InsufficientBalance:
            return await _fail(request, 402, "api.no_balance", extra={"balance": user.balance})

        try:
            music_attached = await submit_video(job.id, VideoSources(
                data_path, duration=duration, parts=tuple(extra / "data" for extra in extra_folders),
                top=top_folder / "data" if top_folder is not None else None, music=music_path,
            ))
        except SubmissionError:
            return await _fail(request, 500, "api.enqueue_failed")
        finally:
            if music_path is not None:
                shutil.rmtree(music_path.parent, ignore_errors=True)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        if top_folder is not None:
            shutil.rmtree(top_folder, ignore_errors=True)
        for extra_folder in extra_folders:
            shutil.rmtree(extra_folder, ignore_errors=True)

    request.setdefault(ACTIVITY_KEY, {}).update(reference_id=job.id, duration_s=job.source_duration,
                                                kind=job.kind, version=job.version)
    log.info("приём %s: принят, пользователь %s → ролик %s", folder.name[len(CLAIMED_PREFIX):], user.id, job.id)
    try:
        # Выбор из приложения действует и на следующий ролик из чата.
        await repo.set_user_preset(user.id, preset)
        await repo.set_user_settings(user.id, accent=options.accent, font=options.font, **options.remembered())
    except Exception:
        log.warning("задача %s: не удалось запомнить настройки", job.id, exc_info=True)
    # Telegram может отвечать долго. После записи в Redis пользователь уже
    # вправе начать следующую загрузку, независимо от уведомления в чате.
    notifications = request.app[JOB_NOTIFICATIONS_KEY]
    notification = asyncio.create_task(_notify_queued_job(bot, job, user.id, t("video.accepted_app", lang), preset))
    notifications.add(notification)
    notification.add_done_callback(notifications.discard)
    view: dict[str, Any] = {
        "job": _job_view(job, live=None, secret=cfg.bot_token, lang=lang, cfg=cfg)
    }
    if want_music and not music_attached:
        view["music_dropped"] = True
    return web.json_response(view)


async def _live_progress(job_ids: list[str]) -> dict[str, dict[str, Any]]:
    from src.worker.tasks import get_queue, progress_key

    if not job_ids:
        return {}
    redis = await get_queue()
    try:
        raws = await redis.mget([progress_key(j) for j in job_ids])
    finally:
        await redis.close()
    out: dict[str, dict[str, Any]] = {}
    for job_id, raw in zip(job_ids, raws):
        if raw:
            try:
                out[job_id] = json.loads(raw if isinstance(raw, str) else raw.decode())
            except ValueError:
                pass
    return out


async def jobs_list(request: web.Request) -> web.Response:
    cfg = request.app[CFG_KEY]
    user: WebAppUser = request[USER_KEY]
    jobs = await repo.user_jobs(user.id)
    active = [
        str(j.id) for j in jobs if j.status in (JobStatus.QUEUED, JobStatus.RUNNING)
    ]
    live = await _live_progress(active)
    db_user = await repo.get_user(user.id)
    lang = lang_of(db_user) if db_user else lang_of(user)
    clean_unlocked = await repo.clean_export_unlocked(user.id)
    # У версий исходник лежит у исходной задачи: удалён он — редактор не открыть.
    by_id = {j.id: j for j in jobs}
    gone: set[Any] = set()
    for root_id in {getattr(j, "root_id", None) for j in jobs} - {None}:
        origin = by_id.get(root_id) or await repo.get_job(root_id)
        if origin is None or origin.files_purged_at is not None:
            gone.add(root_id)
    return web.json_response(
        {
            "jobs": [
                _job_view(j, live=live.get(str(j.id)), secret=cfg.bot_token, lang=lang, cfg=cfg,
                          source_gone=getattr(j, "root_id", None) in gone, clean_unlocked=clean_unlocked)
                for j in jobs
            ],
            "balance": db_user.balance if db_user else 0,
            "clean_export_unlocked": clean_unlocked,
        }
    )


async def job_send(request: web.Request) -> web.Response:
    """Прислать готовый ролик в чат ещё раз — если сообщение потерялось или удалено."""
    from src.bot.handlers.video import send_result

    user: WebAppUser = request[USER_KEY]
    job = await _own_job(request, user)
    if job is None:
        return await _fail(request, 404, "api.video_not_found")
    if job.files_purged_at is not None:
        return await _fail(request, 410, "api.purged")
    if job.status != JobStatus.DONE or not job.result_key:
        return await _fail(request, 409, "api.not_ready")
    try:
        await send_result(request.app[BOT_KEY], user.id, job)
    except Exception as e:  # noqa: BLE001
        log.warning("задача %s: повторная отправка не удалась: %s", job.id, e)
        return await _fail(request, 503, "api.resend_failed")  # не 502 — см. wata_order
    return web.json_response({"ok": True})


# ------------------------------------------------------------------ обложки


def _cover_view(cfg: Settings, *, is_admin: bool, lang: str) -> dict[str, Any]:
    """Что приложению нужно для экрана «Обложка»: стили, цена, предел надписи."""
    from src.pipeline.cover import MAX_TEXT, STYLES

    return {
        "styles": [
            {"key": s.key, "title": s.title.get(lang) or s.title["ru"], "preview": f"/static/covers/{s.key}.jpg"}
            for s in STYLES
        ],
        "cost": cfg.tokens_per_cover if cfg.charges(is_admin=is_admin) else 0,
        "max_text": MAX_TEXT,
    }


async def cover_create(request: web.Request) -> web.Response:
    """Заказ обложки: ролик, стиль, надпись и — по желанию — своё фото.

    Обложка — задача вида `cover`: своя строка в «Результатах», возврат токенов
    при сбое и доставка в чат идут тем же путём, что у ролика.
    """
    from src.pipeline.cover import FORMATS, MAX_TEXT, style_keys

    cfg = request.app[CFG_KEY]
    bot = request.app[BOT_KEY]
    user = await _db_user(request)
    lang = lang_of(user)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return await _fail(request, 400, "api.cover_bad")
    mode = body.get("source", "video")
    format = body.get("format", "portrait")
    if mode not in ("video", "photo", "graphic") or not isinstance(format, str) or format not in FORMATS:
        return await _fail(request, 400, "api.cover_bad")
    style = body.get("style") if body.get("style") in style_keys() else style_keys()[0]
    text = " ".join(str(body.get("text") or "").split())[:MAX_TEXT]
    photo_key = body.get("photo_key") or None
    if photo_key is not None and not _own_media_key(user.id, photo_key):
        return await _fail(request, 400, "api.cover_bad")
    # Keep legacy video requests compatible. New standalone orders do not
    # need a completed reel and do not expose a different user's inputs.
    job = root = None
    if mode == "video":
        try:
            job = await repo.get_job(str(body.get("job_id") or ""))
        except ValueError:
            pass
        status = None if job is None else (job.status.value if isinstance(job.status, JobStatus) else str(job.status))
        if job is None or job.user_id != user.id or getattr(job, "kind", "video") != "video" \
                or status != JobStatus.DONE.value:
            return await _fail(request, 404, "api.video_not_found")
        root = getattr(job, "root_id", None) or job.id
        if photo_key is None:
            origin = job if root == job.id else await repo.get_job(root)
            if origin is None or origin.user_id != user.id or origin.files_purged_at is not None:
                return await _fail(request, 410, "api.cover_unavailable")
    elif (mode == "photo" and not photo_key) or (mode == "graphic" and (photo_key or not text)):
        return await _fail(request, 400, "api.cover_bad")
    spec = {"style": style, "text": text, "photo_key": photo_key}
    if "source" in body:
        spec["source"] = mode
    if "format" in body:
        spec["format"] = format
    preset = job.preset if job is not None else cfg.default_preset
    gate = await _new_job_gate(request, user, cfg)
    if gate is not None:
        return gate

    try:
        made = await repo.create_job(
            user.id,
            source_file_id=None,
            source_key=None,
            source_size=None,
            preset=preset,
            chat_id=user.id,
            options={"cover": spec},
            charge=cfg.charges(is_admin=user.is_admin) and cfg.tokens_per_cover > 0,
            cost=cfg.tokens_per_cover,
            queue_limit=cfg.queue_max_size,
            kind="cover",
            root_id=root,
        )
    except repo.QueueFull:
        return await _fail(request, 503, "video.queue_full")
    except repo.InsufficientBalance:
        return await _fail(request, 402, "api.no_balance_cover", extra={"balance": user.balance})

    try:
        await enqueue_processing(made.id)
    except SubmissionError:
        return await _fail(request, 500, "api.enqueue_failed")

    await _notify_queued_job(bot, made, user.id, t("cover.accepted", lang), preset)
    latest = await repo.get_job(made.id)
    return web.json_response(
        {"job": _job_view(latest or made, live=None, secret=cfg.bot_token, lang=lang, cfg=cfg)}
    )


async def cover_image(request: web.Request) -> web.StreamResponse:
    """Готовая обложка в полном размере — для просмотра в приложении."""
    cfg = request.app[CFG_KEY]
    job_id = request.match_info["job_id"]
    if not check_media_token(job_id, request.query.get("t", ""), cfg.bot_token):
        return _json_error(403, t("api.link_expired", _browser_lang(request)))
    try:
        job = await repo.get_job(job_id)
    except ValueError:
        job = None
    if job is None or not job.result_key or job.files_purged_at is not None \
            or getattr(job, "kind", "video") != "cover":
        return _json_error(404, t("api.video_not_found", _browser_lang(request)))
    cache = Path(cfg.work_dir) / "media-cache" / f"{job.id}.cover.jpg"
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        part = cache.with_suffix(".part")
        await storage.download(job.result_key, part)
        part.replace(cache)
    headers = {"Cache-Control": "private, max-age=3600"}
    if request.query.get("dl") == "1":
        headers["Content-Disposition"] = f'attachment; filename="ClipLy-{str(job.id)[:8]}.jpg"'
    return web.FileResponse(cache, headers=headers)


async def _new_job_gate(request: web.Request, user: Any, cfg: Settings) -> web.Response | None:
    """Проверки для новой версии и обложки, в том числе их лимит на пользователя.

    Без них заблокированный человек продолжал бы ставить задачи, а владелец
    или бесплатный режим (версия и обложка тогда ничего не стоят) — забивать
    единственный слот воркера десятками задач впереди чужих оплаченных роликов.
    """
    if user.is_blocked:
        return await _fail(request, 403, "api.blocked")
    if not user.is_admin and await repo.active_jobs_count(user.id) >= 1:
        return await _fail(request, 429, "video.one_in_flight")
    if await repo.active_jobs_count() >= cfg.queue_max_size:
        return await _fail(request, 503, "video.queue_full")
    return None


async def _own_job(request: web.Request, user: WebAppUser) -> Job | None:
    try:
        job = await repo.get_job(request.match_info["job_id"])
    except ValueError:
        return None
    if job is None or job.user_id != user.id:
        return None
    request.setdefault(ACTIVITY_KEY, {}).update(
        reference_id=job.id, kind=getattr(job, "kind", None), version=getattr(job, "version", None))
    return job


# ------------------------------------------------------------------ редактор сцен

# Своя картинка для сцены: файл кладётся в хранилище под ключом с id человека,
# и в правках принимаются только ключи этого вида — чужой файл не подставить.
EDIT_MEDIA_PREFIX = "edit-media"
EDIT_MEDIA_MAX_BYTES = 8 * 1024 * 1024
EDIT_MUSIC_FILENAME = "edit-music.m4a"


def _own_media_key(user_id: int, key: Any) -> bool:
    return isinstance(key, str) and bool(
        re.fullmatch(rf"{EDIT_MEDIA_PREFIX}/\d{{4}}/\d{{2}}/\d{{2}}/{int(user_id)}/[0-9a-f]{{32}}\.jpg", key)
    )


def _editable(job: Job, *, source_gone: bool = False) -> bool:
    """Можно ли открыть ролик в редакторе сцен: готов, лист сохранён, файлы целы.

    `source_gone` — у версии удалён исходник ИСХОДНОЙ задачи (он лежит у неё, а
    срок хранения у неё истекает раньше): собирать новую версию не из чего.
    """
    status = job.status.value if isinstance(job.status, JobStatus) else str(job.status)
    return (
        getattr(job, "kind", "video") == "video"
        and status == JobStatus.DONE.value
        and bool(getattr(job, "edl", None))
        and getattr(job, "files_purged_at", None) is None
        and not source_gone
    )


async def _edit_context(request: web.Request) -> tuple[Any, Job, Any, JobOptions] | web.Response:
    """Ролик, его лист и опции для редактора — или готовый отказ.

    Исходник версии лежит у исходной задачи (`Job.root_id`): удалён по сроку
    хранения — собирать новую версию не из чего, и сказать об этом надо до
    того, как человек полчаса правил сцены.
    """
    from src.core.edl import EDL

    user = await _db_user(request)
    job = await _own_job(request, request[USER_KEY])
    if job is None:
        return await _fail(request, 404, "api.video_not_found")
    if not _editable(job):
        return await _fail(request, 409, "api.edit_unavailable")
    root_id = getattr(job, "root_id", None)
    if root_id:
        origin = await repo.get_job(root_id)
        if origin is None or origin.files_purged_at is not None:
            return await _fail(request, 410, "api.edit_source_gone")
    try:
        edl = EDL(**job.edl)
    except Exception as e:  # noqa: BLE001 — лист старого формата редактор не откроет
        log.warning("задача %s: лист не читается редактором: %s", job.id, e)
        return await _fail(request, 409, "api.edit_unavailable")
    return user, job, edl, JobOptions.from_stored(job.options)


def _edit_music_catalog(cfg: Settings) -> list[Track]:
    """Только аудиофайлы библиотеки: их же может запросить плеер в редакторе."""
    from src.pipeline.audio_post import MUSIC_SUFFIXES

    if not cfg.audio_post_enabled:
        return []
    root = cfg.music_dir.resolve()
    tracks = []
    for track in load_catalog(cfg):
        path = root / track.file
        if (path.name == track.file and path.suffix.lower() in MUSIC_SUFFIXES
                and path.is_file() and path.resolve().parent == root):
            tracks.append(track)
    return tracks


async def edit_music_preview(request: web.Request) -> web.StreamResponse:
    cfg = request.app[CFG_KEY]
    key = request.match_info["key"]
    track = next((track for track in _edit_music_catalog(cfg) if track.key == key), None)
    if track is None:
        raise web.HTTPNotFound()
    # Это публичные треки каталога, не загруженная пользователем музыка.
    path = cfg.music_dir / track.file
    content_type = "audio/mp4" if path.suffix.lower() == ".m4a" else guess_type(path)[0]
    response = web.FileResponse(path, headers={"X-Content-Type-Options": "nosniff"})
    if content_type is not None:
        response.content_type = content_type
    return response


def _edit_music_dir(cfg: Settings, upload_id: str) -> Path:
    return cfg.work_dir / f"{EDIT_MUSIC_PREFIX}{upload_id}"


def _owned_edit_track(cfg: Settings, upload_id: Any, user_id: int, job_id: uuid.UUID) -> Path | None:
    if not isinstance(upload_id, str) or not _UPLOAD_ID.fullmatch(upload_id):
        return None
    folder = _edit_music_dir(cfg, upload_id)
    try:
        owner = (folder / "owner").read_text(encoding="utf-8")
    except OSError:
        return None
    path = folder / EDIT_MUSIC_FILENAME
    return path if owner == f"{user_id}:{job_id}" and path.is_file() else None


async def _edit_music_input(request: web.Request, *, from_link: bool) -> web.Response:
    from src.pipeline import reel_audio

    cfg = request.app[CFG_KEY]
    got = await _edit_context(request)
    if isinstance(got, web.Response):
        return got
    user, job, _, _ = got
    if user.is_blocked:
        return await _fail(request, 403, "api.blocked")
    link = await _authorized_link(request) if from_link else None
    if isinstance(link, web.Response):
        return link
    if not from_link and request.content_length is not None and request.content_length > reel_audio.REEL_MAX_BYTES:
        return await _fail(request, 413, "api.edit_music_too_big")
    denied = await _music_preflight(request, user.id)
    if denied is not None:
        return denied
    upload_id = uuid.uuid4().hex
    folder = _edit_music_dir(cfg, upload_id)
    folder.mkdir()
    raw, audio = folder / "input.bin", folder / EDIT_MUSIC_FILENAME
    owner = folder / "owner"
    try:
        if from_link:
            async with _fetch_gate:
                track = await reel_audio.fetch_file_audio(link.url, folder, authorized_only=True)
                raw = track.path
                duration = await _normalize_music(cfg, raw, audio)
        else:
            too_large = await _read_audio_upload(request, raw)
            if too_large is not None:
                return too_large
            async with _fetch_gate:
                duration = await _normalize_music(cfg, raw, audio)
        if duration is None:
            return await _fail(request, 415, "api.edit_music_bad_file")
        owner.write_text(f"{user.id}:{job.id}", encoding="utf-8")
    except reel_audio.ReelAudioError as exc:
        return await _fail(request, _MUSIC_STATUS.get(exc.code, 503), f"music.{exc.code}")
    finally:
        raw.unlink(missing_ok=True)
        if not owner.is_file():
            shutil.rmtree(folder, ignore_errors=True)
    token = media_token(f"music-upload:{upload_id}", cfg.bot_token)
    return web.json_response({"id": upload_id, "url": f"/music-upload/{upload_id}.m4a?t={token}",
                              "duration": duration})


async def edit_music_upload(request: web.Request) -> web.Response:
    return await _edit_music_input(request, from_link=False)


async def edit_music_link(request: web.Request) -> web.Response:
    return await _edit_music_input(request, from_link=True)


async def edit_music_uploaded_preview(request: web.Request) -> web.StreamResponse:
    cfg = request.app[CFG_KEY]
    upload_id = request.match_info["upload_id"]
    if not _UPLOAD_ID.fullmatch(upload_id) or not check_media_token(
        f"music-upload:{upload_id}", request.query.get("t", ""), cfg.bot_token,
    ):
        raise web.HTTPForbidden()
    return _private_music_file(_edit_music_dir(cfg, upload_id) / EDIT_MUSIC_FILENAME)


def _private_music_file(path: Path) -> web.FileResponse:
    return web.FileResponse(path, headers={"Content-Type": "audio/mp4", "Cache-Control": "private, no-store"})


async def edit_music_saved_preview(request: web.Request) -> web.StreamResponse:
    cfg = request.app[CFG_KEY]
    job_id = request.match_info["job_id"]
    if not check_media_token(f"edit-music:{job_id}", request.query.get("t", ""), cfg.bot_token):
        raise web.HTTPForbidden()
    job = await repo.get_job(job_id)
    key = getattr(job, "music_key", None)
    if not key or Path(key).name not in (EDIT_MUSIC_FILENAME, "music.m4a") or job.files_purged_at is not None:
        raise web.HTTPNotFound()
    cache = cfg.work_dir / "media-cache" / f"{job.id}.music.m4a"
    if not cache.is_file():
        part = cache.with_suffix(f".{uuid.uuid4().hex}.part")
        try:
            await storage.download(key, part)
            part.replace(cache)
        except FileNotFoundError:
            raise web.HTTPNotFound() from None
        finally:
            part.unlink(missing_ok=True)
    return _private_music_file(cache)


async def job_scenes(request: web.Request) -> web.Response:
    """Сцены ролика для редактора: текст, слова, место и размер текста, картинка."""
    from src.core.edit import MAX_SCENE_PHOTOS, MAX_SCENE_TEXT, MAX_TITLE, layouts_of, music_of, scenes_of

    cfg = request.app[CFG_KEY]
    got = await _edit_context(request)
    if isinstance(got, web.Response):
        return got
    user, job, edl, options = got
    lang = lang_of(user)
    tracks = _edit_music_catalog(cfg)
    music = music_of(edl)
    if music is not None and music["source"] == "asset":
        music["track"] = next((t.key for t in tracks if t.file == edl.music.track), None)
    music_key = getattr(job, "music_key", None)
    if music is not None and music["source"] == "reel" and music_key and Path(music_key).name in (EDIT_MUSIC_FILENAME, "music.m4a"):
        token = media_token(f"edit-music:{job.id}", cfg.bot_token)
        music["upload_url"] = f"/media/{job.id}.music.m4a?t={token}"
    strip = None
    if job.result_key and job.result_duration:
        # Лента кадров для «Вырезать»: сетка спрайта считается здесь, сам
        # спрайт снимает `strip` по первому запросу.
        step, cols, count = strip_grid(float(job.result_duration))
        strip = {
            "url": f"/media/{job.id}.strip.jpg?t={media_token(str(job.id), cfg.bot_token)}",
            "step": step, "cols": cols, "count": count, "w": STRIP_W, "h": STRIP_H,
        }
    return web.json_response(
        {
            "job": _job_view(job, live=None, secret=cfg.bot_token, lang=lang, cfg=cfg,
                             clean_unlocked=await repo.clean_export_unlocked(user.id)),
            "scenes": scenes_of(edl, apply_cuts=options.cut),
            # Смены раскладки кадра (смена фона, доска, телефон) — их можно убрать.
            "layouts": layouts_of(edl, apply_cuts=options.cut),
            "music": music,
            "music_upload": cfg.audio_post_enabled,
            "music_auto": bool(tracks),
            "music_catalog": [
                {"key": t.key, "title": t.title or t.key, "url": f"/music-preview/{t.key}"}
                for t in tracks
            ],
            "grade": options.grade,
            "strip": strip,
            # Длина того же таймлайна, на котором стоят сцены: ролик «без
            # нарезки» идёт целиком, и сумма резов здесь была бы короче видео.
            "duration": round(float(edl.out_duration if options.cut else edl.source_duration), 2),
            "preset": job.preset,
            "accent": options.accent,
            "title": edl.title,
            # Сколько спишется за сборку версии; владельцу и в бесплатном режиме — ноль.
            "cost": cfg.tokens_per_edit if cfg.charges(is_admin=user.is_admin) else 0,
            "limits": {"text": MAX_SCENE_TEXT, "title": MAX_TITLE, "photos": MAX_SCENE_PHOTOS},
        }
    )


def _photo_thumb(path: Path) -> str:
    """Маленькое превью для списка фото, без повторной загрузки оригинала на телефон."""
    from PIL import Image

    with Image.open(path) as img:
        img.draft("RGB", (128, 128))
        img.thumbnail((128, 128))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


async def edit_media_preview(request: web.Request) -> web.Response:
    """Превью при повторном открытии собранной версии. Только свои фото."""
    key = request.query.get("key")
    if not key or not _own_media_key(request[USER_KEY].id, key):
        raise web.HTTPNotFound()
    folder = Path(request.app[CFG_KEY].work_dir) / "edit-media-in"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uuid.uuid4().hex}.jpg"
    try:
        await storage.download(key, path)
        thumb = await asyncio.to_thread(_photo_thumb, path)
    except (OSError, ValueError):
        raise web.HTTPNotFound() from None
    finally:
        path.unlink(missing_ok=True)
    return web.json_response({"thumb": thumb})


async def edit_media(request: web.Request) -> web.Response:
    """Своя картинка для сцены. Тело запроса — сам файл; ответ — ключ для правок.

    Картинка здесь же приводится к JPEG: так сервер убеждается, что это
    картинка, а не что угодно с расширением `.jpg`, и в хранилище не лежат
    десятимегабайтные оригиналы.
    """
    from src.pipeline.reedit import _normalise_picture

    cfg = request.app[CFG_KEY]
    user: WebAppUser = request[USER_KEY]
    body = await request.read()
    if not body or len(body) > EDIT_MEDIA_MAX_BYTES:
        return await _fail(request, 413 if body else 400, "api.media_bad")
    folder = Path(cfg.work_dir) / "edit-media-in"
    folder.mkdir(parents=True, exist_ok=True)
    name = uuid.uuid4().hex
    raw, out = folder / f"{name}.src", folder / f"{name}.jpg"
    try:
        raw.write_bytes(body)
        try:
            aspect = await asyncio.to_thread(_normalise_picture, raw, out)
        except Exception:  # noqa: BLE001 — не картинка или битый файл
            return await _fail(request, 415, "api.media_bad")
        day = datetime.now(timezone.utc).strftime("%Y/%m/%d")
        key = f"{EDIT_MEDIA_PREFIX}/{day}/{user.id}/{name}.jpg"
        thumb = await asyncio.to_thread(_photo_thumb, out)
        await storage.upload(out, key, content_type="image/jpeg")
    finally:
        raw.unlink(missing_ok=True)
        out.unlink(missing_ok=True)
    return web.json_response({"key": key, "aspect": round(aspect, 4), "thumb": thumb})


async def job_edit(request: web.Request) -> web.Response:
    """«Собрать»: правки редактора → новая версия ролика.

    Версия — обычная задача: со своей полосой в приложении, возвратом токенов
    при сбое и доставкой в чат. От ролика её отличают правленый лист, ссылка на
    исходную задачу (`root_id`) и цена (`TOKENS_PER_EDIT`).
    """
    from src.core.edit import EditError, apply_edits, changed
    from src.core.edl import Music
    from src.pipeline.audio_post import REEL_DUCK_DB
    from src.pipeline.music import auto_music_spec

    cfg = request.app[CFG_KEY]
    bot = request.app[BOT_KEY]
    got = await _edit_context(request)
    if isinstance(got, web.Response):
        return got
    user, job, edl, options = got
    lang = lang_of(user)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return await _fail(request, 400, "api.edit_bad")

    # Каждая попытка сборки — в журнал: без этого «нажал „Собрать“, ничего не
    # произошло» нечем отличить от запроса, который до сервера не дошёл.
    asked = body.get("edits") if isinstance(body.get("edits"), dict) else {}
    log.info(
        "редактор: человек %s собирает версию ролика %s — сцен с правками %d, вырезано кусков %d, "
        "стиль %s, цвет %s, цветокоррекция %s, трек %s, громкость %s, убрано оформлений %d",
        user.id, job.id, len(asked.get("scenes") or {}),
        len(asked.get("trim") or []) if isinstance(asked.get("trim"), list) else 0,
        body.get("preset"), body.get("accent"), body.get("grade"), asked.get("music_track"), asked.get("music"),
        len(asked.get("drop_layouts") or []) if isinstance(asked.get("drop_layouts"), list) else 0,
    )
    asked_preset, asked_accent = body.get("preset"), body.get("accent")
    preset = asked_preset if isinstance(asked_preset, str) and asked_preset in available() else job.preset
    accent = asked_accent if isinstance(asked_accent, str) and asked_accent in ACCENTS else options.accent
    music_track = None
    uploaded = None
    if "music_auto" in asked and asked["music_auto"] is not True:
        return await _fail(request, 400, "api.edit_bad")
    if sum(k in asked for k in ("music_auto", "music_track", "music_upload")) > 1:
        return await _fail(request, 400, "api.edit_bad")
    if asked.get("music_auto"):
        if not cfg.audio_post_enabled:
            return await _fail(request, 400, "api.edit_music_unavailable")
        music_track = auto_music_spec(edl, cfg=cfg, preset=load_preset(preset))
        if music_track is None:
            return await _fail(request, 400, "api.edit_music_unavailable")
    if "music_upload" in asked:
        if not cfg.audio_post_enabled or "music_track" in asked:
            return await _fail(request, 400, "api.edit_bad")
        uploaded = _owned_edit_track(cfg, asked["music_upload"], user.id, job.id)
        if uploaded is None:
            return await _fail(request, 400, "api.edit_music_reupload")
        music_track = Music(source="reel", track="reel", gain_db=0, duck_db=REEL_DUCK_DB)
    if "music_track" in asked:
        key = asked["music_track"]
        track = next((track for track in _edit_music_catalog(cfg) if track.key == key), None)
        if track is None:
            return await _fail(request, 400, "api.edit_music_unavailable")
        music_track = music_spec(track, target_lufs=load_preset(preset).audio.target_lufs)
    # Слова исходного ролика: исправления прошлых версий тоже расходятся по
    # надписям (`core/edit._spread_fixes`).
    origin_words = None
    root_id = getattr(job, "root_id", None)
    if root_id:
        from src.core.edl import Word

        origin = await repo.get_job(root_id)
        raw = (getattr(origin, "edl", None) or {}).get("words") if origin is not None else None
        if isinstance(raw, list):
            with contextlib.suppress(Exception):  # старый лист — просто без истории
                origin_words = [Word(**w) for w in raw]
    try:
        new, cut_on = apply_edits(
            edl, body.get("edits") or {}, apply_cuts=options.cut,
            origin=origin_words, music_track=music_track,
        )
    except EditError as e:
        log.warning("редактор: правки ролика %s отклонены (%s): %s", job.id, e.code, e)
        return await _fail(request, 400, f"api.{e.code}")
    # Картинки: либо те, что уже были в листе, либо загруженные этим человеком.
    known = {key for b in edl.broll for key in b.photo_keys}
    for item in new.broll:
        if any(key not in known and not _own_media_key(user.id, key) for key in item.photo_keys):
            return await _fail(request, 400, "api.edit_bad")

    # Цветокоррекция включается и выключается и после сборки (Кирилл 11.12.2026).
    grade = body["grade"] if isinstance(body.get("grade"), bool) else options.grade
    if uploaded is None and not changed(edl, new) and preset == job.preset and accent == options.accent and grade == options.grade:
        log.warning("редактор: в правках ролика %s ничего не меняется: %s", job.id, json.dumps(asked, ensure_ascii=False)[:400])
        return await _fail(request, 400, "api.edit_nothing")
    new.preset = preset
    fresh = options.model_copy(update={
        "cut": cut_on, "accent": accent, "grade": grade,
        "music": new.music is not None and new.music.source == "asset",
        "music_volume": new.music.volume if new.music is not None else None,
    })

    gate = await _new_job_gate(request, user, cfg)
    if gate is not None:
        return gate

    music_key = None
    previous_key = getattr(job, "music_key", None)
    keep_upload = (previous_key and Path(previous_key).name in (EDIT_MUSIC_FILENAME, "music.m4a")
                   and new.music is not None and new.music.source == "reel")
    if uploaded is not None or keep_upload:
        # У каждой версии свой объект: уборка одной не удалит музыку другой.
        music_key = storage.key_for(SOURCES, uuid.uuid4().hex, EDIT_MUSIC_FILENAME)
        try:
            if uploaded is not None:
                await storage.upload(uploaded, music_key, content_type="audio/mp4")
            else:
                with tempfile.TemporaryDirectory(dir=cfg.work_dir) as folder:
                    copied = Path(folder) / EDIT_MUSIC_FILENAME
                    await storage.download(previous_key, copied)
                    await storage.upload(copied, music_key, content_type="audio/mp4")
        except Exception:
            log.exception("редактор: не удалось сохранить музыку для версии %s", job.id)
            return await _fail(request, 503, "api.edit_music_reupload")
    root = getattr(job, "root_id", None) or job.id
    try:
        made = await repo.create_job(
            user.id,
            source_file_id=None,
            source_key=None,
            source_size=None,
            preset=preset,
            chat_id=user.id,
            options=fresh.model_dump(),
            charge=cfg.charges(is_admin=user.is_admin) and cfg.tokens_per_edit > 0,
            cost=cfg.tokens_per_edit,
            queue_limit=cfg.queue_max_size,
            root_id=root,
            version=None,  # номер считает база, в той же транзакции
            edl=json.loads(new.model_dump_json()),
            source_duration=job.source_duration,
            music_key=music_key,
        )
    except (repo.QueueFull, repo.InsufficientBalance) as exc:
        if music_key is not None:
            with contextlib.suppress(Exception):
                await storage.delete(music_key)
        if isinstance(exc, repo.QueueFull):
            return await _fail(request, 503, "video.queue_full")
        log.warning("редактор: человеку %s не хватило токенов на версию ролика %s", user.id, job.id)
        return await _fail(request, 402, "api.no_balance_edit", extra={"balance": user.balance})
    version = int(getattr(made, "version", None) or 2)
    log.info("редактор: версия %d ролика %s — задача %s", version, root, made.id)

    try:
        await enqueue_processing(made.id)
    except SubmissionError:
        return await _fail(request, 500, "api.enqueue_failed")

    await _notify_queued_job(bot, made, user.id, t("video.accepted_edit", lang, n=version), preset)
    latest = await repo.get_job(made.id)
    return web.json_response(
        {"job": _job_view(latest or made, live=None, secret=cfg.bot_token, lang=lang, cfg=cfg)}
    )


# ------------------------------------------------------------------ WATA

WATA_KEY = web.AppKey("wata", object)
# Не больше стольких ссылок на человека за окно: каждая — настоящий заказ в
# WATA и работа для фонового опроса.
WATA_ORDERS_PER_WINDOW = 5
WATA_ORDER_WINDOW = timedelta(minutes=10)
# Заказ с истёкшей ссылкой опрашивается раз в столько проходов (≈17 минут при
# 50 с): поздняя оплата должна дойти, но неделя брошенных заказов не должна
# раздувать каждый запрос.
WATA_SLOW_EVERY = 20
# Транзакции ищутся с запасом раньше самого старого заказа: часы WATA и наши
# могут разойтись.
WATA_CLOCK_SLACK = timedelta(minutes=5)
# Замок на человека вокруг «посчитать заказы → записать новый». Без него
# десять запросов разом проходили проверку лимита до первой записи. Приложение
# — один процесс (служба reelbot-bot), поэтому замка в памяти достаточно.
WATA_LOCKS_KEY = web.AppKey("wata_locks", dict)


async def _wata_return_url(request: web.Request) -> str:
    cfg = request.app[CFG_KEY]
    if cfg.wata_return_url.strip():
        return cfg.wata_return_url.strip()
    me = await request.app[BOT_KEY].me()
    return f"https://t.me/{me.username}"


async def wata_order(request: web.Request) -> web.Response:
    """Пакет → заказ у нас → одноразовая ссылка WATA → адрес оплаты.

    Сумма — только из пакета на сервере; клиент присылает лишь «какой пакет».
    Оплату подтверждает фоновый опрос по транзакциям WATA (`wata_poll_once`).
    """
    cfg = request.app[CFG_KEY]
    user: WebAppUser = request[USER_KEY]
    client = request.app.get(WATA_KEY)
    db_user = await _db_user(request)
    lang = lang_of(db_user)
    request[LANG_KEY] = lang
    if db_user.is_blocked:
        return await _fail(request, 403, "api.blocked")
    try:
        body = await request.json()
        tokens = int(body.get("tokens"))
    except (TypeError, ValueError, AttributeError):
        return await _fail(request, 400, "api.no_package")
    package = starter_package() if tokens == STARTER_TOKENS else cfg.package(tokens)
    if package is None or not package.rub:
        return await _fail(request, 400, "api.unknown_package")
    if client is None:
        return await _fail(request, 400, "api.unknown_method")
    amount = package.rub * 100
    lock = request.app[WATA_LOCKS_KEY].setdefault(user.id, asyncio.Lock())
    async with lock:
        since = datetime.now(timezone.utc) - WATA_ORDER_WINDOW
        if await repo.count_wata_orders(user.id, since=since) >= WATA_ORDERS_PER_WINDOW:
            return await _fail(request, 429, "api.too_many_orders")
        try:
            create = repo.create_starter_wata_order if tokens == STARTER_TOKENS else repo.create_wata_order
            order = await create(user_id=user.id, tokens=package.tokens, rub=package.rub, amount_minor=amount)
        except repo.StarterUnavailable as e:
            return await _fail(request, 409, e.reason, extra={"code": e.reason})
    request.setdefault(ACTIVITY_KEY, {})["reference_id"] = order.id
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=cfg.wata_link_minutes)
    try:
        link = await client.create_link(
            order_id=str(order.id), amount_minor=amount,
            description=f"{cfg.brand_name}: {tokens_text(package.tokens, lang)}",
            return_url=await _wata_return_url(request), expires_at=expires_at,
        )
    except wata_mod.WataError as e:
        if tokens == STARTER_TOKENS:
            await repo.set_wata_status(order.id, "link_failed")
        log.warning("wata: ссылка для %s не создана (%s токенов): %s", user.id, tokens, e)
        # 503, а не 502: на 502 Cloudflare отдаёт свою страницу, и человек видел
        # бы «HTTP 502» вместо нашего текста.
        return await _fail(request, 503, "api.pay_failed")
    await repo.set_wata_link(order.id, link.link_id, expires_at)
    log.info("wata: заказ %s — %d токенов, %d ₽", order.id, package.tokens, package.rub)
    return web.json_response({"order_id": str(order.id), "url": link.url,
                              "tokens": package.tokens, "expires_at": expires_at.isoformat(),
                              "server_now": datetime.now(timezone.utc).isoformat()})


async def wata_order_status(request: web.Request) -> web.Response:
    """Статус заказа из нашей базы. WATA здесь не спрашивается: её GET — раз в
    45 секунд на адрес, и опрос за всех ведёт фон (`wata_poll_once`)."""
    from src.payments import orders

    user: WebAppUser = request[USER_KEY]
    raw = request.match_info["order_id"]
    try:
        uuid.UUID(raw)
    except ValueError:
        return await _fail(request, 404, "api.order_not_found")
    order = await repo.get_wata_order(raw)
    if order is None or order.user_id != user.id:
        return await _fail(request, 404, "api.order_not_found")
    now = datetime.now(timezone.utc)
    final = orders.is_final(order) or order.status == "link_failed"
    return web.json_response({
        "status": order.status, "final": final, "credited": order.credited,
        "tokens": order.tokens,
        "expires_at": order.expires_at.isoformat() if order.expires_at else None,
        "server_now": now.isoformat(),
        "link_open": bool(order.link_id and order.expires_at and order.expires_at > now
                          and not final and order.status in ("created", "pending", "declined")),
    })


async def _notify_credit(bot: Any, got: Any) -> None:
    """Сообщение в чат о зачислении. Деньги уже на месте — это только весть."""
    try:
        db_user = await repo.get_user(got.user_id)
        lang = lang_of(db_user) if db_user else "ru"
        await bot.send_message(got.user_id, t(
            "pay.credited", lang, tokens=tokens_text(got.tokens, lang),
            balance=tokens_text(db_user.balance if db_user else got.tokens, lang),
        ))
    except Exception as e:  # noqa: BLE001
        log.info("wata: весть о зачислении %s не ушла: %s", got.user_id, e)


async def wata_poll_once(app: web.Application, *, pass_no: int = 0) -> int:
    """Один проход фонового опроса: один список транзакций WATA на все открытые
    заказы. → сколько зачислено.

    Заказы с живой ссылкой — каждый проход; с истёкшей — раз в
    `WATA_SLOW_EVERY` проходов, до `wata_order_hours`. Нет открытых заказов —
    нет и запроса к WATA.
    """
    from src.payments import orders

    cfg = app[CFG_KEY]
    client = app.get(WATA_KEY)
    if client is None:
        return 0
    now = datetime.now(timezone.utc)
    if pass_no % WATA_SLOW_EVERY == 0:
        since = now - timedelta(hours=cfg.wata_order_hours)
    else:
        since = now - timedelta(minutes=cfg.wata_link_minutes) - orders.EXPIRY_GRACE
    open_orders = await repo.wata_orders_to_check(since=since)
    if not open_orders:
        return 0
    try:
        transactions = await client.transactions(
            since=min(o.created_at for o in open_orders) - WATA_CLOCK_SLACK)
    except wata_mod.WataError as e:
        log.warning("wata: транзакции не получены: %s", e)
        return 0
    credited = 0
    for order in open_orders:
        try:
            got = await orders.settle(order, transactions, now=now)
        except Exception:  # noqa: BLE001 — один битый заказ не должен стопорить остальные
            log.exception("wata: разбор заказа %s упал", order.id)
            continue
        if got.credited:
            credited += 1
            await _notify_credit(app[BOT_KEY], got)
            from src.bot.handlers.payments import thank_referrer  # отложенно: хендлеры тянут весь бот

            await thank_referrer(app[BOT_KEY], f"wata:{order.id}")
    return credited


async def _wata_lifecycle(app: web.Application):
    """Клиент WATA и фоновый опрос живут столько же, сколько приложение."""
    cfg = app[CFG_KEY]
    task = None
    if WATA_KEY not in app and wata_mod.enabled(cfg):
        app[WATA_KEY] = wata_mod.WataClient.from_settings(cfg)
    if WATA_KEY in app and cfg.wata_poll_s > 0:
        async def loop() -> None:
            pass_no = 0
            while True:
                await asyncio.sleep(cfg.wata_poll_s)
                try:
                    await wata_poll_once(app, pass_no=pass_no)
                except Exception:  # noqa: BLE001
                    log.exception("wata: проход опроса упал")
                pass_no += 1

        task = asyncio.create_task(loop())
    yield
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    client = app.get(WATA_KEY)
    if client is not None and hasattr(client, "aclose"):
        await client.aclose()


async def invoice(request: web.Request) -> web.Response:
    cfg = request.app[CFG_KEY]
    bot = request.app[BOT_KEY]
    db_user = await _db_user(request)
    lang = lang_of(db_user)
    request[LANG_KEY] = lang
    if db_user.is_blocked:
        return await _fail(request, 403, "api.blocked")
    body = await request.json()
    try:
        tokens = int(body.get("tokens"))
    except (TypeError, ValueError):
        return await _fail(request, 400, "api.no_package")
    package = starter_package() if tokens == STARTER_TOKENS else cfg.package(tokens)
    if tokens == STARTER_TOKENS:
        reason = await repo.starter_checkout_reason(db_user.id)
        if reason:
            return await _fail(request, 409, reason, extra={"code": reason})
    if package is None:
        return await _fail(request, 400, "api.unknown_package")
    amount = tokens_text(tokens, lang)
    link = await bot.create_invoice_link(
        title=t("pay.invoice_title", lang, tokens=amount),
        description=t("pay.invoice_description", lang),
        payload=f"tokens:{tokens}",
        currency="XTR",
        prices=[LabeledPrice(label=t("pay.invoice_label", lang, tokens=amount), amount=package.stars)],
    )
    return web.json_response({"link": link})


async def save_settings(request: web.Request) -> web.Response:
    """Выбор шага оформления без видео: сам ролик придёт в чат с ботом.

    Видео из чата Telegram заливает сам, в том числе свёрнутым, а приложение
    так не умеет: iOS замораживает WebView, и загрузка встаёт до возвращения.
    Ролик из чата берёт запомненные тему, цвет и переключатели (`handlers/video.py`)
    — их здесь и запоминаем, той же записью, что при запуске монтажа из приложения.
    """
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return await _fail(request, 400, "api.unknown_style")
    preset = str(body.get("preset") or "")
    if preset not in available():
        return await _fail(request, 400, "api.unknown_style")
    requested_options = body.get("options") or {}
    if not isinstance(requested_options, dict):
        return await _fail(request, 400, "api.edit_bad")
    volume = requested_options.get("music_volume")
    if volume is not None and (type(volume) is not int or not 0 <= volume <= 100):
        return await _fail(request, 400, "api.edit_bad")
    options = JobOptions.for_new_job(requested_options)
    user = await _db_user(request)
    await repo.set_user_preset(user.id, preset)
    await repo.set_user_settings(user.id, accent=options.accent, font=options.font, **options.remembered())
    return web.json_response({"ok": True})


# Ролик по описанию: каждый разбор — платный вызов модели (доли цента), поэтому
# их не больше стольких в час на человека. Счёт — в памяти процесса: после
# перезапуска он обнуляется, и это не страшно.
WISH_PER_HOUR = 10
WISH_KEY = web.AppKey("wish_calls", dict)


def _wish_allowed(calls: dict[int, list[float]], user_id: int, *, now: float | None = None) -> bool:
    """Можно ли этому человеку ещё один разбор; если да — он записан."""
    now = time.time() if now is None else now
    recent = [at for at in calls.get(user_id, []) if now - at < 3600]
    if len(recent) >= WISH_PER_HOUR:
        calls[user_id] = recent
        return False
    recent.append(now)
    calls[user_id] = recent
    return True


async def read_wish(request: web.Request) -> web.Response:
    """«Опишите ролик»: текст человека → настройки, которые приложение покажет.

    Ничего не сохраняет и ничего не списывает: приложение переставляет галочки,
    тему и цвет у себя, человек видит «понял так» и правит руками, если нужно.
    В задачу настройки попадут обычным путём — вместе с загрузкой.
    """
    from src.core.wish import WISH_MAX, clean_text, summary
    from src.llm.client import LLMClient
    from src.pipeline.wish import understand

    cfg = request.app[CFG_KEY]
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return await _fail(request, 400, "api.wish_empty")
    text = clean_text(body.get("text"), WISH_MAX)
    if not text:
        return await _fail(request, 400, "api.wish_empty")
    user = await _db_user(request)
    lang = lang_of(user)
    request[LANG_KEY] = lang
    if user.is_blocked:
        return await _fail(request, 403, "api.blocked")
    presets = available()
    preset = str(body.get("preset") or "")
    if preset not in presets:
        return await _fail(request, 400, "api.unknown_style")
    # Пожелание прошлого разбора в новый не идёт: описание заменяет его целиком.
    current = JobOptions.for_new_job(body.get("options") or {}).model_copy(update={"wish": ""})
    if not _wish_allowed(request.app[WISH_KEY], user.id):
        return await _fail(request, 429, "api.wish_limit")

    llm = LLMClient(cfg=cfg)
    try:
        got = await understand(
            text, llm=llm, current=current, preset=preset, presets=presets,
            switches=["cut", *available_switches(cfg)], cfg=cfg,
        )
    finally:
        await llm.aclose()
    if got is None:
        return await _fail(request, 502, "api.wish_failed")
    options = got.options(current)
    return web.json_response(
        {
            "options": options.model_dump(),
            "preset": got.preset or preset,
            "accent": options.accent,
            "wish": got.note,
            "summary": summary(got, lang),
            "unsupported": got.refused(lang),
        }
    )


async def set_language(request: web.Request) -> web.Response:
    """Смена языка из приложения. Тот же выбор, что кнопками в чате, — и кнопка меню тоже."""
    from src.bot.handlers.common import apply_menu_button

    body = await request.json()
    lang = str(body.get("lang") or "")
    if lang not in LANGS:
        return _json_error(400, "lang")
    user = await _db_user(request)
    await repo.set_user_lang(user.id, lang)
    await apply_menu_button(request.app[BOT_KEY], user.id, lang)
    return web.json_response({"lang": lang})


# ------------------------------------------------------------------ медиа и статика


def _browser_lang(request: web.Request) -> str:
    # У плеера и шрифта нет подписи Telegram, а значит и пользователя — только браузер.
    return "ru" if request.headers.get("Accept-Language", "").lower().startswith("ru") else "en"


async def _stream_s3_video(request: web.Request, key: str, headers: dict[str, str]) -> web.StreamResponse:
    # Подписанный адрес используется только сервером: доступ к мастеру по-прежнему
    # проверяет Mini App, а S3 может находиться в закрытой сети.
    passthrough = {name: request.headers[name] for name in (
        "Range", "If-Range", "If-Match", "If-None-Match", "If-Modified-Since", "If-Unmodified-Since",
    ) if name in request.headers}
    timeout = ClientTimeout(total=None, sock_connect=10, sock_read=60)
    async with ClientSession(timeout=timeout, auto_decompress=False) as session:
        try:
            url = await storage.presigned_url(key, expires=60, head=request.method == "HEAD")
            upstream = await session.request(request.method, URL(url, encoded=True),
                                             headers=passthrough, allow_redirects=False)
        except (BotoCoreError, S3ClientError, ClientError, TimeoutError) as exc:
            log.warning("плеер: хранилище не ответило (%s)", type(exc).__name__)
            return web.Response(status=502, headers=headers)
        async with upstream:
            if upstream.status in {403, 404}:
                return _json_error(404, t("api.video_not_found", _browser_lang(request)))
            for name in ("ETag", "Last-Modified", "Content-Range", "Accept-Ranges"):
                if name in upstream.headers:
                    headers[name] = upstream.headers[name]
            if upstream.status in {304, 412, 416}:
                return web.Response(status=upstream.status, headers=headers)
            if upstream.status not in {200, 206}:
                log.warning("плеер: хранилище ответило HTTP %d", upstream.status)
                return web.Response(status=502, headers=headers)

            headers["Content-Type"] = "video/mp4"
            for name in ("Content-Length", "Content-Encoding"):
                if name in upstream.headers:
                    headers[name] = upstream.headers[name]
            response = web.StreamResponse(status=upstream.status, headers=headers)
            await response.prepare(request)
            async for chunk in upstream.content.iter_chunked(256 * 1024):
                await response.write(chunk)
            return response


async def media(request: web.Request) -> web.StreamResponse:
    """Готовый ролик для плеера с Range без копии мастера из local/S3."""
    cfg = request.app[CFG_KEY]
    job_id = request.match_info["job_id"]
    if not check_media_token(job_id, request.query.get("t", ""), cfg.bot_token):
        return _json_error(403, t("api.link_expired", _browser_lang(request)))
    try:
        job = await repo.get_job(job_id)
    except ValueError:
        job = None
    if (job is None or not job.result_key or job.files_purged_at is not None
            or getattr(job, "kind", "video") == "cover"):
        return _json_error(404, t("api.video_not_found", _browser_lang(request)))
    # Media URLs are signed bearer links. Even a forged variant=clean or old
    # signed URL must not expose the original until the owner's paid entitlement.
    clean = await repo.clean_export_unlocked(job.user_id) and request.query.get("v") != "trial"
    headers = {"Cache-Control": "private, no-store"}
    if request.query.get("dl"):
        suffix = "" if clean else "-trial"
        headers["Content-Disposition"] = f'attachment; filename="ClipLy-{str(job.id)[:8]}{suffix}.mp4"'

    if not clean:
        try:
            return web.FileResponse(await trial_preview.ensure_preview(job.result_key, cfg), headers=headers)
        except Exception as exc:
            log.warning("trial preview could not be generated for job %s: %s", job.id, type(exc).__name__)
            await audit.record(user_id=job.user_id, source="webapp", action="trial_preview_failed",
                               outcome="failed", reference_id=job.id,
                               error_code="render_disk_full" if isinstance(exc, OSError) and exc.errno == 28 else "trial_preview_failed")
            return _json_error(503, t("api.trial_unavailable", _browser_lang(request)))
    if not isinstance(storage, LocalStorage):
        return await _stream_s3_video(request, job.result_key, headers)
    if not isinstance(storage, RemoteStorage):
        return web.FileResponse(storage._path(job.result_key), headers=headers)

    # Режим rsync используется на удалённом воркере: у него нет прямого Range.
    cache = Path(cfg.work_dir) / "media-cache" / f"{job.id}.mp4"
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        part = cache.with_suffix(f".{uuid.uuid4().hex}.part")
        try:
            await storage.download(job.result_key, part)
            part.replace(cache)
        finally:
            part.unlink(missing_ok=True)
    return web.FileResponse(cache, headers=headers)


# Кадры снимаются по одному: список роликов просит их пачкой, а ffmpeg на
# каждый запрос разом — это пик по процессору рядом с идущим монтажом.
THUMB_LOCK_KEY = web.AppKey("thumb_lock", asyncio.Lock)
# Ширина миниатюры: строка списка показывает её в 44 px, макет «Студии» — в
# ~110; 240 хватает обоим на экранах с тройной плотностью.
THUMB_WIDTH = 240


async def thumb(request: web.Request) -> web.StreamResponse:
    """Кадр готового ролика — миниатюра в списках приложения.

    Кадр снимается один раз и лежит рядом с копией ролика в `media-cache`
    (ту папку чистит воркер). Сам ролик ради кадра в кеш НЕ кладётся: список
    из тридцати роликов иначе удвоил бы их место на диске — берём копию во
    временный файл и сразу удаляем.
    """
    cfg = request.app[CFG_KEY]
    job_id = request.match_info["job_id"]
    if not check_media_token(job_id, request.query.get("t", ""), cfg.bot_token):
        return _json_error(403, t("api.link_expired", _browser_lang(request)))
    try:
        job = await repo.get_job(job_id)
    except ValueError:
        job = None
    if job is None or not job.result_key or job.files_purged_at is not None:
        return _json_error(404, t("api.video_not_found", _browser_lang(request)))
    folder = Path(cfg.work_dir) / "media-cache"
    cache = folder / f"{job.id}.jpg"
    if not cache.exists():
        async with request.app[THUMB_LOCK_KEY]:
            if not cache.exists():
                try:
                    await _grab_frame(job, folder, cache)
                except Exception as e:  # noqa: BLE001 — без кадра строка покажет значок
                    log.warning("задача %s: кадр для миниатюры не снялся: %s", job.id, e)
                    return _json_error(404, t("api.video_not_found", _browser_lang(request)))
    return web.FileResponse(cache, headers={"Cache-Control": "private, max-age=86400"})


# Лента кадров редактора («Вырезать», как в CapCut): кадр ролика на каждый шаг
# времени, все в одном JPEG сеткой `cols` в ряд. Кадров не больше STRIP_MAX —
# у длинного ролика шаг растёт; не меньше STRIP_STEP_MIN с между кадрами.
STRIP_W, STRIP_H = 54, 96
STRIP_COLS = 20
STRIP_MAX = 240
STRIP_STEP_MIN = 0.5


def strip_grid(duration: float) -> tuple[float, int, int]:
    """Шаг между кадрами ленты (с), кадров в ряду спрайта и всего кадров."""
    step = max(STRIP_STEP_MIN, math.ceil(max(0.0, duration) / STRIP_MAX * 2) / 2)
    count = max(1, math.ceil(max(0.0, duration) / step))
    return step, min(STRIP_COLS, count), count


async def strip(request: web.Request) -> web.StreamResponse:
    """Лента кадров ролика для «Вырезать». Снимается один раз, лежит в `media-cache`."""
    cfg = request.app[CFG_KEY]
    job_id = request.match_info["job_id"]
    if not check_media_token(job_id, request.query.get("t", ""), cfg.bot_token):
        return _json_error(403, t("api.link_expired", _browser_lang(request)))
    try:
        job = await repo.get_job(job_id)
    except ValueError:
        job = None
    if (job is None or not job.result_key or not job.result_duration
            or job.files_purged_at is not None or getattr(job, "kind", "video") == "cover"):
        return _json_error(404, t("api.video_not_found", _browser_lang(request)))
    folder = Path(cfg.work_dir) / "media-cache"
    cache = folder / f"{job.id}.strip.jpg"
    if not cache.exists():
        async with request.app[THUMB_LOCK_KEY]:
            if not cache.exists():
                try:
                    await _grab_strip(job, folder, cache)
                except Exception as e:  # noqa: BLE001 — без ленты шкала останется серой
                    log.warning("задача %s: лента кадров не снялась: %s", job.id, e)
                    return _json_error(404, t("api.video_not_found", _browser_lang(request)))
    return web.FileResponse(cache, headers={"Cache-Control": "private, max-age=86400"})


async def _grab_strip(job: Job, folder: Path, cache: Path) -> None:
    from src.core.proc import affmpeg

    step, cols, count = strip_grid(float(job.result_duration))
    rows = math.ceil(count / cols)
    folder.mkdir(parents=True, exist_ok=True)
    video = folder / f"{job.id}.mp4"
    borrowed: Path | None = None
    if not video.exists():
        borrowed = folder / f"{job.id}.strip-src.part"
        await storage.download(job.result_key, borrowed)
        video = borrowed
    part = folder / f"{job.id}.strip.jpg.part"
    try:
        # Кадр k — момент k·step; ячейка пустой сетки (ролик короче) — чёрная.
        # Кадру 54×96 не нужны ни B-кадры, ни деблокинг: без них ролик 2:45
        # разбирается вдвое быстрее (замер 11.12.2026 на занятом сервере: 18 с
        # против 34).
        await affmpeg(
            ["-threads", "3", "-skip_frame", "noref", "-skip_loop_filter", "all", "-flags2", "+fast",
             "-i", str(video), "-an",
             "-vf", f"fps=1/{step:g}:round=down,scale={STRIP_W}:{STRIP_H}:flags=area,"
                    f"tile={cols}x{rows}",
             "-frames:v", "1", "-q:v", "5", "-f", "image2", str(part)],
            timeout=180,
        )
        part.replace(cache)
    finally:
        part.unlink(missing_ok=True)
        if borrowed is not None:
            borrowed.unlink(missing_ok=True)


async def _grab_frame(job: Job, folder: Path, cache: Path) -> None:
    from src.core.proc import affmpeg

    folder.mkdir(parents=True, exist_ok=True)
    video = folder / f"{job.id}.mp4"
    borrowed: Path | None = None
    if not video.exists():
        borrowed = folder / f"{job.id}.thumb-src.part"
        await storage.download(job.result_key, borrowed)
        video = borrowed
    part = folder / f"{job.id}.jpg.part"
    try:
        if getattr(job, "kind", "video") == "cover":
            # Обложка — уже картинка: уменьшаем её саму.
            await affmpeg(
                ["-i", str(video), "-frames:v", "1",
                 "-vf", f"scale={THUMB_WIDTH}:-2", "-q:v", "4", "-f", "image2", str(part)],
                timeout=30,
            )
            part.replace(cache)
            return
        # Полсекунды от начала: первый кадр часто чёрный или смазанный.
        await affmpeg(
            ["-ss", "0.5", "-i", str(video), "-frames:v", "1",
             "-vf", f"scale={THUMB_WIDTH}:-2", "-q:v", "4", "-f", "image2", str(part)],
            timeout=30,
        )
        if not part.exists() or part.stat().st_size == 0:
            # Ролик короче полсекунды — берём самый первый кадр.
            await affmpeg(
                ["-i", str(video), "-frames:v", "1",
                 "-vf", f"scale={THUMB_WIDTH}:-2", "-q:v", "4", "-f", "image2", str(part)],
                timeout=30,
            )
        part.replace(cache)
    finally:
        part.unlink(missing_ok=True)
        if borrowed is not None:
            borrowed.unlink(missing_ok=True)


@lru_cache(maxsize=32)
def _gzipped_font(path: Path, mtime_ns: int) -> bytes:
    """Сжатый шрифт, посчитанный один раз на файл.

    Приложение объявляет ВСЕ начертания библиотеки, и каждое из них рисуется
    на первом же экране — плитка темы её шрифтом, чип выбора образцом «Аа», —
    поэтому браузер честно тянет все восемнадцать. Это 3.1 МБ в TTF и 1.5 МБ в
    gzip: шрифт сжимается вдвое, и на мобильной сети это разница между «экран
    собрался» и «экран собирается».

    `mtime_ns` в ключе кеша не декорация: подменённый на диске файл обязан
    отдаться заново, а не остаться в памяти процесса до перезапуска.
    """
    del mtime_ns
    return gzip.compress(path.read_bytes(), 9)


def _known_font_files() -> set[str]:
    """Имена файлов, которые приложению вообще можно просить."""
    allowed = {choice.file for _, choice in FONTS.values() if choice}
    for preset in available():
        try:
            loaded = load_preset(preset)
        except Exception:  # noqa: BLE001 — битый пресет не должен ронять раздачу
            continue
        allowed.add(loaded.font.file)
        if loaded.accent_font:
            allowed.add(loaded.accent_font.file)
    return allowed


async def font_ui(request: web.Request) -> web.StreamResponse:
    """Урезанное начертание для ленты выбора (`assets/fonts/ui`).

    В нём только буквы названий тем и образец «Аа» — 8-19 КБ вместо 60-400.
    Приложение объявляет его тем же именем семейства, что и полный файл, но с
    `unicode-range`, поэтому браузер сам берёт маленький на ленту и полный на
    русскую фразу превью (`src/core/ui_font.py`).
    """
    cfg = request.app[CFG_KEY]
    name = request.match_info["name"]
    path = Path(cfg.fonts_dir) / "ui" / name
    if name not in _known_font_files() or not path.is_file():
        return _json_error(404, t("api.font_not_found", _browser_lang(request)))
    headers = {"Cache-Control": "public, max-age=86400", "Vary": "Accept-Encoding"}
    accept = request.headers.get("Accept-Encoding", "").lower().replace(" ", "")
    if "gzip" in accept and "gzip;q=0" not in accept:
        body = await asyncio.to_thread(_gzipped_font, path, path.stat().st_mtime_ns)
        return web.Response(
            body=body, headers={**headers, "Content-Encoding": "gzip"}, content_type="font/ttf"
        )
    return web.FileResponse(path, headers=headers)


async def font(request: web.Request) -> web.StreamResponse:
    """Шрифт темы для превью. Отдаём только файлы, которые назвал какой-то пресет."""
    cfg = request.app[CFG_KEY]
    name = request.match_info["name"]
    # Разрешены и шрифты тем, и вся библиотека выбора: раньше список собирался
    # только из пресетов, и шрифт, которого не назвала ни одна тема, браузер бы
    # не получил — чип выбора показывал бы превью чужим шрифтом.
    path = Path(cfg.fonts_dir) / name
    if name not in _known_font_files() or not path.is_file():
        return _json_error(404, t("api.font_not_found", _browser_lang(request)))
    headers = {"Cache-Control": "public, max-age=86400", "Vary": "Accept-Encoding"}
    # `gzip;q=0` — это явный ОТКАЗ от сжатия, а не просьба о нём: подстрока
    # «gzip» в заголовке есть в обоих случаях.
    accept = request.headers.get("Accept-Encoding", "").lower().replace(" ", "")
    if "gzip" in accept and "gzip;q=0" not in accept:
        # В отдельном потоке: это 70-80 мс чистого процессора на файл, а цикл
        # событий здесь общий с long-polling бота (`src/bot/main.py`). Первое
        # открытие приложения после выкладки тянет все восемнадцать начертаний
        # разом — полсекунды, на которые бот переставал бы отвечать всем.
        body = await asyncio.to_thread(_gzipped_font, path, path.stat().st_mtime_ns)
        return web.Response(
            body=body,
            headers={**headers, "Content-Encoding": "gzip"},
            content_type="font/ttf",
        )
    return web.FileResponse(path, headers=headers)


async def index(request: web.Request) -> web.StreamResponse:
    # Без кеша: адрес туннеля постоянный в рамках запуска, а приложение правится
    # чаще, чем Telegram сбрасывает свой кеш WebView.
    return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@web.middleware
async def no_cache_static(request: web.Request, handler):
    resp = await handler(request)
    if request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


def create_app(bot: Bot, cfg: Settings) -> web.Application:
    # Кусок загрузки плюс запас на заголовки; целиком файл сюда не приходит никогда.
    app = web.Application(
        middlewares=[auth_middleware, activity_middleware, no_cache_static],
        client_max_size=(cfg.webapp_chunk_mb + 1) * 1024 * 1024,
    )
    app[BOT_KEY] = bot
    app[CFG_KEY] = cfg
    app[JOB_NOTIFICATIONS_KEY] = set()
    app.on_cleanup.append(_stop_job_notifications)
    app[MUSIC_CHECKS_KEY] = {}
    app[WISH_KEY] = {}
    app.router.add_get("/", index)
    app.router.add_static("/static/", STATIC)
    app.router.add_get("/legal/{name}", legal_page)
    app[THUMB_LOCK_KEY] = asyncio.Lock()
    app.router.add_get("/media/{job_id}.mp4", media)
    app.router.add_get("/media/{job_id}.music.m4a", edit_music_saved_preview)
    app.router.add_get("/media/{job_id}.strip.jpg", strip)
    app.router.add_get("/media/{job_id}.jpg", thumb)
    app.router.add_get("/fonts/ui/{name}", font_ui)
    app.router.add_get("/fonts/{name}", font)
    app.router.add_get("/api/bootstrap", bootstrap)
    app.router.add_post("/api/uploads", upload_start)
    app.router.add_put("/api/uploads/{upload_id}", upload_chunk)
    app.router.add_delete("/api/uploads/{upload_id}", upload_cancel)
    app.router.add_post("/api/uploads/{upload_id}/finish", upload_finish)
    app.router.add_post("/api/music", music_check)
    app.router.add_post("/api/music-upload", music_upload)
    app.router.add_get("/music-input/{music_id}.m4a", initial_music_preview)
    app.router.add_get("/music-preview/{key}", edit_music_preview)
    app.router.add_get("/music-upload/{upload_id}.m4a", edit_music_uploaded_preview)
    app.router.add_get("/api/jobs", jobs_list)
    app.router.add_post("/api/jobs/{job_id}/send", job_send)
    app.router.add_get("/api/jobs/{job_id}/scenes", job_scenes)
    app.router.add_post("/api/jobs/{job_id}/edit", job_edit)
    app.router.add_post("/api/jobs/{job_id}/music-upload", edit_music_upload)
    app.router.add_post("/api/jobs/{job_id}/music-link", edit_music_link)
    app.router.add_post("/api/wish", read_wish)
    app.router.add_post("/api/edit-media", edit_media)
    app.router.add_get("/api/edit-media", edit_media_preview)
    app.router.add_post("/api/covers", cover_create)
    app.router.add_get("/cover/{job_id}.jpg", cover_image)
    app.router.add_post("/api/invoice", invoice)
    app[WATA_LOCKS_KEY] = {}
    app.router.add_post("/api/wata/orders", wata_order)
    app.router.add_get("/api/wata/orders/{order_id}", wata_order_status)
    app.cleanup_ctx.append(_wata_lifecycle)
    app.router.add_post("/api/language", set_language)
    app.router.add_post("/api/settings", save_settings)
    app.router.add_get("/api/referrals", referrals)
    app.router.add_post("/api/partner", become_partner)
    app.router.add_get("/api/payments", payments_history)
    return app


async def start_server(bot: Bot, cfg: Settings) -> web.AppRunner:
    runner = web.AppRunner(create_app(bot, cfg), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, cfg.webapp_host, cfg.webapp_port)
    await site.start()
    log.info("Mini App слушает http://%s:%d", cfg.webapp_host, cfg.webapp_port)
    return runner
