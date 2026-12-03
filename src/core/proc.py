"""Запуск внешних процессов (ffmpeg, ffprobe, node). Одна точка, один способ."""

from __future__ import annotations

import asyncio
import logging
import shlex
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

log = logging.getLogger(__name__)


class ProcError(RuntimeError):
    def __init__(self, cmd: list[str], code: int, stderr: str) -> None:
        self.cmd = cmd
        self.code = code
        self.stderr = stderr
        tail = "\n".join(stderr.strip().splitlines()[-25:])
        super().__init__(f"{Path(cmd[0]).name} завершился с кодом {code}\n{tail}")


def run(cmd: list[str], *, stdin: str | None = None, timeout: float | None = None) -> str:
    """Синхронный запуск. Возвращает stdout, кидает ProcError на ненулевой код."""
    log.debug("run: %s", shlex.join(cmd))
    p = subprocess.run(
        cmd,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
    )
    if p.returncode != 0:
        raise ProcError(cmd, p.returncode, p.stderr or "")
    return p.stdout


async def arun(cmd: list[str], *, stdin: str | None = None, timeout: float | None = None) -> str:
    """Асинхронный запуск — воркер не должен блокировать loop на ffmpeg."""
    log.debug("arun: %s", shlex.join(cmd))
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE if stdin is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(stdin.encode() if stdin is not None else None), timeout=timeout
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    if proc.returncode != 0:
        raise ProcError(cmd, proc.returncode or -1, err.decode("utf-8", "replace"))
    return out.decode("utf-8", "replace")


@contextmanager
def deadline(
    proc: subprocess.Popen[Any], seconds: float, *, kill: Callable[[Any], None] | None = None,
) -> Iterator[None]:
    """Крайний срок процессу, чей вывод читают потоком.

    `run()` отмеряет срок сам, но его нельзя применить там, где вывод читается
    по частям и нужен по ходу дела (кадры для замера яркости). А `read` на
    зависшем процессе не возвращается никогда — то есть задача встаёт насмерть,
    и `job_timeout` воркера её не спасёт: arq отмеряет его через
    `asyncio.wait_for`, а тот не умеет прерывать чужой процесс.

    Будильник убивает процесс, `read` отдаёт пустоту, и читающий цикл кончается
    сам — для вызывающего это «данных меньше, чем ожидалось», случай, который он
    и так обрабатывает.

    `kill(proc)` — чем снимать вместо `proc.kill()`: Node с Chromium снимается
    группой процессов, иначе браузер остался бы сиротой.
    """
    alarm = threading.Timer(seconds, kill or (lambda p: p.kill()), args=(proc,))
    alarm.start()
    try:
        yield
    finally:
        alarm.cancel()


def capture(cmd: list[str], *, timeout: float | None = None) -> tuple[int, str, str]:
    """Как run(), но отдаёт (код, stdout, stderr) и не кидает.

    Нужно для фильтров ffmpeg, которые печатают результат замера в stderr
    (loudnorm print_format=json, silencedetect).
    """
    log.debug("capture: %s", shlex.join(cmd))
    p = subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace"
    )
    return p.returncode, p.stdout or "", p.stderr or ""


def _ffmpeg_cmd(args: list[str]) -> list[str]:
    """Общая часть вызова ffmpeg, включая потолок по потокам.

    Без `-threads` ffmpeg берёт все ядра. На тонком ноутбуке (15-ваттный
    Ryzen U) это разом поднимает потребление до предела, и машина с изношенной
    батареей просто выключается — проверено дважды, оба раза журнал обрывается
    на полуслове, без штатного завершения. Ограничение стоит нескольких
    процентов скорости и снимает пик.
    """
    from src.core.config import settings

    base = ["ffmpeg", "-hide_banner", "-nostdin", "-y"]
    if settings.ffmpeg_threads > 0:
        base += ["-threads", str(settings.ffmpeg_threads)]
    return [*base, *args]


# Пресет x264 для ПРОМЕЖУТОЧНЫХ файлов (нарезка, кроп, «Два видео», 60 к/с):
# рендер их всё равно пережимает, поэтому сжатие тут не нужно, а время — да.
# Замер на сервере (ролик 52 с, 4K → 1080×1920): кодирование кропа на medium
# шло 3.5 мин из 20 на весь монтаж. При том же crf картинка та же, файл
# крупнее — он живёт в рабочей папке до конца задачи.
#
# Значение — настройка машины (`INTERMEDIATE_PRESET`, по умолчанию veryfast) и
# читается один раз при загрузке модуля: этапы берут константу в значения по
# умолчанию своих аргументов, а менять пресет посреди работы процесса незачем.
def _intermediate_preset() -> str:
    from src.core.config import settings

    return settings.intermediate_preset


INTERMEDIATE_PRESET = _intermediate_preset()

# Опорный кадр каждые 10 кадров в файле, который дальше читает браузер
# быстрой сборки (кадры «под слоем», `fastrender.browser_work`). Вкладки
# снимают кадры вразброс, и каждая перемотка декодирует видео от ближайшего
# опорного кадра; по умолчанию x264 ставит их раз в 250 кадров. Замер
# 03.12.2026 на сервере, 134 кадра «под слоем», 6 вкладок: 187 с -> 155 с.
# Файл крупнее, но он промежуточный.
STAGED_GOP = ["-g", "10"]


def ffmpeg(args: list[str], *, timeout: float | None = None) -> str:
    return run(_ffmpeg_cmd(args), timeout=timeout)


async def affmpeg(args: list[str], *, timeout: float | None = None) -> str:
    return await arun(_ffmpeg_cmd(args), timeout=timeout)
