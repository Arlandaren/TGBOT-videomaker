"""Мост Python → рендерер.

Два бэкенда за одним интерфейсом:

- `remotion` — нормальный рендер (M5): React-анимации, пружины, glass-панель;
- `ass` — быстрый путь (M3): ffmpeg + libass, без панели и b-roll, зато без Node.

Взаимодействие с Node — через subprocess с JSON на stdin и путём к файлу на
stdout. Никакого HTTP-сервиса между ними (§1).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import threading
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from src.core.config import Settings, settings as default_settings
from src.core.proc import ProcError, arun, run
from src.core.render_plan import PlanBehind, RenderPlan
from src.pipeline import fit
from src.pipeline.lazy import ensure_real, load_lazy

log = logging.getLogger(__name__)

RENDER_DIR = Path(__file__).resolve().parents[2] / "render"
RENDER_CLI = RENDER_DIR / "render.mjs"


class RenderError(RuntimeError):
    pass


@dataclass(slots=True)
class RenderRequest:
    plan: RenderPlan
    out: Path
    assets_dir: Path
    job_key: str
    crf: int = 18
    concurrency: int | None = None
    x264_preset: str = "medium"
    gl: str | None = None
    # Потолок битрейта, чтобы файл пролез в чат (`fit.render_cap`). None — без него.
    max_video_kbps: int | None = None
    audio_kbps: int | None = None


def _stage_asset(src: str | Path, assets_dir: Path) -> str:
    """Кладёт файл в директорию джоба и возвращает имя относительно неё.

    Node монтирует директорию в бандл одним симлинком, поэтому все ассеты
    должны лежать в ней, а в плане быть относительными именами.
    """
    src = Path(src)
    assets_dir.mkdir(parents=True, exist_ok=True)
    if src.parent.resolve() == assets_dir.resolve():
        return src.name
    dst = assets_dir / src.name
    if not dst.exists():
        try:
            os.link(src, dst)  # жёсткая ссылка: без копирования гигабайтов
        except OSError:
            shutil.copy2(src, dst)
    return dst.name


def _stage_masks(behind: PlanBehind, assets_dir: Path) -> str | None:
    """Кладёт маски блока в директорию джоба; имя папки относительно неё или `None`.

    Имена файлов — номера кадров (`matte.write_masks`), их и ждёт рендерер.
    """
    src = Path(behind.dir)
    # У титра папка одна, у блоков за головой — по папке на блок.
    name = "matte-title" if src.name == "title" else f"matte-{src.name}"
    return _stage_mask_dir(src, behind.first, behind.last, assets_dir, name)


def _stage_mask_dir(src: Path, first: int, last: int, assets_dir: Path, name: str) -> str | None:
    """Папка покадровых масок `first..last` — в директорию джоба под именем `name`."""
    if not src.is_absolute() and (assets_dir / src).is_dir():
        src = assets_dir / src
    names = [f"{n:05d}.png" for n in range(first, last + 1)]
    if not all((src / name_).is_file() for name_ in names):
        return None
    try:
        return src.resolve().relative_to(assets_dir.resolve()).as_posix()
    except ValueError:
        pass
    dst = assets_dir / name
    dst.mkdir(parents=True, exist_ok=True)
    for name_ in names:
        if not (dst / name_).exists():
            try:
                os.link(src / name_, dst / name_)
            except OSError:
                shutil.copy2(src / name_, dst / name_)
    return dst.name


def prepare_assets(
    plan: RenderPlan, assets_dir: Path, *, cfg: Settings | None = None
) -> RenderPlan:
    """Переносит видео, звук, картинки и шрифт в директорию джоба."""
    cfg = cfg or default_settings
    assets_dir.mkdir(parents=True, exist_ok=True)

    # Браузеру видео нужно файлом (`pipeline/lazy.py`).
    ensure_real(plan.video)
    plan.video = _stage_asset(plan.video, assets_dir)
    if plan.audio:
        plan.audio = _stage_asset(plan.audio, assets_dir)
    for item in plan.broll:
        if item.asset:
            item.asset = _stage_asset(item.asset, assets_dir)

    font_file = (plan.preset.get("font") or {}).get("file")
    if font_file:
        candidate = cfg.fonts_dir / font_file
        if candidate.exists():
            plan.meta["font"] = _stage_asset(candidate, assets_dir)
        else:
            log.warning("шрифт %s не найден в %s — Chromium возьмёт системный", font_file, cfg.fonts_dir)
    # Второй шрифт темы (выделенное слово) едет тем же путём, под своим ключом.
    accent_file = (plan.preset.get("accent_font") or {}).get("file")
    if accent_file:
        candidate = cfg.fonts_dir / accent_file
        if candidate.exists():
            plan.meta["accent_font"] = _stage_asset(candidate, assets_dir)
        else:
            log.warning(
                "второй шрифт %s не найден в %s — слово нарисуется шрифтом строки",
                accent_file, cfg.fonts_dir,
            )
    # Маски блока, уходящего за голову, едут папкой. Не хватает хоть одной —
    # приём снимается целиком: титр с маской на половине кадров мигал бы.
    for block in plan.blocks:
        if block.behind is None:
            continue
        staged = _stage_masks(block.behind, assets_dir)
        if staged is None:
            log.warning("маски титра не найдены в %s — титр нарисуется поверх", block.behind.dir)
            block.behind = None
        else:
            block.behind.dir = staged
    if plan.editorial_depth is not None:
        staged = _stage_masks(plan.editorial_depth, assets_dir)
        if staged is None:
            plan.editorial_depth = None  # incomplete assets -> foreground
        else:
            plan.editorial_depth.dir = staged
    # Шрифт эмодзи — только роликам со значками: это 10 МБ, и ролику без
    # значков везти их в бандл незачем.
    if any((b.pill is not None and b.pill.emoji) or b.icon is not None for b in plan.blocks):
        if cfg.emoji_font.exists():
            plan.meta["emoji_font"] = _stage_asset(cfg.emoji_font, assets_dir)
        else:
            log.warning("шрифт эмодзи %s не найден — значки нарисует система", cfg.emoji_font)
    # Графика (`meta["visuals"]`): стикеры, фото, размытый фон сцены и, если
    # что-то рисует эмодзи глифом, тот же цветной шрифт. Без графики — ничего.
    from src.core.overlays import stage_visual_assets

    stage_visual_assets(plan, assets_dir, cfg)
    # Маски вырезанного спикера (`matte.cut_out_scenes`) — папкой, как маски
    # титра. Не хватает хоть одной — сцена остаётся без человека в окне на
    # части кадров, поэтому вырез снимается: в окне снова видео целиком.
    visuals = plan.meta.get("visuals") if isinstance(plan.meta, dict) else None
    for index, scene in enumerate((visuals or {}).get("scenes") or []):
        cut = scene.get("cutout") if isinstance(scene, dict) else None
        if not cut:
            continue
        staged = _stage_mask_dir(
            Path(str(cut["dir"])), int(cut["first"]), int(cut["last"]), assets_dir,
            f"matte-scene-{index}",
        )
        if staged is None:
            log.warning("маски выреза не найдены в %s — в сцене останется окно", cut["dir"])
            scene.pop("cutout", None)
        else:
            cut["dir"] = staged
    return plan


def _request_payload(req: RenderRequest) -> str:
    payload = {
        "plan": {
            **req.plan.to_dict(),
            "fontUrl": req.plan.meta.get("font"),
            "accentFontUrl": req.plan.meta.get("accent_font"),
            "emojiFontUrl": req.plan.meta.get("emoji_font"),
        },
        "assetsDir": str(req.assets_dir.resolve()),
        "out": str(req.out.resolve()),
        "jobKey": req.job_key,
        "crf": req.crf,
        "x264Preset": req.x264_preset,
    }
    if req.concurrency:
        payload["concurrency"] = req.concurrency
    if req.gl:
        payload["gl"] = req.gl
    if req.max_video_kbps:
        payload["maxVideoKbps"] = req.max_video_kbps
    if req.audio_kbps:
        payload["audioKbps"] = req.audio_kbps
    return json.dumps(payload, ensure_ascii=False)


def _size_cap(plan: RenderPlan, cfg: Settings) -> dict[str, int | None]:
    """Потолок битрейта по длине ролика: готовый файл должен уйти в чат."""
    cap = fit.render_cap(plan.duration, cfg)
    if cap is None:
        return {}
    log.info(
        "ролик %.0f с: потолок видео %d кбит/с, звук %s кбит/с",
        plan.duration, cap.video_kbps, cap.audio_kbps or "как обычно",
    )
    return {"max_video_kbps": cap.video_kbps, "audio_kbps": cap.audio_kbps}


def ensure_browser() -> None:
    """Скачать Chromium заранее — на старте воркера, а не на каждый рендер (M5 ⚠)."""
    try:
        run(["node", str(RENDER_CLI), "--ensure-browser"], timeout=1800)
        log.info("браузер рендера готов")
    except ProcError as e:
        raise RenderError(f"не удалось подготовить браузер: {e}") from e


def ensure_bundle() -> None:
    try:
        run(["node", str(RENDER_CLI), "--bundle"], timeout=1800)
    except ProcError as e:
        raise RenderError(f"не удалось собрать бандл рендера: {e}") from e


def render_remotion(
    plan: RenderPlan,
    out: str | Path,
    *,
    assets_dir: str | Path,
    job_key: str = "job",
    cfg: Settings | None = None,
    crf: int | None = None,
) -> Path:
    cfg = cfg or default_settings
    crf = cfg.render_crf if crf is None else crf
    if not RENDER_CLI.exists():
        raise RenderError(f"нет {RENDER_CLI}: проект рендера не установлен")
    if not (RENDER_DIR / "node_modules").exists():
        raise RenderError(f"в {RENDER_DIR} не выполнен npm install")

    assets_dir = Path(assets_dir)
    plan = prepare_assets(plan, assets_dir, cfg=cfg)
    req = RenderRequest(
        plan=plan,
        out=Path(out),
        assets_dir=assets_dir,
        job_key=job_key,
        crf=crf,
        concurrency=cfg.render_concurrency,
        x264_preset=cfg.render_x264_preset,
        gl=cfg.render_gl or None,
        **_size_cap(plan, cfg),
    )
    try:
        stdout = run(["node", str(RENDER_CLI)], stdin=_request_payload(req), timeout=10_800)
    except ProcError as e:
        raise RenderError(f"Remotion не отрендерил: {e}") from e

    produced = Path(stdout.strip().splitlines()[-1]) if stdout.strip() else req.out
    if not produced.exists():
        raise RenderError(f"рендер завершился, но файла нет: {produced}")
    return produced


_PROGRESS = re.compile(r"\[render\] progress (\d+)")

# Срок самому рендеру. Обязан быть МЕНЬШЕ `job_timeout` воркера
# (`worker.tasks.JOB_TIMEOUT`, три часа): тот отсчитывается от начала всей задачи,
# и при равных сроках первым всегда срабатывал он — то есть отменой, а не этим
# сроком. Трёхминутный ролик рендерится около получаса, запас четырёхкратный.
RENDER_TIMEOUT = 2 * 3600

# Рендер — это Node и порождённые им процессы Chromium. На POSIX он уходит в свою
# группу, чтобы снять можно было всех разом: `proc.kill()` убивает один Node, а
# браузер остался бы сиротой. В Windows групп нет — там убивается сам процесс.
_OWN_GROUP: dict[str, bool] = {"start_new_session": True} if os.name == "posix" else {}


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Снять рендер вместе с его потомками. Процесса уже нет — не ошибка."""
    with suppress(ProcessLookupError, PermissionError, OSError):
        if _OWN_GROUP:
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()


async def _run_node_with_progress(
    payload: str, *, timeout: float, on_progress: Callable[[float], Awaitable[None] | None] | None
) -> str:
    """Запуск рендера с чтением stderr по строкам, а не одним куском в конце.

    `arun` отдаёт вывод только после выхода процесса, а рендер — самый долгий
    этап: на 30-секундном ролике он шёл четыре минуты, и всё это время полоса
    прогресса стояла на месте. Пользователь видел «завис на 97 %».
    """
    cmd = ["node", str(RENDER_CLI)]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **_OWN_GROUP,
    )
    tail: list[str] = []

    async def pump_stderr() -> None:
        assert proc.stderr is not None
        async for raw in proc.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            tail.append(line)
            del tail[:-200]  # в ошибку уходит хвост, а не весь лог рендера
            m = _PROGRESS.search(line)
            if m and on_progress is not None:
                try:
                    res = on_progress(min(1.0, int(m.group(1)) / 100))
                    if hasattr(res, "__await__"):
                        await res  # type: ignore[misc]
                except Exception as e:  # noqa: BLE001 — прогресс не должен ронять рендер
                    log.warning("прогресс рендера не записан: %s", e)

    async def run() -> bytes:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(payload.encode())
        await proc.stdin.drain()
        proc.stdin.close()
        out, _ = await asyncio.gather(proc.stdout.read(), pump_stderr())
        await proc.wait()
        return out

    try:
        out = await asyncio.wait_for(run(), timeout=timeout)
    finally:
        # Убиваем на ЛЮБОМ выходе, пока процесс жив, а не только по сроку. Отмена
        # задачи (выкладка перезапустила воркер, вышел `job_timeout` arq) — это
        # `CancelledError`, и раньше он проходил мимо: Node с Chromium оставались
        # рендерить в никуда и делили ядра со следующей попыткой той же задачи.
        if proc.returncode is None:
            _kill_tree(proc)
            with suppress(Exception):
                await proc.wait()
    if proc.returncode != 0:
        raise ProcError(cmd, proc.returncode or -1, "\n".join(tail))
    return out.decode("utf-8", "replace")


async def arender_remotion(
    plan: RenderPlan,
    out: str | Path,
    *,
    assets_dir: str | Path,
    job_key: str = "job",
    cfg: Settings | None = None,
    crf: int | None = None,
    on_progress: Callable[[float], Awaitable[None] | None] | None = None,
) -> Path:
    """Асинхронный вариант: воркер не должен блокировать loop на рендере.

    `on_progress(доля 0..1)` вызывается по мере рендера кадров.
    """
    cfg = cfg or default_settings
    crf = cfg.render_crf if crf is None else crf
    assets_dir = Path(assets_dir)
    if cfg.render_mode != "browser":
        fast = await _arender_fast(plan, Path(out), assets_dir, cfg, crf, on_progress)
        if fast is not None:
            return fast
    plan = prepare_assets(plan, assets_dir, cfg=cfg)
    req = RenderRequest(
        plan=plan, out=Path(out), assets_dir=assets_dir, job_key=job_key,
        crf=crf, concurrency=cfg.render_concurrency,
        x264_preset=cfg.render_x264_preset, gl=cfg.render_gl or None,
        **_size_cap(plan, cfg),
    )
    try:
        stdout = await _run_node_with_progress(
            _request_payload(req), timeout=RENDER_TIMEOUT, on_progress=on_progress
        )
    except ProcError as e:
        raise RenderError(f"Remotion не отрендерил: {e}") from e
    except asyncio.TimeoutError as e:
        raise RenderError(f"Remotion не уложился в {RENDER_TIMEOUT // 60} мин") from e
    produced = Path(stdout.strip().splitlines()[-1]) if stdout.strip() else req.out
    if not produced.exists():
        raise RenderError(f"рендер завершился, но файла нет: {produced}")
    return produced


async def _arender_fast(
    plan: RenderPlan,
    out: Path,
    work_dir: Path,
    cfg: Settings,
    crf: int,
    on_progress: Callable[[float], Awaitable[None] | None] | None,
) -> Path | None:
    """Быстрая сборка (`RENDER_MODE` hybrid/fast) или None — тогда обычный рендер.

    None — и когда план невыгоден быстрому пути, и когда тот упал: ролик
    пользователя важнее скорости, обычный рендер его соберёт.
    """
    from src.pipeline.fastrender import render_fast, supports

    all_captions = cfg.render_mode == "hybrid"
    ok, why = supports(plan, all_captions=all_captions)
    if not ok:
        log.info("быстрая сборка не выгодна (%s) — обычный рендер", why)
        return None

    loop = asyncio.get_running_loop()

    def progress(done: float) -> None:  # зовётся из потока сборки
        if on_progress is None:
            return

        def fire() -> None:
            res = on_progress(done)
            if hasattr(res, "__await__"):
                asyncio.ensure_future(res)  # type: ignore[arg-type]

        loop.call_soon_threadsafe(fire)

    cancel = threading.Event()
    try:
        return await asyncio.to_thread(
            render_fast, plan, out, work_dir=work_dir, cfg=cfg, on_progress=progress,
            all_captions=all_captions, crf=crf, cancel=cancel,
        )
    except asyncio.CancelledError:
        cancel.set()
        raise
    except Exception:  # noqa: BLE001 — любой сбой быстрого пути лечится обычным
        out.unlink(missing_ok=True)
        if load_lazy(plan.video) is None:
            log.exception("быстрая сборка упала — собираю ролик обычным рендером")
            return None
        # Видео читалось с исходника на лету (`pipeline/lazy.py`). Прежде чем
        # отдавать ролик браузеру, быстрая сборка пробуется ещё раз — по файлу.
        log.exception("быстрая сборка по исходнику упала — собираю видео файлом и повторяю")
    try:
        await asyncio.to_thread(ensure_real, plan.video)
        return await asyncio.to_thread(
            render_fast, plan, out, work_dir=work_dir, cfg=cfg, on_progress=progress,
            all_captions=all_captions, crf=crf, cancel=cancel,
        )
    except asyncio.CancelledError:
        cancel.set()
        raise
    except Exception:  # noqa: BLE001
        log.exception("быстрая сборка упала — собираю ролик обычным рендером")
        out.unlink(missing_ok=True)
        return None


def render_ass(
    plan: RenderPlan,
    out: str | Path,
    *,
    work_dir: str | Path,
    cfg: Settings | None = None,
) -> Path:
    """Бэкенд `ass`: быстрая сборка (`fastrender`), а без неё — один libass.

    Обещание бэкенда — ролик без Node: машина с `RENDER_BACKEND=ass` может не
    иметь ни Node, ни Chromium. Поэтому быстрая сборка (ей браузер нужен для
    заголовков, плашек и вставок) здесь — только попытка: план, ей невыгодный,
    или её сбой собираются прежним путём — субтитры libass поверх видео, — а
    не уходят в Remotion.
    """
    from src.pipeline.fastrender import render_fast, supports
    from src.pipeline.subs_ass import burn, write_ass

    cfg = cfg or default_settings
    work_dir = Path(work_dir)
    ok, why = supports(plan)
    if ok:
        try:
            return render_fast(plan, out, work_dir=work_dir, cfg=cfg)
        except Exception as e:  # noqa: BLE001 — ниже ролик соберёт libass
            log.warning("быстрая сборка не удалась (%s) — субтитры libass", e)
            Path(out).unlink(missing_ok=True)
    else:
        log.info("быстрая сборка не выгодна (%s) — субтитры libass", why)
    ensure_real(plan.video)
    ass_path = write_ass(plan, work_dir / "captions.ass")
    from src.core.video_limits import LONG_VIDEO_SECONDS
    if plan.duration > LONG_VIDEO_SECONDS:
        return burn(plan, ass_path, out, fonts_dir=cfg.fonts_dir, crf=cfg.render_crf, **_size_cap(plan, cfg))
    return burn(plan, ass_path, out, fonts_dir=cfg.fonts_dir)


def render(
    plan: RenderPlan,
    out: str | Path,
    *,
    work_dir: str | Path,
    backend: str | None = None,
    job_key: str = "job",
    cfg: Settings | None = None,
) -> Path:
    """Единый вход. Бэкенд берётся из конфига, если не указан явно."""
    cfg = cfg or default_settings
    chosen = backend or cfg.render_backend
    if chosen == "ass":
        return render_ass(plan, out, work_dir=work_dir, cfg=cfg)
    return render_remotion(plan, out, assets_dir=work_dir, job_key=job_key, cfg=cfg)


if __name__ == "__main__":  # python -m src.pipeline.render plan.json out.mp4
    import sys

    from src.core.logging import setup_logging

    setup_logging(default_settings.log_level)
    data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    dest = Path(sys.argv[2])
    print(render(RenderPlan.from_dict(data), dest, work_dir=dest.parent / "work"))
