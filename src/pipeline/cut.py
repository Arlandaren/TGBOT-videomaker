"""M6: применение EDL.cuts.

Склейка делается фильтром `concat` с перекодированием, а не `-c copy`.
Без перекодирования джамп-каты поедут по ключевым кадрам: ffmpeg не умеет резать
между кейфреймами без пересжатия, и стык уползёт на десятые доли секунды —
ровно туда, где стоит первое слово следующего блока.

Отложенная нарезка (`defer_video=True`). Нарезка и кроп — два пересжатия одного
и того же видео подряд: первое в разрешении исходника, второе в 1080×1920. На
минутном ролике это было 27 + 37 с (замер 03.12.2026), а одно пересжатие «рез и
кроп сразу» — 37 с. Поэтому, когда следом идёт кроп, картинка здесь НЕ
пересжимается: `cut.mp4` получает готовый звук и маленькое видео для поиска лица
(каждый пятый кадр в растре детектора), рядом ложатся уменьшенные кадры для
поиска склеек и описание реза (`deferred_path`). Кроп (`crop.autocrop`) находит
описание и режет исходник тем же графом сам. Кому нужна настоящая нарезанная
картинка («Два видео», сборка без кропа) — зовёт без флага, как раньше.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path

from src.core.config import Settings, settings as default_settings
from src.core.edl import EDL, Cut
from src.core.proc import INTERMEDIATE_PRESET, ffmpeg
from src.pipeline.audio import loudnorm_filter, measure_loudness
from src.pipeline.fps import target_fps
from src.pipeline.lazy import lazy_enabled
from src.pipeline.probe import MediaInfo, probe

log = logging.getLogger(__name__)


# Сколько кадров в секунду смотрит детектор лица (`crop.autocrop`, sample_fps).
ANALYSIS_SAMPLE_FPS = 6.0


def defer_enabled() -> bool:
    """Отложенная нарезка включается руками: `CUT_DEFER=1` в окружении.

    ⚠ ВЫКЛЮЧЕНА по умолчанию с 03.12.2026: первый же живой ролик на проде упал
    в проходе кропа — `Assertion best_input >= 0 failed at ffmpeg_filter.c:1923`
    на последних кадрах (ffmpeg, код −6), пользователь получил «не получилось
    смонтировать». Замеры и тесты этого не ловили. Пока причина не найдена и не
    закрыта тестом, ролики режутся по-старому, двумя пересжатиями.
    """
    if lazy_enabled():  # ленивому кропу (`pipeline/lazy.py`) нужна именно такая нарезка
        return True
    return os.environ.get("CUT_DEFER", "0").strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True, slots=True)
class DeferredCut:
    """Нарезка, картинку которой ещё предстоит снять с исходника (докстринг модуля)."""

    src: str  # исходник
    segments: list[tuple[float, float]]  # оставленные куски, секунды исходника
    fps: int  # частота нарезки
    width: int  # кадр исходника после поворота
    height: int
    frames: int  # кадров в нарезке
    step: int  # в `cut.mp4` лежит каждый step-й кадр
    proxy_w: int  # его размер — растр детектора
    proxy_h: int
    thumbs: str  # серые уменьшенные кадры, ВСЕ, сырьём
    thumb_w: int
    thumb_h: int

    @property
    def duration(self) -> float:
        return self.frames / self.fps if self.fps else 0.0

    def graph(self, *, video: str = "[vcut]") -> str:
        """Граф реза до метки `video`. Тот же, каким сняты кадры для анализа.

        Звук в графе есть, хотя наружу не выходит: `concat` выравнивает куски по
        более длинной из дорожек, и без звука картинка легла бы на другую сетку —
        а окна кропа посчитаны по этой.
        """
        fc, _ = _cut_filter(self.segments, has_audio=True, fps=self.fps)
        return f"{fc};[ac]anullsink;[vc]{_grid(self.fps)}{video}"


def _grid(fps: int) -> str:
    """Хвост графа реза: ровная сетка кадров и 8 бит, как было у `cut.mp4`.

    После `concat` время кадра не обязано лежать на сетке (кусок длится столько,
    сколько его более длинная дорожка), и раньше его выравнивал выход `-r`. Здесь
    это делает фильтр — одинаково в проходе анализа и в проходе кропа, иначе
    номера кадров у них разошлись бы.
    """
    return f"fps={fps},format=yuv420p"


def deferred_path(cut: str | Path) -> Path:
    cut = Path(cut)
    return cut.with_name(cut.name + ".deferred.json")


def load_deferred(cut: str | Path) -> DeferredCut | None:
    """Описание отложенной нарезки рядом с `cut.mp4`. Нет его — нарезка обычная."""
    path = deferred_path(cut)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data["segments"] = [(float(a), float(b)) for a, b in data["segments"]]
        found = DeferredCut(**data)
    except (OSError, ValueError, TypeError, KeyError) as e:
        raise RuntimeError(f"описание нарезки не читается: {path} ({e})") from e
    if found.frames <= 0 or not Path(found.thumbs).is_file() or not Path(found.src).is_file():
        raise RuntimeError(f"нарезка отложена, но её файлов нет: {path}")
    return found


def segments_of(edl: EDL) -> list[Cut]:
    return sorted(edl.kept_cuts, key=lambda c: c.src_in)


def build_filter(
    segments: list[Cut],
    *,
    has_audio: bool,
    fps: int,
    audio_filter: str | None = None,
) -> tuple[str, list[str]]:
    """filter_complex для нарезки и склейки + имена выходных лейблов."""
    return _cut_filter(
        [(c.src_in, c.src_out) for c in segments],
        has_audio=has_audio, fps=fps, audio_filter=audio_filter,
    )


def _cut_filter(
    segments: list[tuple[float, float]],
    *,
    has_audio: bool,
    fps: int,
    audio_filter: str | None = None,
) -> tuple[str, list[str]]:
    parts: list[str] = []
    labels: list[str] = []
    for i, (src_in, src_out) in enumerate(segments):
        # fps=... перед trim выравнивает сетку кадров: иначе на стыках дублируются
        # или теряются кадры, и звук уезжает относительно картинки.
        parts.append(
            f"[0:v]trim=start={src_in:.4f}:end={src_out:.4f},"
            f"setpts=PTS-STARTPTS,fps={fps}[v{i}]"
        )
        labels.append(f"[v{i}]")
        if has_audio:
            parts.append(
                f"[0:a]atrim=start={src_in:.4f}:end={src_out:.4f},"
                f"asetpts=PTS-STARTPTS[a{i}]"
            )
            labels.append(f"[a{i}]")

    n = len(segments)
    if has_audio:
        order = "".join(f"[v{i}][a{i}]" for i in range(n))
        parts.append(f"{order}concat=n={n}:v=1:a=1[vc][ac]")
        vout, aout = "[vc]", "[ac]"
        if audio_filter:
            parts.append(f"[ac]{audio_filter}[aout]")
            aout = "[aout]"
        return ";".join(parts), [vout, aout]

    order = "".join(f"[v{i}]" for i in range(n))
    parts.append(f"{order}concat=n={n}:v=1:a=0[vc]")
    return ";".join(parts), ["[vc]"]


def apply_cuts(
    edl: EDL,
    src: str | Path,
    dst: str | Path,
    *,
    info: MediaInfo | None = None,
    normalize_audio: bool = True,
    crf: int = 18,
    preset_speed: str = INTERMEDIATE_PRESET,
    cfg: Settings | None = None,
    defer_video: bool = False,
) -> Path:
    """Исходник + EDL → видео без пауз. Возвращает путь к результату.

    `defer_video` — следом идёт кроп, и картинку пересожмёт он (докстринг модуля).
    """
    cfg = cfg or default_settings
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    info = info or probe(src)
    segments = segments_of(edl)
    # Описание от прошлого вызова в ту же папку: кроп принял бы обычную нарезку
    # за отложенную.
    deferred_path(dst).unlink(missing_ok=True)

    if not segments:
        raise ValueError("в EDL нет kept-кусков: нечего склеивать")

    src_fps = int(round(info.fps)) or cfg.render_fps
    # Частота ПОНИЖАЕТСЯ здесь, а не после кропа (`fps.to_output_fps`): тогда
    # кроп, замеры, маска и рендер сразу работают с меньшим числом кадров, а
    # лишнего прохода ffmpeg нет. Повышение (дорисовка до 60) — по-прежнему
    # после кропа: там кадр уже 1080×1920, а не исходные 4K.
    fps = min(src_fps, target_fps(info.fps, cfg))

    # Резать нечего — весь ролик целиком. Копируем без второго пересжатия.
    if (
        fps == src_fps
        and len(segments) == 1
        and segments[0].src_in <= 0.01
        and segments[0].src_out >= info.duration - 0.01
    ):
        if not normalize_audio or not info.has_audio:
            log.info("нарезка не требуется, копирую поток")
            ffmpeg(["-i", str(src), "-c", "copy", "-movflags", "+faststart", str(dst)], timeout=1800)
            return dst

    audio_filter = None
    if normalize_audio and info.has_audio:
        audio_filter = loudnorm_filter(measure_loudness(src))

    dropped = sum(c.duration for c in edl.cuts if not c.kept)
    # Без звука у `cut.mp4` не осталось бы дорожки, по которой меряется длина
    # нарезки, — такой ролик режется по-старому.
    if defer_video and defer_enabled() and info.has_audio and info.width > 0 and info.height > 0:
        log.info(
            "нарезка (картинку снимет кроп): %d кусков, вырезано %.1f с из %.1f с",
            len(segments), dropped, info.duration,
        )
        _defer(segments, src, dst, info=info, fps=fps, audio_filter=audio_filter)
        return dst

    fc, outputs = build_filter(segments, has_audio=info.has_audio, fps=fps, audio_filter=audio_filter)

    args = ["-i", str(src), "-filter_complex", fc]
    for label in outputs:
        args += ["-map", label]
    args += [
        "-c:v", "libx264", "-preset", preset_speed, "-crf", str(crf),
        "-pix_fmt", "yuv420p", "-r", str(fps),
    ]
    from src.core.video_limits import LONG_VIDEO_SECONDS
    if info.duration > LONG_VIDEO_SECONDS:
        # The intermediate is consumed by the 720p long render. Bound disk
        # amplification rather than allowing CRF alone to inflate it.
        args += ["-maxrate", "1500k", "-bufsize", "3000k"]
    if info.has_audio:
        args += ["-c:a", "aac", "-b:a", "128k" if info.duration > LONG_VIDEO_SECONDS else "192k", "-ar", "48000"]
    args += ["-movflags", "+faststart", str(dst)]

    log.info(
        "нарезка: %d кусков, вырезано %.1f с из %.1f с",
        len(segments), dropped, info.duration,
    )
    ffmpeg(args, timeout=7200)
    return dst


def _defer(
    segments: list[Cut],
    src: Path,
    dst: Path,
    *,
    info: MediaInfo,
    fps: int,
    audio_filter: str | None,
) -> None:
    """Звук нарезки и кадры для анализа — за один проход по исходнику."""
    # Локально: кроп тянет OpenCV, а обычной нарезке он не нужен.
    from src.pipeline.crop import CUT_THUMB_WIDTH, analyze_scale

    def even(v: float) -> int:
        return max(2, int(round(v / 2)) * 2)

    k = analyze_scale(info.width, info.height)
    proxy_w, proxy_h = even(info.width * k), even(info.height * k)
    thumb_w = CUT_THUMB_WIDTH
    thumb_h = even(thumb_w * info.height / info.width)
    step = max(1, int(round(fps / ANALYSIS_SAMPLE_FPS)))
    thumbs = dst.with_name(dst.name + ".thumbs.gray")

    fc, outputs = build_filter(segments, has_audio=True, fps=fps, audio_filter=audio_filter)
    resize = "area" if k < 1.0 else "bicubic"
    fc += (
        f";[vc]{_grid(fps)},split=2[an_t][an_p]"
        f";[an_t]scale={thumb_w}:{thumb_h}:flags=area,format=gray[thumbs]"
        f";[an_p]select='not(mod(n\\,{step}))',scale={proxy_w}:{proxy_h}:flags={resize}[proxy]"
    )
    ffmpeg(
        [
            "-i", str(src), "-filter_complex", fc,
            # Видео для детектора: кадров мало, они маленькие, а качество — с
            # запасом, чтобы лицо не плыло от сжатия.
            "-map", "[proxy]", "-map", outputs[1],
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", "-pix_fmt", "yuv420p",
            "-fps_mode", "passthrough",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-movflags", "+faststart", str(dst),
            "-map", "[thumbs]", "-fps_mode", "passthrough", "-f", "rawvideo", str(thumbs),
        ],
        timeout=7200,
    )
    frames = thumbs.stat().st_size // (thumb_w * thumb_h)
    if frames <= 0:
        raise RuntimeError("нарезка не дала ни одного кадра")
    meta = DeferredCut(
        src=str(src), segments=[(c.src_in, c.src_out) for c in segments], fps=fps,
        width=info.width, height=info.height, frames=frames, step=step,
        proxy_w=proxy_w, proxy_h=proxy_h,
        thumbs=str(thumbs), thumb_w=thumb_w, thumb_h=thumb_h,
    )
    deferred_path(dst).write_text(json.dumps(asdict(meta), ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":  # python -m src.pipeline.cut in.mp4 edl.json out.mp4
    import json
    import sys

    from src.core.logging import setup_logging

    setup_logging(default_settings.log_level)
    source, edl_path, out = sys.argv[1], sys.argv[2], sys.argv[3]
    edl_obj = EDL(**json.loads(Path(edl_path).read_text(encoding="utf-8")))
    print(apply_cuts(edl_obj, source, out))
