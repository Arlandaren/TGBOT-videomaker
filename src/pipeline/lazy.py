"""Кадрированное видео без файла: кадры снимаются с исходника на лету.

Зачем. До рендера ролик пересжимался дважды — нарезка, потом кроп в 1080×1920, —
и рендер тут же раскодировал второй файл обратно. Замер 03.12.2026 на проде
(ролик 44 с, 1331 кадр): нарезка 47 с, кроп 94 с, раскодирование кропа в рендере
25 с, замер яркости по нему же 26 с — при том, что сам исходник раскодируется за
12 с. Поэтому в «ленивом» режиме кроп НЕ пишет `vertical.mp4`: рядом с его
именем ложится описание (`lazy_path`) — исходник и граф фильтров «рез + окно +
цветокор», — а рендер (`fastrender`) и замер яркости (`luma`) читают кадры прямо
этим графом. Кодек работает один раз: на готовом ролике.

Кому нужен настоящий файл (браузер с кадрами видео, маска «титр за головой»,
обычный рендер, дорисовка кадров) — зовёт `ensure_real`: файл соберётся тем же
графом, и описание исчезнет. Так любой путь, который про ленивый режим не знает,
получает то же видео, что и раньше, только позже.

Режим включается руками: `LAZY_VIDEO=1` в окружении (вместе с ним включается
отложенная нарезка, `cut.defer_enabled`).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

from src.core.proc import INTERMEDIATE_PRESET, ProcError, ffmpeg
from src.pipeline.probe import MediaInfo, probe

log = logging.getLogger(__name__)

# Метка, которой кончается граф описания: готовый кадр ролика.
OUT = "[vout]"
# Метка между резом и окном: кадры нарезки в размере исходника.
CUT = "[vcut]"
# Сколько раз собирать настоящий файл: у ffmpeg 7.0 в конце прохода с этим
# графом бывает плавающий сбой (`Assertion best_input >= 0`, 03.12.2026, раз на
# 40 прогонов под нагрузкой) — повтор его снимает.
MATERIALIZE_TRIES = 3

_lock = threading.Lock()


def lazy_enabled() -> bool:
    return os.environ.get("LAZY_VIDEO", "0").strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True, slots=True)
class LazyVideo:
    src: str  # исходник
    cut: str  # граф реза: от `[0:v]`/`[0:a]` до метки `CUT`
    crop: str  # граф окна и цветокора: от `CUT` до `OUT`
    fps: int
    width: int
    height: int
    frames: int
    audio: str  # файл со звуком нарезки (`cut.mp4`)

    @property
    def duration(self) -> float:
        return self.frames / self.fps if self.fps else 0.0

    def inputs(self, graph_tail: str = "", out: str = OUT, *, pick: str = "") -> list[str]:
        """Аргументы ffmpeg: вход и граф до метки `out`.

        `graph_tail` дописывается после `OUT`. `pick` — выражение `select` по
        номерам кадров нарезки: отбор стоит ДО окна и цветокора, и дорогие
        фильтры считают только взятые кадры (замер яркости берёт 3 кадра на
        блок; с отбором в хвосте он шёл втрое дольше, чем по файлу). Время
        кадров отбор не меняет, поэтому окно, которое едет по времени, стоит там же.
        """
        cut = self.cut
        if pick:
            cut = cut.removesuffix(CUT) + f"[allcut];[allcut]select='{pick}'{CUT}"
        graph = f"{cut};{self.crop}" + (f";{OUT}{graph_tail}{out}" if graph_tail else "")
        return ["-i", self.src, "-filter_complex", graph, "-map", out]


def lazy_path(video: str | Path) -> Path:
    video = Path(video)
    return video.with_name(video.name + ".lazy.json")


def write_lazy(video: str | Path, lazy: LazyVideo) -> Path:
    video = Path(video)
    # Файл от прошлого вызова в ту же папку показывал бы другое видео.
    video.unlink(missing_ok=True)
    path = lazy_path(video)
    path.write_text(json.dumps(asdict(lazy), ensure_ascii=False), encoding="utf-8")
    return path


def load_lazy(video: str | Path | None) -> LazyVideo | None:
    """Описание ленивого видео. Нет его — `video` обычный файл."""
    if not video:
        return None
    path = lazy_path(video)
    if not path.is_file():
        return None
    try:
        found = LazyVideo(**json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError) as e:
        raise RuntimeError(f"описание видео не читается: {path} ({e})") from e
    if found.frames <= 0 or not Path(found.src).is_file():
        raise RuntimeError(f"видео описано, но исходника нет: {path}")
    return found


def media_info(video: str | Path) -> MediaInfo:
    """`probe`, который понимает и ленивое видео."""
    lazy = load_lazy(video)
    if lazy is None:
        return probe(video)
    sound = probe(lazy.audio)
    return MediaInfo(
        path=str(video), duration=round(lazy.duration, 3), width=lazy.width,
        height=lazy.height, fps=float(lazy.fps), has_audio=sound.has_audio,
        audio_channels=sound.audio_channels, audio_rate=sound.audio_rate,
        rotation=0, video_codec="h264", bitrate=0,
    )


def ensure_real(video: str | Path | None) -> None:
    """Собрать настоящий файл, если видео ленивое. Иначе — ничего не делает."""
    if not video:
        return
    video = Path(video)
    with _lock:
        lazy = load_lazy(video)
        if lazy is None:
            return
        log.info("видео %s нужно файлом — собираю его из исходника", video.name)
        tmp = video.with_name(video.stem + ".part" + video.suffix)
        args = [
            *lazy.inputs()[:-2], "-i", lazy.audio, "-map", OUT, "-map", "1:a:0?",
            "-c:a", "copy", "-r", str(lazy.fps),
            "-c:v", "libx264", "-preset", INTERMEDIATE_PRESET, "-crf", "18",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(tmp),
        ]
        for attempt in range(1, MATERIALIZE_TRIES + 1):
            try:
                ffmpeg(args, timeout=7200)
                break
            except ProcError as e:
                tmp.unlink(missing_ok=True)
                if attempt == MATERIALIZE_TRIES:
                    raise
                log.warning("сборка %s упала (попытка %d): %s — повторяю",
                            video.name, attempt, str(e)[-300:])
        tmp.replace(video)
        lazy_path(video).unlink(missing_ok=True)
