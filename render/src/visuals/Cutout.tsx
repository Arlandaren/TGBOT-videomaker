/**
 * Вырезанный спикер: в сцене на листе от видео остаётся один человек.
 *
 * Маски считает Python (`src/pipeline/matte.py`, `cut_out_scenes`) и кладёт по
 * файлу на кадр: `<dir>/NNNNN.png`, альфа = человек, номер — кадр ролика. Сцене
 * с масками в плане дописано `cutout`. Здесь решений нет: маска кадра ложится
 * на само видео — ВНУТРИ камеры и перехода, потому что снята она с кадра файла,
 * до них, — и чем дальше ход сцены `p`, тем меньше видно всё, что не человек.
 *
 * Сцена идёт секунды, это до пары сотен масок, поэтому грузятся они не разом
 * (как маски титра в `Behind.tsx`), а по кадру: кадр ждёт свою маску через
 * `delayRender`. Маска не загрузилась — кадр выходит с видео целиком.
 *
 * Те же формулы в быстрой сборке — `fastrender._Painter._in_scene`.
 */
import React from "react";
import { continueRender, delayRender, useCurrentFrame, useVideoConfig } from "remotion";
import type { RenderPlan } from "../types";
import { activeScene, stageAt } from "./motion.mjs";
import { assetUrl, assetsPrefix } from "./Overlays";
import { visualsOf, type PlanScene } from "./types";

/** Края окна вырезанного спикера, доли его ширины и высоты (`fastrender.CUTOUT_FEATHER_*`). */
export const CUTOUT_FEATHER = { x: 0.07, top: 0.04, bottom: 0.16 };

/** Сколько масок держать: кадры идут подряд, старые больше не понадобятся. */
const KEEP = 12;

const maskFile = (n: number): string => `${String(n).padStart(5, "0")}.png`;

const asDataUrl = (blob: Blob): Promise<string> =>
  new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(blob);
  });

/** Маска загружена И декодирована: к кадру браузеру остаётся только нарисовать. */
const loadMask = async (url: string): Promise<{ src: string; image: HTMLImageElement }> => {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`${url}: ${response.status}`);
  const src = await asDataUrl(await response.blob());
  const image = new Image();
  image.src = src;
  await image.decode();
  return { src, image };
};

type Loaded = { src: string; image: HTMLImageElement } | null;

/** Стиль обёртки видео на этом кадре: маска человека или пусто. */
export const useCutout = (plan: RenderPlan): React.CSSProperties => {
  const frame = useCurrentFrame();
  const { fps, width: W, height: H } = useVideoConfig();
  const scenes: PlanScene[] = React.useMemo(() => visualsOf(plan)?.scenes ?? [], [plan.meta]);
  const index = activeScene(scenes, frame, fps);
  const scene = index >= 0 ? scenes[index] : null;
  const cut = scene?.cutout ?? null;
  const p = cut ? stageAt(scene, frame, fps, W, H).p : 0;
  const url =
    cut && p > 0
      ? assetUrl(
          assetsPrefix(plan),
          `${cut.dir}/${maskFile(Math.min(cut.last, Math.max(cut.first, frame)))}`,
        )
      : null;

  const cache = React.useRef(new Map<string, Loaded>());
  const waiting = React.useRef(new Map<string, number>());
  const [, bump] = React.useState(0);

  React.useLayoutEffect(() => {
    if (!url || cache.current.has(url) || waiting.current.has(url)) return;
    waiting.current.set(url, delayRender(`маска спикера ${url}`));
    loadMask(url)
      .then((mask) => cache.current.set(url, mask))
      .catch((err) => {
        console.warn("маска спикера не загрузилась:", err);
        cache.current.set(url, null);
      })
      .finally(() => {
        while (cache.current.size > KEEP) {
          const oldest = cache.current.keys().next().value as string;
          cache.current.delete(oldest);
        }
        bump((n) => n + 1);
      });
  }, [url]);

  // Кадр отпускаем ПОСЛЕ того, как React перерисовал его уже с маской.
  React.useEffect(() => {
    for (const [key, handle] of [...waiting.current]) {
      if (cache.current.has(key)) {
        waiting.current.delete(key);
        continueRender(handle);
      }
    }
  });

  const mask = url ? cache.current.get(url) : null;
  if (!mask) return {};
  // Два слоя маски складываются: ровная заливка 1 − p и человек. В начале сцены
  // видно всё видео, в покое — только человека: альфа = 1 − p·(1 − маска).
  const rest = (1 - p).toFixed(4);
  const image = `linear-gradient(rgba(0, 0, 0, ${rest}), rgba(0, 0, 0, ${rest})), url(${mask.src})`;
  return {
    maskImage: image,
    WebkitMaskImage: image,
    maskSize: "100% 100%",
    WebkitMaskSize: "100% 100%",
    maskRepeat: "no-repeat",
    WebkitMaskRepeat: "no-repeat",
    maskComposite: "add",
    WebkitMaskComposite: "source-over",
  };
};

/** Растушёвка краёв окна вырезанного спикера — стиль для `Stage.tsx`. */
export const cutoutWindow = (
  p: number,
  width: number,
  height: number,
): React.CSSProperties => {
  const fx = (CUTOUT_FEATHER.x * p * width).toFixed(2);
  const ft = (CUTOUT_FEATHER.top * p * height).toFixed(2);
  const fb = (CUTOUT_FEATHER.bottom * p * height).toFixed(2);
  const image =
    `linear-gradient(to right, transparent 0, #000 ${fx}px, #000 calc(100% - ${fx}px), transparent 100%), ` +
    `linear-gradient(to bottom, transparent 0, #000 ${ft}px, #000 calc(100% - ${fb}px), transparent 100%)`;
  return {
    maskImage: image,
    WebkitMaskImage: image,
    maskComposite: "intersect",
    WebkitMaskComposite: "source-in",
  };
};
