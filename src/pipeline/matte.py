"""Маска человека для заголовка за головой (`src/core/behind.py`).

Титр первых секунд может уйти ЗА голову: рендерер накладывает на блок титра
покадровую маску «не человек», и текст исчезает там, где стоит голова. Маску
считает этот модуль — моделью MODNet через onnxruntime, на CPU.

Считается она не на весь ролик, а только на кадры жизни титра (секунда с
хвостом, ~40 кадров): это и делает приём возможным на сервере без видеокарты.

Порядок: `measure_behind` решает, есть ли вообще что мерить (титр в плане, нет
картинки поверх, кадр не поделён), и запускает ДОЧЕРНИЙ процесс
(`python -m src.pipeline.matte`). Тот читает кадры, гонит модель, проверяет по
маске, что приём выглядит хорошо (`behind.verdict`), подбирает место титра
(`behind.pick_shift`) и пишет маски. Отдельный процесс — это жёсткий срок и
память, которая возвращается целиком: у воркера 4 ГБ на всё.

Ни одна функция верхнего уровня не бросает исключений: любой сбой означает
обычный титр, а не ролик без титра и тем более не упавшую задачу.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np

from src.core.behind import (
    BehindDecision,
    Coverage,
    TitleBoxes,
    pick_shift,
    block_boxes,
    span_frames,
    title_boxes,
    verdict,
)
from src.core.config import Settings, settings as default_settings
from src.core.edl import EDL
from src.core.geometry import Rect
from src.core.preset import Preset, load_preset
from src.core.proc import ProcError, deadline
from src.core.render_plan import build_plan
from src.core.track import FaceTrack
from src.pipeline.probe import probe

log = logging.getLogger(__name__)

MODELS_DIR = Path(__file__).resolve().parents[2] / "assets" / "models"
MODEL = MODELS_DIR / "modnet_photographic_portrait_matting.onnx"
# Файл, под который подобраны пороги `behind`. Другой файл — другие маски.
MODEL_SHA256 = "07c308cf0fc7e6e8b2065a12ed7fc07e1de8febb7dc7839d7b7f15dd66584df9"
# Вырез говорящего в сцене — моделью для ВИДЕО RVM (Robust Video Matting,
# MobileNetV3): она помнит прошлые кадры, поэтому край не дрожит, а быстро
# движущаяся рука с деньгами не становится полупрозрачной, как у MODNet между
# опорными кадрами (сравнение на ролике Кирилла 11.12.2026). Лицензия GPL-3:
# модель работает на своём сервере и никому не раздаётся.
VIDEO_MODEL = MODELS_DIR / "rvm_mobilenetv3_fp32.onnx"
VIDEO_MODEL_SHA256 = "88d4531297118f595bf2fd60f6f566aec2e559393802d1f436c380f0cbbd2828"
# Растр модели, ширина и высота: стороны кратны 32, пропорция — кадр 9:16.
# Замер на сервере (3 ядра): 0.25 с на кадр и 290 МБ; край по волосам при этом
# неотличим от растра 576×1024, который вдвое медленнее.
MODEL_SIZE = (384, 672)
# Маска пишется в половину кадра: мягкий край даёт билинейное растяжение в
# браузере, а файл выходит в четыре раза легче.
MASK_SCALE = 0.5
# На сколько титр можно сдвинуть по вертикали, доли высоты кадра.
SHIFTS = tuple(round(-0.06 + 0.01 * i, 2) for i in range(13))
# Трек лица на кадрах титра обязан быть уверенным: без головы прятать не за что.
FACE_MIN_CONF = 0.5
DECODE_TIMEOUT = 60.0

Estimator = Callable[[np.ndarray], np.ndarray]


# --------------------------------------------------------------------------- кадры


def decode_span(
    video: str | Path, first: int, last: int, size: tuple[int, int], *, threads: int = 0,
    timeout: float = DECODE_TIMEOUT,
) -> np.ndarray:
    """Кадры `first..last` включительно, ужатые до `size`, rgb24: `[n, h, w, 3]`.

    Номера — кадры ФАЙЛА по порядку (`select` по `n`), а не время: маска обязана
    лечь на тот же кадр, что нарисует рендерер. Декодирование обрывается сразу
    после последнего нужного кадра.

    Ленивое видео (`pipeline/lazy.py`) файлом не собирается: кадры снимаются с
    исходника его же графом, отбор стоит до окна и цветокора.
    """
    from src.pipeline.lazy import load_lazy

    width, height = size
    count = last - first + 1
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error"]
    if threads > 0:
        cmd += ["-threads", str(threads)]
    pick = rf"between(n\,{first}\,{last})"
    shrink = f"scale={width}:{height}:flags=area"
    lazy = load_lazy(video)
    if lazy is not None:
        source = lazy.inputs(shrink, "[matte]", pick=pick)
    else:
        source = ["-i", str(video), "-vf", f"select='{pick}',{shrink}"]
    cmd += [
        *source,
        "-fps_mode", "passthrough",
        "-frames:v", str(count),
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        with deadline(proc, timeout):
            assert proc.stdout is not None
            raw = proc.stdout.read()
    finally:
        if proc.poll() is None:
            proc.kill()
        if proc.stdout is not None:
            proc.stdout.close()
        proc.wait()
    frame = width * height * 3
    got = len(raw) // frame
    return np.frombuffer(raw[: got * frame], dtype=np.uint8).reshape(got, height, width, 3)


def dump_spans(
    video: str | Path, spans: Sequence[tuple[int, int]], out: Path, *,
    size: tuple[int, int] = (0, 0), threads: int = 0, timeout: float = DECODE_TIMEOUT,
) -> None:
    """Кадры нескольких отрезков ленивого видео подряд в один файл rgb24.

    Отрезки идут по возрастанию и не пересекаются. Проход обрывается после
    последнего нужного кадра.
    """
    from src.pipeline.lazy import load_lazy

    lazy = load_lazy(video)
    if lazy is None:
        raise RuntimeError("dump_spans: видео не ленивое")
    width, height = size if size[0] > 0 else MODEL_SIZE
    pick = "+".join(rf"between(n\,{a}\,{b})" for a, b in spans)
    count = sum(b - a + 1 for a, b in spans)
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y"]
    if threads > 0:
        cmd += ["-threads", str(threads)]
    cmd += [
        *lazy.inputs(f"scale={width}:{height}:flags=area", "[matte]", pick=pick),
        "-fps_mode", "passthrough", "-frames:v", str(count),
        "-f", "rawvideo", "-pix_fmt", "rgb24", str(out),
    ]
    subprocess.run(cmd, check=True, timeout=timeout, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def read_span(raw: str | Path, offset: int, count: int, size: tuple[int, int]) -> np.ndarray:
    """Кадры из файла `dump_spans`: `count` штук с номера `offset`."""
    width, height = size
    frame = width * height * 3
    have = Path(raw).stat().st_size // frame
    got = max(0, min(count, have - offset))
    if got == 0:
        return np.zeros((0, height, width, 3), dtype=np.uint8)
    data = np.fromfile(raw, dtype=np.uint8, count=got * frame, offset=offset * frame)
    return data.reshape(got, height, width, 3)


# --------------------------------------------------------------------------- модель


def make_estimator(model: str | Path = MODEL, *, threads: int = 3) -> Estimator:
    """Модель как функция «кадры → маски человека» (`[n, h, w]`, 0..1)."""
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = max(1, threads)
    options.inter_op_num_threads = 1
    # Арена держит память до конца процесса; он короткий, но у воркера 4 ГБ на всё.
    options.enable_cpu_mem_arena = False
    session = ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
    name = session.get_inputs()[0].name

    def estimate(frames: np.ndarray) -> np.ndarray:
        out = np.empty(frames.shape[:3], dtype=np.float32)
        for i, frame in enumerate(frames):
            x = ((frame.astype(np.float32) / 255.0 - 0.5) / 0.5).transpose(2, 0, 1)[None]
            out[i] = session.run(None, {name: x})[0][0, 0]
        return np.clip(out, 0.0, 1.0)

    return estimate


def make_video_estimator(
    model: str | Path = VIDEO_MODEL, *, threads: int = 3, ratio: float = 0.5,
) -> Estimator:
    """RVM как функция «кадры подряд → маски человека» (`[n, h, w]`, 0..1).

    Кадры обязаны идти подряд: модель несёт состояние от кадра к кадру. `ratio`
    — во сколько раз сеть уменьшает кадр для основной части; край она
    уточняет на полном кадре сама.
    """
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = max(1, threads)
    options.inter_op_num_threads = 1
    options.enable_cpu_mem_arena = False
    session = ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
    scale = np.array([ratio], np.float32)

    def estimate(frames: np.ndarray) -> np.ndarray:
        out = np.empty(frames.shape[:3], dtype=np.float32)
        state = [np.zeros((1, 1, 1, 1), np.float32)] * 4
        for i, frame in enumerate(frames):
            x = (frame.astype(np.float32) / 255.0).transpose(2, 0, 1)[None]
            _fgr, pha, *state = session.run(None, {
                "src": x, "r1i": state[0], "r2i": state[1], "r3i": state[2], "r4i": state[3],
                "downsample_ratio": scale,
            })
            out[i] = pha[0, 0]
        return np.clip(out, 0.0, 1.0)

    return estimate


def refine(mattes: np.ndarray) -> np.ndarray:
    """Край маски: чуть внутрь и без «кипения» между кадрами.

    Текст поверх пары выбившихся волосков не виден никому; кайма цвета фона,
    съедающая букву, видна сразу. Поэтому маска человека сжимается на пиксель и
    слегка размывается. Медиана по трём соседним кадрам гасит дрожание края:
    модель кадры между собой не связывает.
    """
    import cv2

    kernel = np.ones((3, 3), np.uint8)
    spatial = np.stack(
        [cv2.GaussianBlur(cv2.erode(m, kernel), (0, 0), 0.7) for m in mattes]
    ).astype(np.float32)
    if len(spatial) < 3:
        return spatial
    padded = np.concatenate([spatial[:1], spatial, spatial[-1:]])
    return np.median(np.stack([padded[:-2], padded[1:-1], padded[2:]]), axis=0).astype(np.float32)


# --------------------------------------------------------------------------- замер


def _mean(matte: np.ndarray, rect: Rect, frame: tuple[int, int]) -> float:
    """Средняя маска в прямоугольнике кадра. Мимо кадра — ноль: там человека нет."""
    h, w = matte.shape
    sx, sy = w / frame[0], h / frame[1]
    x0, x1 = int(round(rect.x * sx)), int(round((rect.x + rect.width) * sx))
    y0, y1 = int(round(rect.y * sy)), int(round((rect.y + rect.height) * sy))
    x0, x1 = max(0, x0), min(w, x1)
    y0, y1 = max(0, y0), min(h, y1)
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return float(matte[y0:y1, x0:x1].mean())


def coverage(
    matte: np.ndarray, boxes: TitleBoxes, frame: tuple[int, int], dy: float = 0.0
) -> Coverage:
    """Что человек закрывает на этом кадре, если титр сдвинуть на `dy` пикселей."""
    big = Rect(boxes.big.x, boxes.big.y + dy, boxes.big.width, boxes.big.height)
    top = Rect(big.x, big.y, big.width, big.height * 0.45)
    column = big.width / boxes.letters
    letters = [
        _mean(matte, Rect(big.x + i * column, big.y, column, big.height), frame)
        for i in range(boxes.letters)
    ]
    small = 0.0
    if boxes.small is not None:
        s = boxes.small
        small = _mean(matte, Rect(s.x, s.y + dy, s.width, s.height), frame)

    h, w = matte.shape
    sx, sy = w / frame[0], h / frame[1]
    x0, x1 = max(0, int(big.x * sx)), min(w, int((big.x + big.width) * sx) + 1)
    y0, y1 = max(0, int(big.y * sy)), min(h, int((big.y + big.height) * sy) + 1)
    band = matte[y0:y1, x0:x1]
    soft = float(((band > 0.1) & (band < 0.9)).mean()) if band.size else 0.0
    return Coverage(
        big=_mean(matte, big, frame),
        big_top=_mean(matte, top, frame),
        letter=max(letters, default=0.0),
        small=small,
        soft=soft,
    )


def write_masks(
    mattes: np.ndarray, out_dir: Path, frames: Sequence[int], size: tuple[int, int]
) -> None:
    """Маски «не человек» по файлу на кадр: `NNNNN.png`, альфа = 1 − человек.

    Имя — номер кадра выходного ролика, пять цифр: так его собирает рендерер
    (`Behind.tsx`). Альфа, а не яркость: CSS `mask-image` по умолчанию режет
    по альфе.
    """
    from PIL import Image

    out_dir.mkdir(parents=True, exist_ok=True)
    for n, matte in zip(frames, mattes):
        alpha = Image.fromarray(np.uint8(np.round((1.0 - matte) * 255))).resize(
            size, Image.BILINEAR
        )
        mask = Image.new("LA", size, (255, 255))
        mask.putalpha(alpha)
        mask.save(out_dir / f"{n:05d}.png", optimize=False)


def _between(mattes: np.ndarray, keys: Sequence[int], count: int) -> np.ndarray:
    """Маски всех `count` кадров по маскам опорных: между опорными — линейно."""
    out = np.empty((count, *mattes.shape[1:]), dtype=np.float32)
    for n in range(count):
        k = int(np.searchsorted(keys, n, side="right")) - 1
        if k >= len(keys) - 1:
            out[n] = mattes[-1]
            continue
        t = (n - keys[k]) / (keys[k + 1] - keys[k])
        out[n] = mattes[k] * (1 - t) + mattes[k + 1] * t
    return out


# --------------------------------------------------------------------------- дочерний процесс


def run_request(request: dict[str, Any], *, estimator: Estimator | None = None) -> BehindDecision:
    """Посчитать маски и решить, уходит ли титр за голову. Работа дочернего процесса."""
    t0 = time.perf_counter()
    first, last, step = int(request["first"]), int(request["last"]), int(request.get("step", 1))
    frame = (int(request["frame"][0]), int(request["frame"][1]))
    out_dir = Path(request["out_dir"])
    boxes = TitleBoxes(
        big=Rect(*request["big"]),
        small=Rect(*request["small"]) if request.get("small") else None,
        letters=int(request["letters"]),
    )

    def refuse(reason: str) -> BehindDecision:
        shutil.rmtree(out_dir, ignore_errors=True)
        return BehindDecision(
            first=first, last=last, reason=reason, seconds=round(time.perf_counter() - t0, 2)
        )

    size = tuple(request.get("size") or MODEL_SIZE)
    if request.get("raw"):
        # Кадры уже сняты общим проходом (`measure_blocks`, ленивое видео).
        frames = read_span(
            request["raw"], int(request.get("offset", 0)), last - first + 1,
            (int(size[0]), int(size[1])),
        )
    else:
        frames = decode_span(
            request["video"], first, last, (int(size[0]), int(size[1])),
            threads=int(request.get("ffmpeg_threads", 0)),
        )
    if len(frames) < last - first + 1:
        return refuse(f"видео кончилось раньше титра: {len(frames)} кадров из {last - first + 1}")

    estimate = estimator or make_estimator(
        request.get("model") or MODEL, threads=int(request.get("threads", 3))
    )
    # На 60 fps модель идёт через кадр: маска соседнего кадра — та же с точностью,
    # которой не видно, а время вдвое меньше.
    # Блок субтитров (`blend`): модель идёт по опорным кадрам, между ними маска
    # плавно переходит — голова на таких блоках стоит (`BLOCK_DRIFT`), а модель
    # на сервере считает кадр полсекунды.
    blend = bool(request.get("blend")) and step > 1
    keys = list(range(0, len(frames), step))
    if blend and keys[-1] != len(frames) - 1:
        keys.append(len(frames) - 1)
    picked = frames[keys]
    mattes = refine(estimate(picked))

    table = {
        dy: [coverage(m, boxes, frame, dy) for m in mattes]
        for dy in (float(s) for s in request["shifts"])
    }
    dy = pick_shift(table)
    if dy is None:
        at_rest = min(table, key=abs) if table else 0.0
        return refuse(verdict(table.get(at_rest, [])) or "нет подходящего места для титра")

    numbers = list(range(first, last + 1))
    full = _between(mattes, keys, len(numbers)) if blend else (
        np.repeat(mattes, step, axis=0)[: len(numbers)])
    mask_size = (max(2, round(frame[0] * MASK_SCALE)), max(2, round(frame[1] * MASK_SCALE)))
    shutil.rmtree(out_dir, ignore_errors=True)
    write_masks(full, out_dir, numbers, mask_size)
    covers = sorted(c.big for c in table[dy])
    return BehindDecision(
        dir=str(out_dir),
        first=first,
        last=last,
        dy=dy,
        cover=round(covers[len(covers) // 2], 3),
        seconds=round(time.perf_counter() - t0, 2),
    )


def main() -> None:
    """`python -m src.pipeline.matte`: запрос JSON на stdin → решение JSON на stdout."""
    request = json.loads(sys.stdin.read())
    if request.get("mode") == "cutout":
        try:
            answer = run_cutout(request)
        except Exception as e:  # noqa: BLE001 — сбой маски не должен стоить ролика
            shutil.rmtree(request.get("out_dir", ""), ignore_errors=True)
            answer = {"ok": False, "reason": f"сбой расчёта маски: {e}"}
        sys.stdout.write(json.dumps(answer, ensure_ascii=False))
        return
    try:
        decision = run_request(request)
    except Exception as e:  # noqa: BLE001 — сбой маски не должен стоить ролика
        shutil.rmtree(request.get("out_dir", ""), ignore_errors=True)
        decision = BehindDecision(reason=f"сбой расчёта маски: {e}")
    sys.stdout.write(decision.model_dump_json())


def _in_child(request: dict[str, Any], timeout: float) -> BehindDecision:
    """Запустить расчёт отдельным процессом с жёстким сроком."""
    out = subprocess.run(
        [sys.executable, "-m", "src.pipeline.matte"],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(Path(__file__).resolve().parents[2]),
    )
    if out.returncode != 0:
        raise ProcError(f"расчёт маски упал: {out.stderr.strip()[-400:]}")
    return BehindDecision.model_validate_json(out.stdout)


# --------------------------------------------------------------------------- вход


def _xywh(rect: Rect) -> list[float]:
    return [rect.x, rect.y, rect.width, rect.height]


def model_ok(model: Path = MODEL) -> bool:
    """На месте ли файл модели — тот самый, под который подобраны пороги."""
    try:
        return hashlib.sha256(model.read_bytes()).hexdigest() == MODEL_SHA256
    except OSError:
        return False


def measure_behind(
    edl: EDL,
    video: str | Path,
    work: str | Path,
    *,
    preset: Preset | None = None,
    apply_cuts: bool = True,
    track: FaceTrack | None = None,
    cfg: Settings | None = None,
    runner: Callable[[dict[str, Any], float], BehindDecision] | None = None,
) -> BehindDecision | None:
    """Решение «титр за головой» для этого ролика или `None`, если мерить нечего.

    `None` и решение с причиной отказа значат одно и то же для рендера — титр
    рисуется как раньше; разница только в том, запускалась ли модель. Маски
    лежат в `work/matte/title`, старые перед расчётом стираются.
    """
    cfg = cfg or default_settings
    out_dir = Path(work) / "matte" / "title"
    shutil.rmtree(out_dir.parent, ignore_errors=True)
    try:
        decision = _measure(edl, Path(video), out_dir, preset, apply_cuts, track, cfg, runner)
    except Exception as e:  # noqa: BLE001 — приём важен, но ролик важнее
        log.warning("титр за головой пропущен: %s", e)
        shutil.rmtree(out_dir.parent, ignore_errors=True)
        decision = None
    # Обычные блоки — после титра: его отказ стирает всю папку масок.
    blocks_dir = Path(work) / "matte" / "blocks"
    try:
        blocks = measure_blocks(
            edl, Path(video), blocks_dir, preset, apply_cuts, track, cfg, runner
        )
    except Exception as e:  # noqa: BLE001 — то же: ролик важнее приёма
        log.warning("блоки за головой пропущены: %s", e)
        shutil.rmtree(blocks_dir, ignore_errors=True)
        blocks = []
    if blocks:
        decision = decision or BehindDecision(reason="титра за головой нет")
        decision.blocks = blocks
    return decision


# --------------------------------------------------------------------------- блоки за головой

# Темы, где обычный блок субтитров может встать на уровень головы и уйти за
# неё, как в образце владельца (ролик Brandly, 04.12.2026: «На закате» между
# головами). Остальным темам приём не заказывали.
BLOCK_THEMES = frozenset({"spotlight"})
BLOCKS_MAX = 2  # столько блоков на ролик уходит за голову: каждый — кадры браузера
BLOCKS_TRIED = 4  # столько кандидатов меряем: каждый замер — секунды модели
BLOCKS_GAP_S = 6.0  # пауза между такими блоками: приём, а не правило
BLOCK_MIN_S = 1.0  # короче блок прочитать за головой не успеть
# Куда целимся: низ большого слова на столько его высот ниже макушки.
BLOCK_SINK = 0.35
# Вокруг цели пробуем сдвиги, доля высоты кадра.
BLOCK_SHIFTS = tuple(round(-0.05 + 0.0125 * i, 4) for i in range(9))
# Лицо не мельче этой доли высоты кадра и не уходит за блок дальше этой доли.
BLOCK_FACE_MIN = 0.09
BLOCK_DRIFT = 0.06
# Сколько кадров в секунду видит модель; остальные маски — переход между ними.
BLOCK_KEYS_PER_S = 6
# Макушка выше центра рамки лица на столько её высот (рамка детектора — лицо
# без волос).
HEAD_TOP = 0.8


def measure_blocks(
    edl: EDL,
    video: Path,
    out_root: Path,
    preset: Preset | None,
    apply_cuts: bool,
    track: FaceTrack | None,
    cfg: Settings,
    runner: Callable[[dict[str, Any], float], BehindDecision] | None = None,
) -> list[BehindDecision]:
    """Какие обычные блоки субтитров уходят за голову и куда они для этого встают.

    Блок по умолчанию стоит внизу. Кандидат — блок, у которого большое слово на
    ПОСЛЕДНЕЙ строке (строка под ним легла бы на лицо). Для каждого место
    подбирается по маске человека тем же судом, что у титра (`behind.verdict`):
    голова закрывает малую часть слова, верх букв и подпись над ним чисты. Не
    прошёл — блок остаётся внизу, как был: хуже от приёма ролик не становится.
    """
    shutil.rmtree(out_root, ignore_errors=True)
    theme = preset or load_preset(edl.preset)
    if not cfg.matte_enabled or theme.name not in BLOCK_THEMES:
        return []
    if edl.split_until is not None or track is None:
        return []
    if runner is None and not model_ok():
        return []

    from src.pipeline.lazy import load_lazy, media_info

    info = media_info(video) if load_lazy(video) is not None else probe(video)
    width, height = info.width, info.height
    fps = int(round(info.fps)) if info.fps and info.fps > 0 else cfg.render_fps
    if width <= 0 or height <= 0:
        return []
    plan = build_plan(
        edl, str(video), fps=fps, width=width, height=height, preset=theme,
        apply_cuts=apply_cuts, cfg=cfg, track=track,
    )
    scaled = theme.scaled(height)
    total = max(1, round(plan.duration * fps))
    safe_top = scaled.geometry.safe_area_ratio * height

    # 1. Кандидаты — без модели: вёрстка, вставки, трек лица.
    wanted: list[tuple[float, float, dict[str, Any]]] = []
    busy_until = -1
    for index, block in enumerate(plan.blocks):
        if len(wanted) >= BLOCKS_TRIED:
            break
        if index == 0 or block.rect is None or block.position != "bottom":
            continue
        if block.title_card or block.pill or block.icon or block.panel or block.quiet:
            continue
        if block.end - block.start < BLOCK_MIN_S:
            continue
        if any(pic.start < block.end and pic.end > block.start for pic in plan.broll):
            continue
        found = block_boxes(block, scaled, (width, height))
        if found is None or found.big_line != found.lines - 1:
            continue
        boxes = found.boxes
        first, last = span_frames(block.start, block.end, fps, scaled)
        last = min(last, total - 1)
        if first <= busy_until:
            continue  # хвост прошлого кандидата: кадры в общем файле идут подряд
        points = [track.at(f) for f in range(first, last + 1)]
        if any(p is None or p.conf < FACE_MIN_CONF for p in points):
            continue
        xs = sorted(p.cx for p in points)  # type: ignore[union-attr]
        ys = [p.cy for p in points]  # type: ignore[union-attr]
        hs = sorted(p.h for p in points)  # type: ignore[union-attr]
        if hs[len(hs) // 2] < BLOCK_FACE_MIN:
            continue  # общий план: голова мельче слова, прятать его не за что
        if xs[-1] - xs[0] > BLOCK_DRIFT or max(ys) - min(ys) > BLOCK_DRIFT:
            continue  # человек ходит: слово то закрыто целиком, то открыто
        if abs(xs[len(xs) // 2] * width - (boxes.big.x + boxes.big.width / 2)) > boxes.big.width / 2:
            continue  # голова в стороне от слова: блок стоит по центру кадра
        tops = sorted((p.cy - HEAD_TOP * p.h) * height for p in points)  # type: ignore[union-attr]
        head_top = tops[len(tops) // 2]
        centre = head_top + BLOCK_SINK * boxes.big.height - (boxes.big.y + boxes.big.height)
        ink_top = min(boxes.big.y, boxes.small.y if boxes.small else boxes.big.y)
        if ink_top + centre < safe_top:
            continue  # крупный план: над макушкой блоку нет места
        shifts = [
            round(centre + s * height, 2) for s in BLOCK_SHIFTS
            if ink_top + centre + s * height >= safe_top
        ]
        busy_until = last
        wanted.append((block.start, block.end, {
            "video": str(video),
            "first": first,
            "last": last,
            "step": max(1, round(fps / BLOCK_KEYS_PER_S)),
            "blend": True,
            "frame": [width, height],
            "big": _xywh(boxes.big),
            "small": _xywh(boxes.small) if boxes.small else None,
            "letters": boxes.letters,
            "shifts": shifts,
            "out_dir": str(out_root / f"{first:05d}"),
            "threads": cfg.matte_threads,
            "ffmpeg_threads": cfg.ffmpeg_threads,
        }))
    if not wanted:
        return []

    # 2. Ленивое видео: кадры всех кандидатов — ОДНИМ проходом по исходнику.
    # Перемотки у графа нарезки нет, и свой проход на каждый блок — это
    # исходник, раскодированный столько раз, сколько кандидатов.
    raw: Path | None = None
    if runner is None and load_lazy(video) is not None:
        raw = out_root / "frames.rgb"
        offset = 0
        for _s, _e, request in wanted:
            request["raw"], request["offset"] = str(raw), offset
            offset += request["last"] - request["first"] + 1
        dump_spans(
            video, [(r["first"], r["last"]) for _s, _e, r in wanted], raw,
            threads=cfg.ffmpeg_threads, timeout=max(DECODE_TIMEOUT, 2 * cfg.matte_timeout),
        )

    # 3. Замер: модель и суд по маске.
    done: list[BehindDecision] = []
    free_from = 0.0
    try:
        for start, end, request in wanted:
            if len(done) >= BLOCKS_MAX:
                break
            if start < free_from:
                continue
            decision = (runner or _in_child)(request, cfg.matte_timeout)
            if decision.on:
                log.info(
                    "блок за головой: кадры %d-%d, сдвиг %+.0f px, закрыто %.0f %%, %.1f с",
                    decision.first, decision.last, decision.dy, (decision.cover or 0) * 100,
                    decision.seconds or 0.0,
                )
                done.append(decision)
                free_from = end + BLOCKS_GAP_S
            else:
                log.info("блок за головой: %.1f с остаётся внизу — %s", start, decision.reason)
                shutil.rmtree(request["out_dir"], ignore_errors=True)
    finally:
        if raw is not None:
            raw.unlink(missing_ok=True)
    return done


def _measure(
    edl: EDL,
    video: Path,
    out_dir: Path,
    preset: Preset | None,
    apply_cuts: bool,
    track: FaceTrack | None,
    cfg: Settings,
    runner: Callable[[dict[str, Any], float], BehindDecision] | None,
) -> BehindDecision | None:
    def skip(why: str) -> None:
        log.info("титр за головой: не меряем — %s", why)
        return None

    if not cfg.matte_enabled:
        return skip("выключено настройкой")
    theme = preset or load_preset(edl.preset)
    card = theme.caption.title_card
    if not (card.enabled and card.behind) or card.panel:
        return skip("тема приём не использует")
    if not (edl.title or "").strip():
        return skip("у ролика нет заголовка")
    if edl.split_until is not None:
        return skip("кадр поделён на два видео")
    if track is None:
        return skip("лицо в кадре не найдено")
    if runner is None and not model_ok():
        return skip("нет файла модели")

    # Маске нужны кадры файлом: ленивое видео (`pipeline/lazy.py`) собирается.
    from src.pipeline.lazy import ensure_real

    ensure_real(video)
    info = probe(video)
    width, height = info.width, info.height
    fps = int(round(info.fps)) if info.fps and info.fps > 0 else cfg.render_fps
    if width <= 0 or height <= 0:
        return skip("у видео не читается размер кадра")

    plan = build_plan(
        edl, str(video), fps=fps, width=width, height=height, preset=theme,
        apply_cuts=apply_cuts, cfg=cfg, track=track,
    )
    block = next((b for b in plan.blocks if b.title_card), None)
    if block is None or block.rect is None:
        return skip("титра в этом ролике нет")
    if any(pic.start < block.end and pic.end > block.start for pic in plan.broll):
        return skip("во время титра идёт картинка")

    scaled = theme.scaled(height)
    first, last = span_frames(block.start, block.end, fps, scaled)
    last = min(last, max(first, round(plan.duration * fps) - 1))
    for f in range(first, last + 1):
        point = track.at(f)
        if point is None or point.conf < FACE_MIN_CONF:
            return skip(f"на кадре {f} лицо не найдено")

    boxes = title_boxes(block, scaled.caption.title_card.preset(scaled), (width, height))
    request = {
        "video": str(video),
        "first": first,
        "last": last,
        "step": 2 if fps > 40 else 1,
        "frame": [width, height],
        "big": _xywh(boxes.big),
        "small": _xywh(boxes.small) if boxes.small else None,
        "letters": boxes.letters,
        "shifts": [round(s * height, 2) for s in SHIFTS],
        "out_dir": str(out_dir),
        "threads": cfg.matte_threads,
        "ffmpeg_threads": cfg.ffmpeg_threads,
    }
    decision = (runner or _in_child)(request, cfg.matte_timeout)
    if decision.on:
        log.info(
            "титр за головой: кадры %d-%d, сдвиг %+.0f px, закрыто %.0f %%, %.1f с",
            decision.first, decision.last, decision.dy, (decision.cover or 0) * 100,
            decision.seconds or 0.0,
        )
    else:
        log.info("титр за головой: обычный титр — %s", decision.reason)
        shutil.rmtree(out_dir.parent, ignore_errors=True)
    return decision


# --------------------------------------------------------------------------- вырез спикера в сцене

# Сцены, где говорящий стоит на фоне вырезанным по силуэту, а не в окне.
# Телефон и карточка — предметы с рамкой: там окно и есть приём.
CUTOUT_LAYOUTS = ("paper", "backdrop")
# Смена фона: человек остаётся на своём месте и в своём размере, окно — весь
# кадр. Его не увеличивают и края окна не растушёвывают: край окна здесь — край
# кадра, и тающие ноги выглядели бы обрезанными.
CUTOUT_IN_PLACE = ("backdrop",)
# Модель идёт через кадр, пропущенному достаётся среднее соседних масок: за
# 1/30 с говорящий сдвигается на пиксели, а время расчёта вдвое меньше.
CUTOUT_STEP = 2
# Растр модели для выреза меньше, чем для титра (`MODEL_SIZE`): человек в сцене
# стоит вдвое мельче кадра, и край из маски 256×448 на нём не грубее. Замер на
# проде 04.12.2026 (6 ядер, 3 потока, сервер свободен): 0.58 с на кадр модели
# против 1.14 с на полном растре — сцена 3.7 с (112 кадров) стоит 48 с вместо
# 80, из них 12 с — кадры из ленивого видео.
CUTOUT_SIZE = (256, 448)
# Растр RVM: каждый кадр, без пропусков — модель связывает кадры между собой.
# Перед сценой модель смотрит `CUTOUT_WARMUP` кадров вхолостую: на первых
# кадрах её память ещё пуста, и маска на входе в сцену была бы хуже.
CUTOUT_VIDEO_SIZE = (432, 768)
CUTOUT_WARMUP = 12
# Человек обязан занимать заметную часть кадра, но не весь кадр: иначе модель
# ошиблась, и «вырез» оказался бы пустым листом или тем же окном.
CUTOUT_PERSON = (0.06, 0.92)
# Срок дочернего процесса: запуск с загрузкой модели и время на кадр модели
# (замер на сервере — 0.6 с) с запасом: сервер бывает занят.
CUTOUT_START_S = 30.0
# Кадры сцены из ленивого видео снимаются с исходника: до сцены в конце
# длинного ролика ffmpeg идёт дольше, чем до титра в его начале.
CUTOUT_DECODE_S = 120.0
CUTOUT_FRAME_S = 1.5
# Потолок на все сцены ролика разом: вырез — украшение, а не причина ждать.
# Сцене, на которую осталось меньше `CUTOUT_LEAST_S`, остаётся окно.
CUTOUT_BUDGET_S = 180.0
CUTOUT_LEAST_S = 40.0
# Вырезанный человек растёт, пока не упрётся в заголовок, пункты сцены или край
# кадра: окно листа рассчитано на прямоугольник видео с фоном, и человек в нём
# выходил мелким (четверть ширины кадра). Крупнее исходного видео не делаем —
# дальше начинается мыло; шаг перебора — `CUTOUT_GROW_STEP`.
CUTOUT_GROW_MAX = 2.0
CUTOUT_GROW_STEP = 0.05
# Человек не выше этой доли кадра и не ближе этих долей к его краям и к
# содержимому сцены.
CUTOUT_GROW_TALL = 0.62
CUTOUT_GROW_EDGE = 0.02
CUTOUT_GROW_TOP = 0.05
CUTOUT_GROW_GAP = 0.02


def cutout_enabled() -> bool:
    """Выключатель без выкладки: `SCENE_CUTOUT=0` в окружении воркера."""
    import os

    return os.environ.get("SCENE_CUTOUT", "1").strip() not in ("0", "false", "no", "off")


def video_model_ok(model: Path = VIDEO_MODEL) -> bool:
    """RVM на месте и не выключен (`SCENE_MATTE=modnet` — прежняя модель)."""
    import os

    if os.environ.get("SCENE_MATTE", "rvm").strip().lower() == "modnet":
        return False
    try:
        return hashlib.sha256(model.read_bytes()).hexdigest() == VIDEO_MODEL_SHA256
    except OSError:
        return False


def _edge(matte: np.ndarray) -> np.ndarray:
    """Край выреза: на пиксель внутрь и чуть мягче. На светлом листе кайма
    прежнего фона вокруг человека видна сразу, потерянный волосок — никому."""
    import cv2

    return cv2.GaussianBlur(cv2.erode(matte, np.ones((3, 3), np.uint8)), (0, 0), 0.7)


def write_person_masks(
    mattes: Sequence[np.ndarray], out_dir: Path, frames: Sequence[int], size: tuple[int, int]
) -> None:
    """Маски «человек» по файлу на кадр: `NNNNN.png`, альфа = человек.

    Обратные маскам титра (`write_masks`): там текст прячется за человеком,
    здесь от кадра остаётся только он.
    """
    from PIL import Image

    out_dir.mkdir(parents=True, exist_ok=True)
    for n, matte in zip(frames, mattes):
        alpha = Image.fromarray(np.uint8(np.round(np.clip(matte, 0.0, 1.0) * 255))).resize(
            size, Image.BILINEAR
        )
        mask = Image.new("LA", size, (255, 255))
        mask.putalpha(alpha)
        mask.save(out_dir / f"{n:05d}.png", optimize=False)


def run_cutout(request: dict[str, Any], *, estimator: Estimator | None = None) -> dict[str, Any]:
    """Маски человека на кадры одной сцены. Работа дочернего процесса."""
    t0 = time.perf_counter()
    first, last = int(request["first"]), int(request["last"])
    step = max(1, int(request.get("step", CUTOUT_STEP)))
    frame = (int(request["frame"][0]), int(request["frame"][1]))
    out_dir = Path(request["out_dir"])

    def refuse(reason: str) -> dict[str, Any]:
        shutil.rmtree(out_dir, ignore_errors=True)
        return {"ok": False, "reason": reason, "seconds": round(time.perf_counter() - t0, 2)}

    video_model = request.get("video_model")
    # RVM: каждый кадр подряд и разгон перед сценой (`CUTOUT_WARMUP`).
    warm = min(first, CUTOUT_WARMUP) if video_model else 0
    if video_model:
        step = 1
    size = tuple(request.get("size") or (CUTOUT_VIDEO_SIZE if video_model else CUTOUT_SIZE))
    frames = decode_span(
        request["video"], first - warm, last, (int(size[0]), int(size[1])),
        threads=int(request.get("ffmpeg_threads", 0)), timeout=CUTOUT_DECODE_S,
    )
    count = last - first + 1
    if len(frames) < count + warm:
        return refuse(f"видео кончилось раньше сцены: {len(frames) - warm} кадров из {count}")
    t_decoded = time.perf_counter()

    if estimator is None:
        threads = int(request.get("threads", 3))
        estimator = (
            make_video_estimator(video_model, threads=threads) if video_model
            else make_estimator(request.get("model") or MODEL, threads=threads)
        )
    keys = [_edge(m) for m in estimator(frames[::step])[warm:]]
    del frames
    t_model = time.perf_counter()
    shares = sorted(float(m.mean()) for m in keys)
    share = shares[len(shares) // 2]
    low, high = CUTOUT_PERSON
    if not low <= share <= high:
        return refuse(f"человек занимает {share * 100:.0f} % кадра — вырезать нечего")
    if shares[0] < low / 2:
        return refuse("на части кадров сцены человека нет")

    def at(k: int) -> np.ndarray:
        j, rest = divmod(k, step)
        if rest == 0 or j + 1 >= len(keys):
            return keys[j]
        t = rest / step
        return keys[j] * (1.0 - t) + keys[j + 1] * t

    mask_size = (max(2, round(frame[0] * MASK_SCALE)), max(2, round(frame[1] * MASK_SCALE)))
    # Где человек стоит в кадре (доли): по этому прямоугольнику сцена решает,
    # насколько его можно увеличить. Средняя маска, а не каждая: взмах руки на
    # три кадра не должен делать человека «шире».
    seen = np.mean(keys, axis=0) > 0.25
    cols, rows = np.flatnonzero(seen.any(axis=0)), np.flatnonzero(seen.any(axis=1))
    box = None
    if len(cols) and len(rows):
        mh, mw = seen.shape
        box = [round(float(cols[0]) / mw, 4), round(float(rows[0]) / mh, 4),
               round(float(cols[-1] + 1) / mw, 4), round(float(rows[-1] + 1) / mh, 4)]
    shutil.rmtree(out_dir, ignore_errors=True)
    write_person_masks(
        [at(k) for k in range(count)], out_dir, list(range(first, last + 1)), mask_size
    )
    return {
        "ok": True, "dir": str(out_dir), "first": first, "last": last,
        "share": round(share, 3), "box": box, "seconds": round(time.perf_counter() - t0, 2),
        "decode": round(t_decoded - t0, 2), "model": round(t_model - t_decoded, 2),
    }


def grow_cutout(scene: dict[str, Any], box: Sequence[float] | None, frame: tuple[int, int]) -> float:
    """Увеличить вырезанного человека в сцене; во сколько раз вышло.

    `box` — где человек стоит в кадре видео (доли, `run_cutout`). Низ человека
    остаётся на месте (под ним субтитр и плашки), растёт он вверх и в стороны,
    пока его прямоугольник не подойдёт к заголовку, пункту сцены или краю
    кадра. Окно сцены растёт вместе с ним и обрезается кадром: фона в нём уже
    нет, поэтому поверх содержимого может лечь только пустота.
    """
    import math

    if not box or len(box) != 4:
        return 1.0
    width, height = frame
    win = scene["window"]
    wx, wy, ww, wh = (float(win[k]) for k in ("x", "y", "width", "height"))
    scale, tx, ty = float(scene["scale"]), float(scene["tx"]), float(scene["ty"])
    vx, vy = wx + tx, wy + ty  # угол блока видео на экране
    # Человек на экране: то, что от него видно в окне.
    px0 = max(wx, vx + scale * width * box[0])
    px1 = min(wx + ww, vx + scale * width * box[2])
    py0 = max(wy, vy + scale * height * box[1])
    py1 = min(wy + wh, vy + scale * height * box[3])
    if px1 - px0 < 2 or py1 - py0 < 2:
        return 1.0
    gap = CUTOUT_GROW_GAP * width
    busy = [
        (float(r["x"]) - gap, float(r["y"]) - gap,
         float(r["x"]) + float(r["width"]) + gap, float(r["y"]) + float(r["height"]) + gap)
        for item in [scene.get("heading"), *(scene.get("items") or [])]
        if isinstance(item, dict) and isinstance(r := item.get("rect"), dict)
    ]
    edge = CUTOUT_GROW_EDGE * width
    top = CUTOUT_GROW_TOP * height

    def fits(x0: float, y0: float, x1: float, y1: float) -> bool:
        if x0 < edge or x1 > width - edge or y0 < top:
            return False
        return not any(x0 < b[2] and b[0] < x1 and y0 < b[3] and b[1] < y1 for b in busy)

    limit = min(CUTOUT_GROW_MAX, 1.0 / scale, CUTOUT_GROW_TALL * height / (py1 - py0))
    centre = (px0 + px1) / 2
    k = math.floor(limit / CUTOUT_GROW_STEP) * CUTOUT_GROW_STEP
    found = None
    while k > 1.0 + 1e-9 and found is None:
        half = k * (px1 - px0) / 2
        y0 = py1 - k * (py1 - py0)
        # Сначала на своём месте, потом вплотную к правому краю, потом по центру.
        for mid in (min(centre, width - edge - half), width - edge - half, width / 2):
            if fits(mid - half, y0, mid + half, py1):
                found = (k, mid)
                break
        else:
            k = round(k - CUTOUT_GROW_STEP, 4)
    if found is None:
        return 1.0
    k, mid = found

    # Точка экрана (x, y) переезжает в (mid + k·(x − centre), py1 + k·(y − py1)).
    def mx(x: float) -> float:
        return mid + k * (x - centre)

    def my(y: float) -> float:
        return py1 + k * (y - py1)

    # Окно — внутрь на сотые, масштаб — вверх: щель между видео и окном хуже
    # потерянной сотой пикселя (то же правило, что в `overlays.video_in`).
    nx0 = math.ceil(max(0.0, mx(wx)) * 100) / 100
    ny0 = math.ceil(max(0.0, my(wy)) * 100) / 100
    nx1 = math.floor(min(float(width), mx(wx + ww)) * 100) / 100
    ny1 = math.floor(min(float(height), my(wy + wh)) * 100) / 100
    if nx1 - nx0 < 2 or ny1 - ny0 < 2:
        return 1.0
    scene["window"] = {"x": nx0, "y": ny0, "width": round(nx1 - nx0, 2), "height": round(ny1 - ny0, 2)}
    scene["scale"] = math.ceil(scale * k * 1e4) / 1e4
    scene["tx"] = min(0.0, math.floor((mx(vx) - nx0) * 100) / 100)
    scene["ty"] = min(0.0, math.floor((my(vy) - ny0) * 100) / 100)
    return k


def _cutout_child(request: dict[str, Any], timeout: float) -> dict[str, Any]:
    out = subprocess.run(
        [sys.executable, "-m", "src.pipeline.matte"],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(Path(__file__).resolve().parents[2]),
    )
    if out.returncode != 0:
        raise ProcError(f"расчёт маски упал: {out.stderr.strip()[-400:]}")
    return json.loads(out.stdout)


def cut_out_scenes(
    plan: Any,
    video: str | Path,
    work: str | Path,
    *,
    cfg: Settings | None = None,
    runner: Callable[[dict[str, Any], float], dict[str, Any]] | None = None,
) -> int:
    """Вырезать говорящего по силуэту в сценах на листе; сколько сцен вышло.

    Зовётся ПОСЛЕ сборки плана: времена сцен известны только ему. Сцене с
    готовыми масками в план дописывается `cutout = {dir, first, last}`, а
    наклон и скругление окна снимаются — вырезанному человеку они не нужны.
    Рендереры (`fastrender._Painter`, `Stage.tsx`) по этому полю кладут в окно
    не прямоугольник видео, а одного человека. Любой сбой оставляет сцену как
    была — с окном; исключений функция не бросает.
    """
    try:
        return _cut_out(plan, Path(video), Path(work), cfg or default_settings, runner)
    except Exception as e:  # noqa: BLE001 — приём важен, но ролик важнее
        log.warning("вырез спикера пропущен: %s", e)
        return 0


def _group_shot(work: Path) -> bool:
    """В кадре двое и больше — так решил кроп (`crop.Track.is_group`)."""
    from src.core.track import load_track

    track = load_track(work / "track.json")
    return bool(track is not None and track.group)


def _cut_out(
    plan: Any,
    video: Path,
    work: Path,
    cfg: Settings,
    runner: Callable[[dict[str, Any], float], dict[str, Any]] | None,
) -> int:
    for stale in work.glob("matte-scene-*"):
        shutil.rmtree(stale, ignore_errors=True)
    meta = plan.meta if isinstance(plan.meta, dict) else {}
    scenes = [
        (i, s) for i, s in enumerate((meta.get("visuals") or {}).get("scenes") or [])
        if isinstance(s, dict) and s.get("layout") in CUTOUT_LAYOUTS
        and (s.get("chrome") or "none") == "none"
    ]
    if not scenes or not cfg.matte_enabled or not cutout_enabled():
        return 0
    if runner is None and not model_ok():
        log.info("вырез спикера: нет файла модели")
        return 0

    fps = int(plan.fps)
    total = max(1, round(float(plan.duration) * fps))
    done = 0
    left = CUTOUT_BUDGET_S
    # Модель для видео — если файл на месте; иначе прежний MODNet через кадр.
    video_model = str(VIDEO_MODEL) if video_model_ok() else None
    group = _group_shot(work)
    for index, scene in scenes:
        first = max(0, int(float(scene["start"]) * fps + 0.5))
        last = min(total - 1, int(float(scene["end"]) * fps + 0.5))
        count = last - first + 1
        if count < 2:
            continue
        if group:
            # В кадре двое: модель вырезает одного, а от второго оставляет
            # обрывки — рубашку без головы (контрольная сборка 09.12.2026).
            # Сцена остаётся как при несобранном вырезе: с окном, а смена фона —
            # обычным кадром без подписи места.
            log.info("вырез спикера: в кадре двое — сцена %d остаётся без выреза", index)
            if scene.get("layout") in CUTOUT_IN_PLACE:
                scene["heading"] = None
            continue
        if scene.get("layout") in CUTOUT_IN_PLACE:
            # Смена фона без самой картинки (версию собирает другой сервер, кеш
            # вычищен): вырезать человека над пустотой незачем — кадр остаётся
            # обычным, и расчёт масок не тратится.
            picture = (scene.get("bg") or {}).get("asset")
            if not picture or not Path(str(picture)).is_file():
                log.info("вырез спикера: у сцены %d нет картинки фона — кадр остаётся как снят", index)
                scene["heading"] = None
                continue
        if left < CUTOUT_LEAST_S:
            log.info("вырез спикера: сцена %d не помещается в срок — остаётся окно", index)
            continue
        timeout = min(
            left, CUTOUT_START_S + CUTOUT_DECODE_S
            + CUTOUT_FRAME_S * (count + CUTOUT_WARMUP if video_model else count / CUTOUT_STEP)
        )
        out_dir = work / f"matte-scene-{index}"
        request = {
            "mode": "cutout",
            "video": str(video),
            "first": first,
            "last": last,
            "step": 1 if video_model else CUTOUT_STEP,
            "video_model": video_model,
            "frame": [int(plan.width), int(plan.height)],
            "out_dir": str(out_dir),
            "threads": cfg.matte_threads,
            "ffmpeg_threads": cfg.ffmpeg_threads,
        }
        t0 = time.perf_counter()
        try:
            answer = (runner or _cutout_child)(request, timeout)
        except Exception as e:  # noqa: BLE001 — одна сцена не отменяет остальные
            shutil.rmtree(out_dir, ignore_errors=True)
            answer = {"ok": False, "reason": str(e)}
        left -= time.perf_counter() - t0
        in_place = scene.get("layout") in CUTOUT_IN_PLACE
        if not answer.get("ok"):
            log.info("вырез спикера: сцена %d остаётся с окном — %s", index, answer.get("reason"))
            if in_place:
                # Без выреза видео закрывает фон целиком, и подпись места
                # («будущий интерьер») висела бы над обычным кадром.
                scene["heading"] = None
            continue
        scene["cutout"] = {"dir": str(out_dir), "first": first, "last": last}
        scene["tilt"] = 0.0
        scene["radius"] = 0.0
        if in_place:
            scene["cutout"]["feather"] = False
            grown = 1.0
        else:
            grown = grow_cutout(scene, answer.get("box"), (int(plan.width), int(plan.height)))
        done += 1
        log.info(
            "вырез спикера: сцена %d, кадры %d-%d, человек %.0f %% кадра, крупнее в %.2f, %.1f с "
            "(кадры %.1f, модель %.1f, с запуском %.1f)",
            index, first, last, float(answer.get("share") or 0) * 100, grown,
            float(answer.get("seconds") or 0), float(answer.get("decode") or 0),
            float(answer.get("model") or 0), time.perf_counter() - t0,
        )
    return done


if __name__ == "__main__":
    main()
