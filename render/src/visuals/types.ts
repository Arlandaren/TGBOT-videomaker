/**
 * Зеркало плановой части `src/core/overlay_models.py`: то, что лежит в
 * `plan.meta.visuals`. Рендерер ничего не считает и не решает — секунды,
 * прямоугольники, кегли и цвета приходят готовыми. Формулы движения сцены
 * записаны в шапке `overlay_models.py`, их код — `motion.mjs`.
 */

import type { Rect, RenderPlan } from "../types";

export type OverlayKind = "chip" | "sticker" | "decor" | "social" | "photo" | "map";
export type SocialWidget = "post" | "like" | "follow" | "comment" | "share" | "save" | "bell";

/**
 * Социальный момент: кусок интерфейса, в котором нажимается кнопка. Всё
 * измерено в Python (`overlays._Dresser.social`): модуль `unit` — высота строки
 * интерфейса в пикселях, от него считаются поля, кружки и значки.
 */
export type PlanSocial = {
  widget: SocialWidget;
  /** На каком кадре ОТ `start` палец нажимает кнопку. */
  tap: number;
  /** Подпись кнопки до и после нажатия. */
  label: string;
  done: string;
  /** Что печатается в поле комментария. */
  text: string;
  /** Файл шрифта интерфейса в папке ассетов; нет — шрифт темы. */
  font: string | null;
  font_size: number;
  unit: number;
  /** Ширина кнопки (подписка) и поля текста (комментарий, подпись), px. */
  button: number;
  field: number;
  /** Снимок лица говорящего; нет — силуэт. */
  avatar: string | null;
  /** Пост: окно, где говорящий остаётся живым видео, — пиксели кадра. */
  hole?: Rect;
  head?: number;
  foot?: number;
  /** Пост: значок подвала, px, и сколько строк-полосок под рядом кнопок. */
  icon?: number;
  lines?: number;
  /** Пост: размытый кадр под всем; нет — ровное затемнение. */
  backdrop?: string | null;
  /** Колонка кнопок: у какого края стоит. */
  side?: "left" | "right";
};
export type OverlayAnim =
  | "pop"
  | "slide"
  | "fade"
  | "from_left"
  | "from_right"
  | "drop"
  | "stamp"
  | "wipe";
export type OverlayLayer = "front" | "behind";
export type ChipStyle = "pill" | "tag" | "label" | "marker" | "heading";
export type DecorGlyph = "question" | "exclaim" | "sparkle" | "arrow" | "confetti";
export type SceneLayout = "card_top" | "paper" | "phone";
export type SceneBgKind = "paper" | "board" | "gradient" | "still";
export type SceneChrome = "none" | "phone" | "polaroid";

/** Один знак декора: центр в пикселях кадра. `phase` — сдвиг покачивания, 0..1. */
export type PlanMark = {
  x: number;
  y: number;
  size: number;
  rotate: number;
  opacity: number;
  phase: number;
  /** Откуда знак вылетает: сдвиг от места покоя, пиксели. Нет — появляется на месте. */
  from_x?: number;
  from_y?: number;
};

export type PlanOverlay = {
  kind: OverlayKind;
  /** Секунды на выходном таймлайне, на сетке кадров. */
  start: number;
  end: number;
  /** Вход идёт `in_frames` кадров от `start`; выход ЗАКАНЧИВАЕТСЯ в `end`. */
  in_frames: number;
  out_frames: number;
  /** Место в покое, пиксели кадра. У декора — область россыпи. */
  rect: Rect;
  rotate: number;
  anim: OverlayAnim;
  layer: OverlayLayer;
  seed: number;

  /** Плашка: коробка та же, что у плашки пункта в `Captions.tsx`. */
  style: ChipStyle | null;
  words: string[] | null;
  font: "caption" | "accent";
  font_size: number;
  letter_spacing: number;
  word_spacing: number;
  line_height: number;
  padding_x: number;
  padding_y: number;
  radius: number;
  border_width: number;
  border_color: string;
  fill: string;
  fill_opacity: number;
  color: string;
  /** Значок плашки ИЛИ глиф стикера. */
  emoji: string | null;
  emoji_box: number;
  emoji_size: number;
  emoji_gap: number;
  /**
   * Счётчик: слова `words[first..last]` — одно число, оно набегает до `value`
   * за `frames` кадров от `start` (`motion.mjs`, `countAt`). Нет — текст стоит.
   */
  count: { first: number; last: number; value: number; frames: number } | null;

  /** Стикер и фото: путь относительно папки ассетов задачи. */
  asset: string | null;
  glyph_size: number;
  /** Амплитуда покачивания в покое, px; 0 — стоит. */
  float_px: number;

  glyph: DecorGlyph | null;
  marks: PlanMark[] | null;

  /** Карта: метка внутри `rect`, пиксели от его левого верхнего угла. */
  pin: { x: number; y: number } | null;

  /** Маски «не человек» для `layer: "behind"`. */
  behind: { dir: string; first: number; last: number } | null;

  /** Социальный момент (`kind: "social"`); у остальных видов `null`. */
  social: PlanSocial | null;
};

export type PlanSceneBg = {
  kind: SceneBgKind;
  color: string;
  color2: string;
  /** Шаг клетки листа, px. */
  grid: number;
  line_color: string;
  /** Заранее размытый кадр для `still`. */
  asset: string | null;
};

export type PlanScene = {
  layout: SceneLayout;
  start: number;
  end: number;
  in_frames: number;
  out_frames: number;
  /** Окно говорящего в покое. */
  window: Rect;
  radius: number;
  tilt: number;
  /** Видео внутри окна в покое: сдвиг и масштаб блока W×H. */
  scale: number;
  tx: number;
  ty: number;
  bg: PlanSceneBg;
  chrome: SceneChrome;
  bezel: number;
  bezel_color: string;
  heading: PlanOverlay | null;
  items: PlanOverlay[];
  /**
   * Спикер вырезан по силуэту (`matte.cut_out_scenes`): папка покадровых масок
   * человека и кадры, на которые они посчитаны. Нет поля — в окне видео целиком.
   */
  // `feather: false` — смена фона: окно во весь кадр, края не растушёвываются.
  cutout?: { dir: string; first: number; last: number; feather?: boolean } | null;
};

export type PlanVisuals = {
  version: number;
  overlays: PlanOverlay[];
  scenes: PlanScene[];
};

/** План без графики (старый или с выключенным флагом) — `null`, и слой молчит. */
export const visualsOf = (plan: RenderPlan): PlanVisuals | null => {
  const raw = (plan.meta ?? {}).visuals as PlanVisuals | undefined;
  if (!raw || typeof raw !== "object") return null;
  const overlays = Array.isArray(raw.overlays) ? raw.overlays : [];
  const scenes = Array.isArray(raw.scenes) ? raw.scenes : [];
  if (!overlays.length && !scenes.length) return null;
  return { version: raw.version ?? 1, overlays, scenes };
};
