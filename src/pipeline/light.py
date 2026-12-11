"""Рабочая копия тяжёлого исходника: один долгий проход вместо четырёх.

Зачем. Ролик владельца 08.12.2026 (58 с, 4K HEVC 10 бит с айфона) собирался
17 минут, и почти всё это время сервер раскодировал исходник: 13 кадров в
секунду, а проходов по нему четыре — нарезка с кадрами для анализа (198 с),
замер яркости (159 с), вырез спикера (120 с, упёрся в срок и ничего не дал) и
сама сборка (367 с). Готовому ролику столько точек не нужно: кадр 2160×3840
всё равно ужимается до 1080×1920.

Поэтому тяжёлый исходник один раз пересжимается в лёгкую копию — H.264, 8 бит,
кадр с запасом под укрупнения, — и дальше все этапы читают её. Замер на том же
ролике: копия делается за 135 с (столько же, сколько один проход по исходнику)
и читается за 20–35 с. Делается она В ФОНЕ, пока идут распознавание и режиссёр:
им нужен только звук.

Звук в копию переносится как есть (`-c:a copy`): времена слов посчитаны по
звуку исходника, и нарезка обязана резать тот же звук.

Копия необязательна. Не собралась, оборвалась, вышла другой длины — ролик
собирается по исходнику, как раньше, только дольше. Выключатель —
`LIGHT_SOURCE=0` в окружении.

HDR (ролик Кирилла 11.12.2026: айфон, HEVC 10 бит, BT.2020, HLG). Дальше копии
ни один этап про HDR не знает: кадр HLG, прочитанный как обычный, выходит
серым и блёклым — «цветокоррекцию выключил, а видео всё равно серое». Поэтому
HDR-исходник получает копию всегда, даже лёгкий, и в ней картинка переводится в
обычный цвет (BT.709) тонмаппингом `hable` — из сравнения на кадрах того же
ролика он один дал цвет и контраст как в жизни: `mobius` молочно высветлял
светлое, прямой перевод без тонмаппинга пережигал стены. Выключатель —
`HDR_TONEMAP=0`.
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from contextlib import AbstractContextManager
from pathlib import Path

from src.core.config import Settings, settings as default_settings
from src.core.proc import _ffmpeg_cmd, deadline
from src.pipeline.fps import target_fps
from src.pipeline.probe import MediaInfo, probe

log = logging.getLogger(__name__)

# С какого кадра исходник считается тяжёлым. 1440p и меньше раскодируются
# быстро, и лишний проход по ним дороже выигрыша.
LIGHT_MIN_PIXELS = 3840 * 2160 * 0.6
# Запас кадра копии над кадром ролика: укрупнение до 1.33× берётся из копии без
# растягивания точек. Больше запас — тяжелее копия (замер: 1440×2560 читается за
# 34 с, 1080×1920 — за 20 с, исходник — за 135 с).
LIGHT_HEADROOM = 1.33
# Копия стоит прохода, только если точек в ней заметно меньше, чем в исходнике.
LIGHT_WORTH = 0.7
# Качество копии: её ещё раз пережмёт сборка, поэтому с запасом. Почему
# `ultrafast` — в докстринге `_command`.
LIGHT_CRF = 18
LIGHT_PRESET = "ultrafast"
# Срок на копию: исходник раскодируется в разы медленнее, чем идёт (13 к/с при
# 30 к/с съёмки), поэтому срок считается от длины ролика, с полом.
LIGHT_MIN_TIMEOUT = 900.0
LIGHT_TIMEOUT_PER_SECOND = 20.0
# На сколько длина копии может разойтись с исходником.
LIGHT_DURATION_SLACK = 0.5
# HDR → обычный цвет: в линейный свет (100 кд/м² — белый обычного экрана), в
# основные цвета BT.709, сжатие ярких мест `hable` без обесцвечивания, обратно
# в гамму BT.709. Считается после уменьшения кадра: на 4K float — втрое дольше.
TONEMAP = (
    "zscale=tin={transfer}:min=bt2020nc:pin=bt2020:rin=tv:t=linear:npl=100,"
    "format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
    "zscale=t=bt709:m=bt709:r=tv"
)


def light_enabled() -> bool:
    return os.environ.get("LIGHT_SOURCE", "1").strip().lower() in ("1", "true", "yes", "on")


def tonemap_enabled() -> bool:
    return os.environ.get("HDR_TONEMAP", "1").strip().lower() in ("1", "true", "yes", "on")


def _even(v: float) -> int:
    return max(2, int(round(v / 2)) * 2)


def light_size(info: MediaInfo, out_width: int, out_height: int) -> tuple[int, int] | None:
    """Кадр рабочей копии или `None`, если копия исходнику не нужна.

    Кадр копии — тот, которым ещё можно закрыть кадр ролика, с запасом
    `LIGHT_HEADROOM`. Вертикальные 4K (2160×3840) дают 1436×2554. Горизонтальным
    4K копия почти не помогает: вертикальному окну нужна вся высота 2160, и
    ужимать кадр некуда — такие идут по исходнику.
    """
    w, h = info.width, info.height
    if w <= 0 or h <= 0 or out_width <= 0 or out_height <= 0:
        return None
    if w * h < LIGHT_MIN_PIXELS:
        return None
    cover = max(out_width / w, out_height / h)
    k = min(1.0, cover * LIGHT_HEADROOM)
    if k * k > LIGHT_WORTH:
        return None
    return _even(w * k), _even(h * k)


def light_fps(info: MediaInfo, cfg: Settings) -> int | None:
    """Частота копии, если она ниже частоты съёмки, иначе `None`.

    Нарезка всё равно понизит частоту до частоты ролика (`cut.apply_cuts`), так
    что лишние кадры съёмки 60 к/с в копию не пишутся вовсе.
    """
    src_fps = int(round(info.fps)) if info.fps and info.fps > 0 else 0
    if src_fps <= 0:
        return None
    target = target_fps(info.fps, cfg)
    return target if 0 < target < src_fps else None


def _command(
    src: Path, dst: Path, size: tuple[int, int], fps: int | None, *, hdr: str = "",
) -> list[str]:
    """Аргументы ffmpeg для копии. `hdr` — передаточная функция HDR-исходника
    (`MediaInfo.transfer`): копия тогда выходит в обычном цвете (`TONEMAP`).

    Пресет `ultrafast`: замер 09.12.2026 на проде (4K → 1440×2560, crf 18,
    58 с) — копия 281 МБ, читается за 39 с, SSIM к исходнику 0.988; `superfast`
    даёт 181 МБ и 0.991, но читается не быстрее (44 с), а процессора при сборке
    берёт больше — а рядом в это время идёт выравнивание слов по звуку. Файл
    живёт в рабочей папке до конца задачи, его размер не важен.

    Поворот из метаданных ffmpeg применяет сам — у копии кадр уже стоит как надо.
    """
    w, h = size
    chain = (f"fps={fps}," if fps else "") + f"scale={w}:{h}:flags=bicubic,"
    tags: list[str] = []
    if hdr:
        chain += TONEMAP.format(transfer=hdr) + ","
        # Метки цвета — обычные: иначе копия унесла бы метку HLG исходника, и
        # плеер второй раз перевёл бы уже переведённую картинку.
        tags = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
    chain += "format=yuv420p"
    return [
        "-i", str(src),
        # Те же дорожки, что берёт граф нарезки (`[0:v]`, `[0:a]`): первые.
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", chain,
        "-c:v", "libx264", "-preset", LIGHT_PRESET, "-crf", str(LIGHT_CRF),
        "-pix_fmt", "yuv420p", *tags,
        "-c:a", "copy", str(dst),
    ]


class LightSource:
    """Копия, которая собирается в фоне, пока ролик занят другим.

    `start()` запускает ffmpeg и сразу возвращается; `wait()` ждёт конца и
    отдаёт путь к копии с её метаданными — или `None`, если копии не будет;
    `stop()` снимает процесс (задача упала или отменена раньше, чем копия
    понадобилась).
    """

    def __init__(
        self, src: Path, dst: Path, info: MediaInfo, *,
        size: tuple[int, int], fps: int | None, cfg: Settings,
    ) -> None:
        self.src = src
        self.dst = dst
        self.info = info
        self.size = size
        self.fps = fps
        self.cfg = cfg
        # HDR переводится в обычный цвет — тогда здесь его передаточная функция.
        self.hdr = info.transfer if info.is_hdr and tonemap_enabled() else ""
        self.seconds = 0.0  # сколько шла сборка копии
        self._proc: subprocess.Popen[bytes] | None = None
        self._alarm: AbstractContextManager[None] | None = None
        self._t0 = 0.0
        self._log = dst.with_name(dst.name + ".log")
        self._done = False
        self._result: tuple[Path, MediaInfo] | None = None

    def start(self) -> None:
        self.dst.parent.mkdir(parents=True, exist_ok=True)
        self.dst.unlink(missing_ok=True)
        cmd = _ffmpeg_cmd(_command(self.src, self.dst, self.size, self.fps, hdr=self.hdr))
        self._t0 = time.perf_counter()
        limit = max(LIGHT_MIN_TIMEOUT, self.info.duration * LIGHT_TIMEOUT_PER_SECOND)
        try:
            with self._log.open("wb") as err:
                self._proc = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                )
                # Срок — общим будильником (`core.proc.deadline`), как у потоковых
                # запусков fastrender: зависшая копия снимается, ролик идёт по исходнику.
                self._alarm = deadline(self._proc, limit)
                self._alarm.__enter__()
        except OSError as e:
            log.warning("рабочая копия не запустилась: %s — ролик пойдёт по исходнику", e)
            self._done = True
            return
        log.info(
            "рабочая копия: %dx%d → %dx%d%s%s, собирается в фоне",
            self.info.width, self.info.height, *self.size,
            f", {self.fps} к/с" if self.fps else "",
            f", HDR ({self.hdr}) → обычный цвет" if self.hdr else "",
        )

    def wait(self) -> tuple[Path, MediaInfo] | None:
        if self._done:
            return self._result
        self._done = True
        proc = self._proc
        if proc is None:
            return None
        code = proc.wait()
        self._disarm()
        self.seconds = round(time.perf_counter() - self._t0, 2)
        if code != 0:
            log.warning(
                "рабочая копия не собралась (код %s): %s — ролик пойдёт по исходнику",
                code, self._tail(),
            )
            self.dst.unlink(missing_ok=True)
            return None
        try:
            made = probe(self.dst)
        except Exception as e:  # noqa: BLE001 — копия необязательна, ролик важнее
            log.warning("рабочая копия не читается: %s — ролик пойдёт по исходнику", e)
            self.dst.unlink(missing_ok=True)
            return None
        problem = self._mismatch(made)
        if problem:
            log.warning("рабочая копия не годится: %s — ролик пойдёт по исходнику", problem)
            self.dst.unlink(missing_ok=True)
            return None
        log.info(
            "рабочая копия готова: %dx%d, %.0f МБ за %.1f с",
            made.width, made.height, self.dst.stat().st_size / 1e6, self.seconds,
        )
        self._result = (self.dst, made)
        return self._result

    def _disarm(self) -> None:
        alarm, self._alarm = self._alarm, None
        if alarm is not None:
            alarm.__exit__(None, None, None)

    def stop(self) -> None:
        """Снять сборку, если она ещё идёт. После `wait()` ничего не делает."""
        self._disarm()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            # Недописанный файл никому не нужен и занимает сотни мегабайт.
            self.dst.unlink(missing_ok=True)

    def _mismatch(self, made: MediaInfo) -> str:
        if (made.width, made.height) != self.size:
            return f"кадр {made.width}x{made.height} вместо {self.size[0]}x{self.size[1]}"
        if abs(made.duration - self.info.duration) > LIGHT_DURATION_SLACK:
            return f"длина {made.duration:.2f} с при исходнике {self.info.duration:.2f} с"
        if self.info.has_audio and not made.has_audio:
            return "в копии нет звука"
        if self.hdr and made.is_hdr:
            return "в копии остался HDR"
        return ""

    def _tail(self) -> str:
        try:
            text = self._log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        return " | ".join(text.strip().splitlines()[-3:])[-400:]


def plan_light(
    src: str | Path, dst: str | Path, info: MediaInfo, cfg: Settings | None = None,
) -> LightSource | None:
    """Копия для этого исходника или `None`, если он и так лёгкий и не HDR."""
    cfg = cfg or default_settings
    size = light_size(info, cfg.render_width, cfg.render_height) if light_enabled() else None
    if size is None and info.is_hdr and tonemap_enabled() and info.width > 0 and info.height > 0:
        # Лёгкий HDR: копия того же кадра, только в обычном цвете.
        size = (_even(info.width), _even(info.height))
    if size is None:
        return None
    return LightSource(Path(src), Path(dst), info, size=size, fps=light_fps(info, cfg), cfg=cfg)


def make_light(
    src: str | Path, dst: str | Path, info: MediaInfo, cfg: Settings | None = None,
) -> tuple[Path, MediaInfo] | None:
    """Собрать копию и дождаться её: для путей, где прятать сборку не под что
    (пересборка по готовому листу, версия ролика с правками). `None` — копии
    нет, читать исходник.
    """
    light = plan_light(src, dst, info, cfg)
    if light is None:
        return None
    light.start()
    try:
        return light.wait()
    finally:
        light.stop()
