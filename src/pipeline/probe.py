"""M1: ffprobe → длительность, fps, разрешение, наличие звука."""

from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import dataclass, asdict
from fractions import Fraction
from pathlib import Path

from src.core.proc import ProcError, ffmpeg, run

log = logging.getLogger(__name__)

# Крайний срок на чтение метаданных. Щедрый: файл может лежать на сетевом томе
# локального Bot API и читаться вхолодную. Но не бесконечный — ffprobe зовут и
# из бота, и из приложения, где зависший вызов виден пользователю сразу.
PROBE_TIMEOUT = 120
# Передаточные функции HDR: HLG (айфон, Android) и PQ (HDR10, Dolby Vision 5).
HDR_TRANSFERS = frozenset({"arib-std-b67", "smpte2084"})


@dataclass(slots=True)
class MediaInfo:
    path: str
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool
    audio_channels: int
    audio_rate: int
    rotation: int  # градусы из side data; после поворота ширина/высота уже поменяны местами
    video_codec: str
    bitrate: int
    # Передаточная функция картинки (`color_transfer` ffprobe): у HDR с айфона —
    # `arib-std-b67` (HLG), у HDR10 — `smpte2084` (PQ). Пусто — не указана.
    transfer: str = ""

    @property
    def is_hdr(self) -> bool:
        """Картинка в HDR: без перевода в обычный цвет она выходит серой и
        блёклой (ролик Кирилла 11.12.2026 с айфона, «видео серое»)."""
        return self.transfer in HDR_TRANSFERS

    @property
    def is_vertical(self) -> bool:
        return self.height >= self.width

    @property
    def aspect(self) -> float:
        return self.width / self.height if self.height else 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def _rate(stream: dict, key: str) -> float:
    val = stream.get(key)
    if not val or val in ("0/0", "0"):
        return 0.0
    try:
        return float(Fraction(val))
    except (ZeroDivisionError, ValueError):
        return 0.0


# Средняя частота — это кадры, делённые на длину дорожки, и длина последнего
# кадра в ней то есть, то нет: копия файла с iPhone без пересжатия (`clean_source`)
# дала 30.016 к/с вместо 29.999 при тех же 1738 кадрах и номинале 30/1. Такой
# шум меньше этой доли от номинала и номиналом же и считается — иначе этап
# частоты (`fps.to_output_fps`, допуск 0.01 к/с) гнал бы ролик лишним проходом.
# Настоящая переменная частота (номинал 120, в среднем 29.8) сюда не попадает.
FPS_SNAP = 0.002


def _fps(stream: dict) -> float:
    avg, nominal = _rate(stream, "avg_frame_rate"), _rate(stream, "r_frame_rate")
    if avg > 0 and nominal > 0 and abs(avg - nominal) <= nominal * FPS_SNAP:
        return round(nominal, 3)
    for f in (avg, nominal):
        if f > 0:
            return round(f, 3)
    return 30.0


def _rotation(stream: dict) -> int:
    for sd in stream.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                return int(round(float(sd["rotation"]))) % 360
            except (TypeError, ValueError):
                pass
    tags = stream.get("tags") or {}
    if "rotate" in tags:
        try:
            return int(float(tags["rotate"])) % 360
        except (TypeError, ValueError):
            pass
    return 0


def _decodable(stream: dict) -> bool:
    """ffmpeg знает кодек дорожки. `apac` и `mebx` с iPhone он не знает."""
    return (stream.get("codec_name") or "unknown") != "unknown"


def _is_cover(stream: dict) -> bool:
    """Картинка-обложка: в контейнере она «видео», но кадр у неё один."""
    return bool((stream.get("disposition") or {}).get("attached_pic"))


def main_streams(streams: list[dict]) -> tuple[dict | None, dict | None]:
    """Дорожки, из которых монтируется ролик: картинка и звук.

    Первая годная, а не просто первая: обложка может стоять раньше видео, а
    звук с iPhone, который ffmpeg не читает (`apac`), — раньше обычного. Если
    годной нет, берётся первая какая есть — пусть упадёт там, где её читают,
    с внятной ошибкой, а не тихо пропадёт.
    """
    videos = [s for s in streams if s.get("codec_type") == "video"]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    video = next((s for s in videos if _decodable(s) and not _is_cover(s)), videos[0] if videos else None)
    audio = next((s for s in audios if _decodable(s)), audios[0] if audios else None)
    return video, audio


def _ffprobe(path: Path) -> dict:
    out = run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        timeout=PROBE_TIMEOUT,
    )
    return json.loads(out)


# Перекладка исходника — копия пакетов без пересжатия: на минутном ролике с
# телефона это секунды. Крайний срок с запасом на гигабайтный файл.
CLEAN_TIMEOUT = 900


def clean_source(src: str | Path, work_dir: str | Path, *, name: str = "source-clean") -> Path:
    """Исходник, в котором ровно одна картинка и один звук.

    Телефоны кладут в файл больше, чем видео со звуком. iPhone пишет вторую
    звуковую дорожку `apac` (пространственный звук) и пачку служебных `mebx`;
    в других файлах бывают обложки, субтитры, вторые языки. Каждый этап
    монтажа выбирал дорожки сам, и этап, который копировал «весь звук», ронял
    ролик: 06–07.12.2026 так упали три ролика с iPhone на «Кадрирую 9:16».
    Чинить этапы по одному — значит ждать следующего такого файла. Поэтому
    лишнее снимается один раз на входе, и дальше монтаж видит чистый файл.

    Файл без лишнего возвращается как есть. Перекладка не удалась или дала не
    тот файл (другая длина, размер, поворот) — тоже исходник как есть: монтаж
    тогда идёт так же, как шёл без этой страховки.
    """
    src = Path(src)
    try:
        data = _ffprobe(src)
    except (ProcError, ValueError, subprocess.TimeoutExpired):
        return src  # нечитаемый файл — пусть его разберёт `probe` со своей ошибкой
    streams = data.get("streams", [])
    video, audio = main_streams(streams)
    if video is None:
        return src
    keep = [s for s in (video, audio) if s is not None]
    if len(streams) == len(keep):
        return src

    before = probe(src)
    maps = [arg for s in keep for arg in ("-map", f"0:{s['index']}")]
    # Тот же контейнер, что у исходника: раз он держал эти кодеки, примет их и
    # теперь. mkv — запасной: он принимает почти любой кодек.
    for suffix in dict.fromkeys([src.suffix.lower() or ".mp4", ".mkv"]):
        dst = Path(work_dir) / f"{name}{suffix}"
        try:
            ffmpeg(["-i", str(src), *maps, "-c", "copy", "-map_metadata", "0", str(dst)], timeout=CLEAN_TIMEOUT)
            after = probe(dst)
        except (ProcError, ValueError, FileNotFoundError, subprocess.TimeoutExpired):
            dst.unlink(missing_ok=True)
            continue
        same = (
            (after.width, after.height, after.rotation) == (before.width, before.height, before.rotation)
            and after.has_audio == before.has_audio
            and abs(after.duration - before.duration) <= 0.5
        )
        if same:
            log.info(
                "исходник: сняты лишние дорожки (%d из %d: %s) — дальше %s",
                len(streams) - len(keep), len(streams),
                ", ".join(sorted({s.get("codec_tag_string") or s.get("codec_name") or "?"
                                  for s in streams if s not in keep})),
                dst.name,
            )
            return dst
        log.warning(
            "исходник: перекладка дала другой файл (%sx%s %s° %.2f с против %sx%s %s° %.2f с) — беру как есть",
            after.width, after.height, after.rotation, after.duration,
            before.width, before.height, before.rotation, before.duration,
        )
        dst.unlink(missing_ok=True)
        return src
    log.warning("исходник: лишние дорожки снять не вышло — беру как есть")
    return src


def is_playable(path: str | Path) -> bool:
    """Файл читается целиком, а не только начало.

    Оборванный ffmpeg оставляет mp4 без moov-атома: размер большой, а файл
    нечитаем. Такой промежуточный результат обязан отсеиваться там, где он
    появился, а не всплывать сообщением про moov в рендерере.
    """
    try:
        probe(path)
        return True
    except (ProcError, ValueError, FileNotFoundError):
        return False
    except subprocess.TimeoutExpired:
        # Вопрос был «цел ли файл», и зависший ffprobe на него уже ответил.
        # Пробросить тайм-аут значило бы обойти ветку с внятной ошибкой про
        # оборванную нарезку и показать пользователю «мы записали ошибку».
        return False


def probe(path: str | Path) -> MediaInfo:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    data = _ffprobe(path)
    streams = data.get("streams", [])
    fmt = data.get("format", {})

    video, audio = main_streams(streams)
    if video is None:
        raise ValueError(f"в файле нет видеодорожки: {path}")

    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)
    rot = _rotation(video)
    # ffmpeg сам применяет поворот при декодировании; логические размеры — с учётом него.
    if rot in (90, 270):
        width, height = height, width

    duration = 0.0
    for src in (fmt.get("duration"), video.get("duration")):
        try:
            duration = float(src)
            break
        except (TypeError, ValueError):
            continue
    if duration <= 0:
        # Контейнер без длительности (например, сырой поток) — считаем по пакетам.
        got = run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "packet=pts_time",
                "-of",
                "csv=p=0",
                str(path),
            ],
            timeout=PROBE_TIMEOUT,
        ).strip().splitlines()
        duration = float(got[-1]) if got else 0.0

    return MediaInfo(
        path=str(path),
        duration=round(duration, 3),
        width=width,
        height=height,
        fps=_fps(video),
        has_audio=audio is not None,
        audio_channels=int((audio or {}).get("channels") or 0),
        audio_rate=int((audio or {}).get("sample_rate") or 0),
        rotation=rot,
        video_codec=video.get("codec_name", "?"),
        bitrate=int(fmt.get("bit_rate") or 0),
        transfer=str(video.get("color_transfer") or ""),
    )


if __name__ == "__main__":  # python -m src.pipeline.probe file.mp4
    import sys

    print(json.dumps(probe(sys.argv[1]).to_dict(), indent=2, ensure_ascii=False))
