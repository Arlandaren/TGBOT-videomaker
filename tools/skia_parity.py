"""Сверка Skia с браузером: те же кадры тех же элементов — двумя путями.

Зачем. Перенос графики из браузера в Skia (`src/pipeline/skia_layer.py`) не
должен менять кадр. Тесты сверяют формулы, а этот прогон — пиксели: браузер
снимает выбранные элементы прозрачным слоем (как в быстрой сборке), Skia рисует
их же, и оба слоя кладутся на одинаковый фон тем же `_Painter`, что собирает
ролик. Разница меряется на чёрном и на белом фоне — на одном цвете ошибка
прозрачности не видна.

    python tools/skia_parity.py <рабочая папка ролика> [--kinds decor] [--out папка]

Рабочая папка — та, где лежит `plan.json` быстрой сборки и картинки плана.
Печатает PSNR по кадрам в области графики (дБ, выше — ближе; 40+ глазом не
отличить, 30–35 — заметно только вблизи) и кладёт в
`--out` худший кадр: браузер | Skia | разница ×4.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.core.config import settings  # noqa: E402
from src.core.render_plan import RenderPlan  # noqa: E402
from src.pipeline import fastrender as FR  # noqa: E402
from src.pipeline import render as R  # noqa: E402
from src.pipeline import skia_layer as SL  # noqa: E402

BACKGROUNDS = {"чёрный": (16, 128, 128), "белый": (235, 128, 128)}


def only(plan: RenderPlan, keep: list[int], blocks: list[int] | None = None) -> RenderPlan:
    """План, где из графики остались только элементы `keep` (и блоки субтитров
    `blocks`): ни вставок, ни сцен — сравнивается ровно то, что переносится."""
    own = copy.deepcopy(plan)
    own.blocks = [own.blocks[i] for i in (blocks or [])]
    own.broll = []
    visuals = own.meta.get("visuals") or {}
    items = visuals.get("overlays") or []
    visuals["overlays"] = [items[i] for i in keep]
    visuals["scenes"] = []
    visuals["transitions"] = []
    own.meta["visuals"] = visuals
    return own


def browser_frames(plan: RenderPlan, frames: list[int], work: Path, cfg,
                   blocks: list[int] | None = None) -> Path:
    """Слой браузера по кадрам — тем же `render.mjs`, что в быстрой сборке."""
    staged = R.prepare_assets(copy.deepcopy(plan), work, cfg=cfg)
    req = R.RenderRequest(
        plan=staged, out=work / "browser.unused.mp4", assets_dir=work,
        job_key=f"parity-{work.name}", crf=cfg.render_crf,
        concurrency=cfg.render_concurrency, x264_preset=cfg.render_x264_preset,
        gl=cfg.render_gl or None,
    )
    payload = json.loads(R._request_payload(req))
    out = work / "browser-overlay"
    payload["passes"] = [{"layers": "overlay", "frames": frames, "dir": str(out.resolve())}]
    payload["browserBlocks"] = list(blocks or [])
    payload["totalFrames"] = len(frames)
    done = subprocess.run(["node", str(R.RENDER_CLI)], input=json.dumps(payload, ensure_ascii=False),
                          text=True, capture_output=True, timeout=3600)
    if done.returncode != 0:
        raise SystemExit("браузер не отрисовал:\n" + done.stderr[-3000:])
    return out


def psnr(a: np.ndarray, b: np.ndarray, w: int, h: int, bg_y: int) -> float:
    """PSNR по яркости В ОБЛАСТИ графики: где хоть один из кадров отличается
    от фона, с запасом 4 px. По всему кадру пустой фон разбавлял бы ошибку:
    плашка 180×100 — полпроцента кадра."""
    ya = a[: w * h].reshape(h, w).astype(np.float64)
    yb = b[: w * h].reshape(h, w).astype(np.float64)
    mark = (np.abs(ya - bg_y) > 2) | (np.abs(yb - bg_y) > 2)
    mark[:16] = False  # полоса прогресса — одна и та же в обоих
    if not mark.any():
        return 99.0
    import cv2

    mark = cv2.dilate(mark.astype(np.uint8), np.ones((9, 9), np.uint8)) > 0
    err = float(np.mean((ya[mark] - yb[mark]) ** 2))
    return 99.0 if err == 0 else 10 * math.log10(255 * 255 / err)


def yuv_to_rgb(buf: np.ndarray, w: int, h: int) -> np.ndarray:
    import cv2

    return cv2.cvtColor(buf.reshape(h * 3 // 2, w), cv2.COLOR_YUV2RGB_I420)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("work", type=Path)
    ap.add_argument("--kinds", default="decor", help="какие виды графики сверять, через запятую")
    ap.add_argument("--out", type=Path, default=Path("parity-out"))
    ap.add_argument("--step", type=int, default=1, help="сверять каждый N-й кадр")
    ap.add_argument("--frames", default="", help="только эти кадры, через запятую; каждый сохраняется")
    ap.add_argument("--still", action="store_true",
                    help="без покачивания и наклона: сверить сам растр, а не движение")
    args = ap.parse_args()

    cfg = settings
    plan = RenderPlan.from_dict(json.loads((args.work / "plan.json").read_text(encoding="utf-8")))
    kinds = set(args.kinds.split(","))
    if "scene" in kinds:
        scene_main(args, plan, cfg)
        return
    items = SL.overlay_items(plan)
    keep = [i for i, o in enumerate(items) if o.get("kind") in kinds and SL.owns_overlay(o)]
    # «caption» — блоки субтитров, которые Skia уже рисует (точка отсчёта).
    owned_blocks = sorted(SL.ownership(plan)[0]) if "caption" in kinds else []
    if not keep and not owned_blocks:
        raise SystemExit(f"в плане нет элементов {sorted(kinds)}, которые Skia берёт себе")
    sub = only(plan, keep, owned_blocks)
    sub_blocks = list(range(len(owned_blocks)))
    if args.still:
        for o in sub.meta["visuals"]["overlays"]:
            o["float_px"] = 0
            o["rotate"] = 0
    total = max(1, FR._js_round(sub.duration * sub.fps))

    with tempfile.TemporaryDirectory(prefix="parity-") as tmp:
        work = Path(tmp)
        for f in args.work.iterdir():  # картинки плана — рядом, как в рабочей папке
            if f.is_file() and f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".ttf", ".otf"):
                shutil.copy2(f, work / f.name)
        layer = SL.make_layer(sub, work, cfg, total, frozenset(sub_blocks), frozenset(range(len(keep))))
        if layer is None:
            raise SystemExit("слой Skia не собрался")
        frames = sorted(layer.frames())[:: max(1, args.step)]
        if args.frames:
            frames = [int(f) for f in args.frames.split(",")]
        shots = browser_frames(sub, frames, work, cfg, sub_blocks)
        feed = SimpleFeed(shots)

        painter = FR._Painter(sub, total)
        w, h = sub.width, sub.height
        rows = []
        worst = (99.0, None)
        for frame in frames:
            path = feed.file(frame)
            browser_layer = painter.prepare("overlay", path) if path else None
            tiles = painter.skia_tiles(SL._as_bytes(layer.render(frame)))
            scores = {}
            for name, (yy, uu, vv) in BACKGROUNDS.items():
                bg = np.concatenate([np.full(w * h, yy, np.uint8), np.full(w * h // 4, uu, np.uint8),
                                     np.full(w * h // 4, vv, np.uint8)])
                a = painter.paint(bg.copy(), frame, browser_layer)
                b = painter.paint(bg.copy(), frame, None, tiles)
                scores[name] = psnr(a, b, w, h, yy)
                if scores[name] < worst[0]:
                    worst = (scores[name], (frame, name, a, b))
            rows.append((frame, scores))
            if args.frames:
                import cv2

                args.out.mkdir(parents=True, exist_ok=True)
                bg = np.concatenate([np.full(w * h, 16, np.uint8), np.full(w * h // 2, 128, np.uint8)])
                for tag, img in (("b", painter.paint(bg.copy(), frame, browser_layer)),
                                 ("s", painter.paint(bg.copy(), frame, None, tiles))):
                    cv2.imwrite(str(args.out / f"f{frame}-{tag}.png"),
                                cv2.cvtColor(yuv_to_rgb(img, w, h), cv2.COLOR_RGB2BGR))
            print(f"кадр {frame:5d}  " + "  ".join(f"{k}: {v:5.1f} дБ" for k, v in scores.items()), flush=True)

        values = [v for _, s in rows for v in s.values()]
        print(f"\nкадров {len(rows)}; PSNR среднее {np.mean(values):.1f} дБ, худший {min(values):.1f} дБ, "
              f"ниже 40 дБ — {sum(v < 40 for v in values)}", flush=True)
        if worst[1] is not None:
            import cv2

            frame, name, a, b = worst[1]
            ra, rb = yuv_to_rgb(a, w, h), yuv_to_rgb(b, w, h)
            diff = np.clip(np.abs(ra.astype(np.int16) - rb.astype(np.int16)) * 4, 0, 255).astype(np.uint8)
            args.out.mkdir(parents=True, exist_ok=True)
            side = np.concatenate([ra, rb, diff], axis=1)
            target = args.out / f"worst-{frame}-{name}.png"
            cv2.imwrite(str(target), cv2.cvtColor(side, cv2.COLOR_RGB2BGR))
            print(f"худший кадр: {target} (браузер | Skia | разница ×4)", flush=True)


class SimpleFeed:
    """Файлы кадров браузера по номеру кадра (имена — как у `_BrowserFeed`)."""

    def __init__(self, folder: Path) -> None:
        self.by_frame = {}
        for p in folder.glob("element-*.png"):
            self.by_frame[int(p.stem.split("-", 1)[1])] = p

    def file(self, frame: int) -> Path | None:
        return self.by_frame.get(frame)



def scene_main(args, plan: RenderPlan, cfg) -> None:
    """Сцены: целый кадр браузера (как было) против фона сцены от браузера и
    видео в окне от `_Painter` (как стало)."""
    import cv2

    visuals = plan.meta.get("visuals") or {}
    scenes = [s for s in visuals.get("scenes") or [] if FR._stage_in_python(s)]
    if not scenes:
        raise SystemExit("в плане нет сцен, которые собирает Python")
    sub = copy.deepcopy(plan)
    sub.blocks, sub.broll = [], []
    sub.meta["visuals"] = {**visuals, "overlays": [], "transitions": visuals.get("transitions") or [],
                           "scenes": [dict(s, heading=None, items=[]) for s in scenes]}
    total = max(1, FR._js_round(sub.duration * sub.fps))
    work_plan = FR.browser_work(sub, total, dedup=True)
    every = sorted(set(work_plan.stage) | set(work_plan.stage_reuse))
    frames = every[:: max(1, args.step)]
    if args.frames:
        frames = [int(f) for f in args.frames.split(",")]

    with tempfile.TemporaryDirectory(prefix="parity-") as tmp:
        work = Path(tmp)
        for f in args.work.iterdir():
            if f.is_file() and f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".ttf", ".otf", ".mp4"):
                shutil.copy2(f, work / f.name)  # копия: по ссылкам сервер рендера файлы не отдаёт
        staged = R.prepare_assets(copy.deepcopy(sub), work, cfg=cfg)
        req = R.RenderRequest(plan=staged, out=work / "browser.unused.mp4", assets_dir=work,
                              job_key=f"parity-{work.name}", crf=cfg.render_crf,
                              concurrency=cfg.render_concurrency, x264_preset=cfg.render_x264_preset,
                              gl=cfg.render_gl or None)
        payload = json.loads(R._request_payload(req))
        shots = sorted({work_plan.stage_reuse.get(f, f) for f in frames})
        payload["passes"] = [
            {"layers": "under", "frames": frames, "dir": str((work / "under").resolve())},
            {"layers": "stage", "frames": shots, "dir": str((work / "stage").resolve())},
        ]
        payload["browserBlocks"] = []
        payload["totalFrames"] = len(frames) + len(shots)
        done = subprocess.run(["node", str(R.RENDER_CLI)], input=json.dumps(payload, ensure_ascii=False),
                              text=True, capture_output=True, timeout=3600)
        if done.returncode != 0:
            raise SystemExit("браузер не отрисовал:\n" + done.stderr[-3000:])

        def shot(folder: str, frame: int) -> Path | None:
            hits = [p for p in (work / folder).glob("element-*.jpeg") if int(p.stem.split("-", 1)[1]) == frame]
            return hits[0] if hits else None

        painter = FR._Painter(sub, total)
        w, h = sub.width, sub.height
        video = FR._resolve(sub.video, work)
        decode = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", video, "-map", "0:v:0",
                  "-vf", f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},fps={sub.fps}",
                  "-frames:v", str(max(frames) + 1), "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"]
        proc = subprocess.Popen(decode, stdout=subprocess.PIPE)
        size = w * h * 3 // 2
        want = set(frames)
        values, worst = [], (99.0, None)
        for f in range(max(frames) + 1):
            raw = proc.stdout.read(size)
            if len(raw) < size:
                break
            if f not in want:
                continue
            old = painter.prepare("under", shot("under", f))
            stage = painter.prepare("stage", shot("stage", work_plan.stage_reuse.get(f, f)))
            buf = np.frombuffer(raw, np.uint8).copy()
            a = painter.paint(buf.copy(), f, old)
            b = painter.paint(buf.copy(), f, None, None, stage)
            ya = a[: w * h].reshape(h, w).astype(np.float64)
            yb = b[: w * h].reshape(h, w).astype(np.float64)
            err = float(np.mean((ya - yb) ** 2))
            score = 99.0 if err == 0 else 10 * math.log10(255 * 255 / err)
            values.append(score)
            print(f"кадр {f:5d}  весь кадр: {score:5.1f} дБ", flush=True)
            if score < worst[0]:
                worst = (score, (f, a, b))
            if args.frames:
                args.out.mkdir(parents=True, exist_ok=True)
                for tag, img in (("b", a), ("s", b)):
                    cv2.imwrite(str(args.out / f"f{f}-{tag}.png"), cv2.cvtColor(yuv_to_rgb(img, w, h), cv2.COLOR_RGB2BGR))
        proc.kill()
        print(f"\nкадров {len(values)}; PSNR среднее {np.mean(values):.1f} дБ, худший {min(values):.1f} дБ", flush=True)
        if worst[1] is not None:
            f, a, b = worst[1]
            ra, rb = yuv_to_rgb(a, w, h), yuv_to_rgb(b, w, h)
            diff = np.clip(np.abs(ra.astype(np.int16) - rb.astype(np.int16)) * 4, 0, 255).astype(np.uint8)
            args.out.mkdir(parents=True, exist_ok=True)
            target = args.out / f"worst-scene-{f}.png"
            cv2.imwrite(str(target), cv2.cvtColor(np.concatenate([ra, rb, diff], axis=1), cv2.COLOR_RGB2BGR))
            print(f"худший кадр: {target} (браузер | Python | разница ×4)", flush=True)


if __name__ == "__main__":
    main()
