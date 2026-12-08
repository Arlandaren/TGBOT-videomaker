/**
 * Пословные субтитры: три состояния слова, glass-панель, контейнер растёт под
 * контент сам.
 *
 * Анимация — код, а не модель (§0.2). Пресет задаёт только числа.
 *
 * Всё время считается в кадрах от округлённых до сетки границ. Секунды в плане
 * лежат с точностью до миллисекунды и между кадрами не попадают, поэтому по
 * времени первый отрисованный кадр приходился на середину подъёма: слово
 * стартовало с альфы 0.09-0.45, и момент появления гулял от ролика к ролику.
 *
 * Раскладка целиком приезжает из Python (Ф5). Три следствия, ради которых это
 * сделано:
 *
 * 1. Акцент — это `fontSize`, а не `transform: scale`. Масштаб не меняет
 *    layout-ширину, поэтому увеличенное слово просто накрывало соседа и
 *    оставалось увеличенным до конца блока (AUDIT §8.1). Кегль меряется
 *    браузером, и наезда нет по построению.
 * 2. Слова разделяет НАСТОЯЩИЙ пробел кеглем строки, а не flex-`gap`: `gap`
 *    не растёт вместе с акцентом, и Python не может его предсказать. Тем же
 *    пробелом меряет строку `src/core/geometry.py` и линейка `measure.mjs`.
 * 3. Перенос строк уже сделан: строка гарантированно влезает в бюджет, поэтому
 *    здесь стоит `nowrap` и никто ничего не режет. Ровно до тех пор, пока в
 *    блоке есть прямоугольник: без него (метрик шрифта не было) Python ширину
 *    не считал, и переносит браузер.
 */

import React from "react";
import { interpolate, spring, useCurrentFrame, useVideoConfig } from "remotion";
import type { PlanBlock, PlanWord, Preset } from "../types";
import { behindStyle, useBehindMasks } from "./Behind";
import type { CameraState } from "./Camera";
import {
  MIN_ANIM_FRAMES,
  animFrames,
  animNum,
  easeOut,
  fadeFrames,
  motionPx,
  popBump,
  rgba,
  springFrames,
} from "../style";

type WordState = "ghost" | "active" | "past";

const stateOf = (word: PlanWord, frame: number, fps: number): WordState => {
  if (frame < Math.round(word.start * fps)) return "ghost";
  if (frame <= Math.round(word.end * fps)) return "active";
  return "past";
};

/**
 * Хвост блока в кадрах: столько он живёт после своего конца. Считается в одном
 * месте — им живут и Block, и фильтр видимости.
 *
 * Нижняя граница нахлёста приезжает из пресета (`block_overlap_min_ms`): блок
 * обязан быть ещё виден, когда пришёл новый, иначе между репликами моргает
 * пустой кадр, а 100-140 мс пресетов на это не хватает ни на одном fps.
 *
 * Известная цена: `animFrames` держит пол в восемь кадров, и на 24 fps хвост
 * выходит 333 мс вместо заказанных планом 200-250 мс (на 30 fps — 267 мс, на
 * 60 — 217 мс). Два закона здесь спорят, и спор решается в пользу восьми
 * кадров: полоса в миллисекундах — это про то, что уходящий блок ещё виден, а
 * восемь кадров — про то, что его уход вообще читается как движение, а не как
 * мигание. Сама альфа при этом падает быстрее окна: к середине хвоста она уже
 * 0.06, так что ЧИТАЕМЫЙ нахлёст держится в полосе, а за неё выходит только
 * формальное окно.
 */
const blockOutFrames = (preset: Preset, fps: number): number => {
  const a = preset.animation;
  return animFrames(Math.max(a.block_out_ms, animNum(a, "block_overlap_min_ms", 220)), fps);
};

// ------------------------------------------------------------------ регистр блока

/**
 * Тихий регистр субтитра (STYLE_PLAN §1.4.1).
 *
 * Регистров в эталоне ДВА, и верхний — не уменьшённый плакат: кегль 1.5 %
 * высоты кадра против 6.2 %, золота нет ни одного слова, выключка влево у
 * левого края, строк до четырёх. Пока стиль от позиции не зависел, верхний блок
 * выезжал тем же огромным кеглем с золотым словом.
 */
type QuietRegister = NonNullable<Preset["caption"]["quiet"]>;

const quietRegister = (preset: Preset, block: PlanBlock): QuietRegister | null => {
  // Решает Python и присылает флагом (§0): регистр зависит от позиции, а
  // позиция — от того, куда встала картинка. Выводить это здесь заново значило
  // бы считать раскладку вторым кодом, который с Python разойдётся молча.
  if (block.quiet !== true) return null;
  const quiet = preset.caption.quiet;
  return quiet && quiet.enabled ? quiet : null;
};

/**
 * Титр первых секунд (STYLE_PLAN §5) — третий регистр.
 *
 * Плакат наверху, набранный кеглем, которого в субтитрах не бывает: в эталоне
 * высота глифов большого слова 10.1 % высоты кадра при потолке плаката 7.5 %.
 * Решает Python и присылает флагом, как и тихий регистр: текста титра нет ни в
 * речи, ни в блоках EDL — он приезжает из заголовка ролика.
 */
type TitleCardRegister = NonNullable<Preset["caption"]["title_card"]>;

const titleCardRegister = (preset: Preset, block: PlanBlock): TitleCardRegister | null => {
  if (block.title_card !== true) return null;
  const card = preset.caption.title_card;
  return card && card.enabled ? card : null;
};

/**
 * Пресет, которым нарисован ЭТОТ блок: тема, её тихий регистр или титр.
 *
 * Подмена чисел, а не вторая ветка рисования: ниже всё считается от
 * `font.size`, `caption.align` и панели, и регистр, выраженный пресетом,
 * проходит через это как обычная тема. Ровно так же его считает Python
 * (`preset.Quiet.preset`, `preset.TitleCard.preset`) — одна подмена на оба
 * рендерера, поэтому сверка коробки блока с Chromium остаётся верной во всех
 * регистрах.
 *
 * `accent_scale`/`shout_scale` обнуляются вслед за Python: у тихого блока
 * выделения нет вовсе, и в плане его слова приходят уже без него — числа
 * остались бы висеть только на запасном пути, где кегля в плане нет.
 *
 * У титра наоборот: выделение несёт РАЗМЕР большого слова, а цвета у него нет
 * — в титре эталона золота нет ни пикселя (#FDFAF2 против акцентного #F3D28F),
 * поэтому акцентный цвет подменяется цветом обычного слова. Регистры
 * взаимоисключающи: титр — это плакат, и `quiet` у него всегда `false`.
 */
/**
 * Плашка пункта перечисления — четвёртый класс блока (`preset.Pill`).
 *
 * Та же подмена чисел, что у тихого регистра и титра: плашка — это блок со
 * стеклом, только кегль мелкий, строка одна, а стекло затемнено и скруглено в
 * капсулу. Кегль и разрядка приезжают с самим блоком: Python мог ужать стопку
 * под длинный пункт и срезать разрядку темы (`Pill.preset`).
 */
type PillRegister = NonNullable<Preset["caption"]["pill"]>;

const pillRegister = (preset: Preset, block: PlanBlock): PillRegister | null => {
  if (!block.pill) return null;
  return preset.caption.pill ?? null;
};

const registerPreset = (preset: Preset, block: PlanBlock): Preset => {
  const ps = registerOf(preset, block);
  // Блок на светлой сцене графики («бумага»): цвета решил Python
  // (`overlays.light_ink`), правило контраста темы здесь уже не нужно.
  const ink = block.ink;
  if (!ink) return ps;
  return {
    ...ps,
    colors: {
      ...ps.colors,
      active: ink.text,
      past: ink.text,
      ghost: ink.text,
      accent: ink.accent,
      shout: ink.accent,
      outline: ink.outline,
      shadow: ink.shadow,
    },
  };
};

const registerOf = (preset: Preset, block: PlanBlock): Preset => {
  const pill = pillRegister(preset, block);
  if (pill && block.pill) {
    return {
      ...preset,
      accent_font: null,
      font: {
        ...preset.font,
        size: block.pill.font_size,
        letter_spacing: block.pill.letter_spacing,
        word_spacing: block.pill.word_spacing,
      },
      caption: { ...preset.caption, line_height: pill.line_height, align: "left" },
      panel: {
        ...preset.panel,
        enabled: true,
        color: pill.tint_color,
        opacity: pill.tint_opacity,
        blur: pill.blur,
        radius: pill.radius,
        padding_x: pill.padding_x,
        padding_y: pill.padding_y,
        border_color: pill.border_color,
        border_opacity: pill.border_opacity,
        border_width: pill.border_width,
        glass_color: pill.glass_color,
        glass_opacity: pill.glass_opacity,
      },
      animation: { ...preset.animation, accent_scale: 1, shout_scale: 1 },
    };
  }
  const card = titleCardRegister(preset, block);
  if (card) {
    return {
      ...preset,
      font: { ...preset.font, size: card.font_size },
      caption: {
        ...preset.caption,
        margin: card.margin,
        line_height: card.line_height,
      },
      // Титр набран одним шрифтом — как и в `TitleCard.preset` на стороне Python.
      accent_font: null,
      colors: {
        ...preset.colors,
        accent: preset.colors.active,
        shout: preset.colors.active,
      },
      panel: { ...preset.panel, enabled: card.panel && preset.panel.enabled },
      animation: {
        ...preset.animation,
        accent_scale: card.accent_scale,
        shout_scale: card.accent_scale,
      },
    };
  }
  const quiet = quietRegister(preset, block);
  if (!quiet) return preset;
  return {
    ...preset,
    accent_font: null,
    font: { ...preset.font, size: quiet.font_size },
    caption: {
      ...preset.caption,
      margin: quiet.margin,
      line_height: quiet.line_height,
      align: quiet.align,
    },
    panel: { ...preset.panel, enabled: quiet.panel && preset.panel.enabled },
    geometry: {
      ...preset.geometry,
      max_line_width_ratio:
        quiet.max_line_width_ratio ?? preset.geometry.max_line_width_ratio,
    },
    animation: { ...preset.animation, accent_scale: 1, shout_scale: 1 },
  };
};

/** Шрифт значка: из бандла (`Root.tsx`), системный — запасной для своей машины. */
const EMOJI_FONT = '"ReelbotEmoji", "Noto Color Emoji", sans-serif';

const emphasisScale = (word: PlanWord, preset: Preset): number => {
  // Поправка кегля второго шрифта — то же число, что в `geometry.emphasis_size`.
  const own = preset.accent_font?.scale ?? 1;
  if (word.emphasis === "accent") return preset.animation.accent_scale * own;
  if (word.emphasis === "shout") return preset.animation.shout_scale * own;
  return 1;
};

/** То же объявление стоит в `render/measure.mjs` — сверка меряет то, что в кадре. */
const ACCENT_FONT_FEATURES = '"calt" 0';

/**
 * Шрифт выделенного слова в теме с парой шрифтов. Кегль и letter-spacing слово
 * получает как обычно: Python мерил его этим шрифтом и этим кеглем.
 */
const accentFontStyle = (word: PlanWord, preset: Preset): React.CSSProperties => {
  const accent = preset.accent_font;
  if (!accent || (word.emphasis !== "accent" && word.emphasis !== "shout")) return {};
  return {
    fontFamily: `"ReelbotAccent", "${accent.family}", sans-serif`,
    fontWeight: accent.weight,
    // Контекстные замены выключены: рукописный шрифт (Caveat) подменяет формы
    // букв по соседям, и слово выходит на 3-30 px шире, чем намерил Python —
    // его замер знает ширины, кернинг и лигатуры, а `calt` не знает. При
    // ненулевой разрядке Chromium выключает их сам, здесь разрядка нулевая.
    fontFeatureSettings: ACCENT_FONT_FEATURES,
  };
};

/**
 * Кегль слова в пикселях.
 *
 * Считает его Python: он же им мерил строку и решал перенос, и длинное слово,
 * ужатое под ширину строки, известно только ему. План, собранный до Ф5, поля
 * не несёт — тогда кегль выводится из выделения здесь, но всё равно как
 * РАЗМЕР, а не как масштаб. Поле объявлено в `types.ts` (чужой файл) ещё не
 * будет, поэтому читаем через узкий каст.
 */
const wordSize = (word: PlanWord, preset: Preset): number => {
  const own = (word as PlanWord & { size?: number | null }).size;
  return typeof own === "number" && own > 0 ? own : preset.font.size * emphasisScale(word, preset);
};

/**
 * Пробел между словами: настоящий символ, набранный кеглем СТРОКИ.
 *
 * Кегль строки — самый мелкий кегль её слов (`geometry.line_size`): обычные
 * слова блока набраны одним кеглем, выделенное крупнее. Блок, который не влез,
 * ужимается целиком, блок с короткой строкой растёт под ширину кадра — и
 * пробел кеглем контейнера у ужатой строки оставался прежним при измельчавших
 * буквах: слова разъезжались вдвое шире задуманного.
 *
 * Разрядка и поправка темы к пробелу объявлены здесь же в em — то есть от
 * кегля строки, как их считает `geometry.space_width`. Тем же спаном строку
 * меряет `render/measure.mjs`.
 */
const gapStyle = (line: PlanWord[], preset: Preset): React.CSSProperties => ({
  fontSize: Math.min(...line.map((word) => wordSize(word, preset))),
  letterSpacing: `${preset.font.letter_spacing}em`,
  wordSpacing: `${preset.font.word_spacing ?? 0}em`,
});

// ------------------------------------------------------------------ контраст (Ф9)

/**
 * Правило контраста из пресета. Секции ещё нет в `types.ts` (чужой файл), а
 * пресет уезжает в план целиком — читаем через узкий каст.
 */
type ContrastRule = {
  enabled: boolean;
  min_ratio: number;
  luma_dark: number;
  luma_light: number;
  panel_opacity_dark: number;
  panel_opacity_light: number;
  text_dark: string;
  text_light: string;
};

const contrastRule = (preset: Preset): ContrastRule | null => {
  const rule = (preset as Preset & { contrast?: ContrastRule }).contrast;
  return rule && rule.enabled ? rule : null;
};

const clamp01 = (v: number): number => Math.max(0, Math.min(1, v));

const channels = (hex: string): [number, number, number] => {
  let v = hex.replace("#", "");
  if (v.length === 3) {
    v = v
      .split("")
      .map((c) => c + c)
      .join("");
  }
  return [
    parseInt(v.slice(0, 2), 16) / 255,
    parseInt(v.slice(2, 4), 16) / 255,
    parseInt(v.slice(4, 6), 16) / 255,
  ];
};

const toHex = (rgb: [number, number, number]): string =>
  "#" +
  rgb
    .map((c) =>
      Math.round(clamp01(c) * 255)
        .toString(16)
        .padStart(2, "0"),
    )
    .join("");

/** sRGB → линейный свет и обратно: смешивать и сравнивать яркости можно только там. */
const toLinear = (c: number): number =>
  c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
const toSrgb = (l: number): number =>
  l <= 0.0031308 ? l * 12.92 : 1.055 * Math.pow(l, 1 / 2.4) - 0.055;

/** Относительная яркость по WCAG. `bg_luma` из плана — уже она, мерить нечего. */
const luminance = (hex: string): number => {
  const [r, g, b] = channels(hex).map(toLinear);
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};

const contrastRatio = (a: number, b: number): number =>
  (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);

const mixHex = (a: string, b: string, t: number): string => {
  const ca = channels(a);
  const cb = channels(b);
  return toHex([0, 1, 2].map((i) => ca[i] + (cb[i] - ca[i]) * t) as [number, number, number]);
};

/**
 * Минимальная прозрачность панели, при которой контраст берёт порог.
 *
 * Панель кладётся альфой поверх фона, и Chromium смешивает их в sRGB, поэтому
 * решается уравнение тоже в sRGB: яркость под текстом линейна по альфе именно
 * там. Светлый текст просит фон темнее порога, тёмный — светлее; знак решает
 * сравнение с яркостью самой панели.
 */
const panelOpacityFor = (
  bgLuma: number,
  panelLuma: number,
  textLuma: number,
  minRatio: number,
): number => {
  const target =
    textLuma > panelLuma
      ? (textLuma + 0.05) / minRatio - 0.05
      : minRatio * (textLuma + 0.05) - 0.05;
  const from = toSrgb(clamp01(bgLuma));
  const to = toSrgb(clamp01(panelLuma));
  if (Math.abs(to - from) < 1e-6) return 0;
  return clamp01((toSrgb(clamp01(target)) - from) / (to - from));
};

type Look = { panelOpacity: number; text: string };

/**
 * Прозрачность панели и цвет обычного слова под конкретным фоном.
 *
 * Между опорными точками пресета ведём линейно — это стиль. Дальше считаем
 * получившийся контраст и, если он ниже порога, включаем закон, и оба рычага
 * работают в паре:
 *
 * 1. Панель поднимается ровно до порога (там, где панель вообще есть).
 * 2. Цвет текста переключается на ту опорную точку, которая на этом фоне даёт
 *    БОЛЬШИЙ контраст — ступенькой, а не смесью.
 *
 * Второй рычаг обязателен, иначе у пресета без панели правило не просто не
 * работает, а вредит: линейная смесь #FFFFFF → #0A0D12 проходит через яркость
 * самого фона, и на bg_luma 0.40 в bold контраст падал до 1.05 — текст сливался
 * с фоном, тогда как белый без всякого правила давал 2.33. Ниже порога 4.5
 * сидел весь диапазон 0.20…0.65, то есть обычное дневное видео.
 *
 * Гарантия держится на данных пресета: опорные точки обязаны расходиться
 * настолько, чтобы на любом фоне хоть одна брала порог (для bold это #FFFFFF и
 * #000000: в худшей точке bg ≈ 0.19 обе дают 4.58). Это проверяет
 * test_contrast_rule_has_a_lever_on_every_background.
 *
 * `bg_luma = null` — никто не мерил, пресет играет как играл.
 *
 * Здесь живёт только ЗАСЛОНКА — тёмная подложка, которую правило поднимает ради
 * порога. Матовое стекло (`panel.glass_*`) к читаемости отношения не имеет и
 * считается отдельно: в эталоне оно не коррелирует ни с яркостью фона, ни с его
 * суетливостью, то есть это украшение, а не предохранитель (STYLE_PLAN §1.4).
 */
const lookFor = (preset: Preset, bgLuma: number | null | undefined): Look => {
  const base: Look = { panelOpacity: preset.panel.opacity, text: preset.colors.active };
  const rule = contrastRule(preset);
  if (!rule || bgLuma == null || !isFinite(bgLuma)) return base;

  const span = rule.luma_light - rule.luma_dark;
  const t = span > 1e-6 ? clamp01((bgLuma - rule.luma_dark) / span) : bgLuma > rule.luma_dark ? 1 : 0;
  const styled = mixHex(rule.text_dark, rule.text_light, t);
  const styledOpacity =
    rule.panel_opacity_dark + (rule.panel_opacity_light - rule.panel_opacity_dark) * t;

  const panelLuma = luminance(preset.panel.color);
  /** Яркость ПОД текстом: фон, прикрытый панелью этой прозрачности. */
  const under = (opacity: number): number =>
    preset.panel.enabled
      ? toLinear(toSrgb(clamp01(bgLuma)) + (toSrgb(panelLuma) - toSrgb(clamp01(bgLuma))) * opacity)
      : clamp01(bgLuma);

  /** Цвет + минимальная панель, при которой он берёт порог (панели нет — как есть). */
  const attempt = (text: string): Look & { ratio: number } => {
    const textLuma = luminance(text);
    let opacity = styledOpacity;
    if (preset.panel.enabled && contrastRatio(textLuma, under(opacity)) < rule.min_ratio) {
      opacity = Math.max(opacity, panelOpacityFor(bgLuma, panelLuma, textLuma, rule.min_ratio));
    }
    opacity = clamp01(opacity);
    return { panelOpacity: opacity, text, ratio: contrastRatio(textLuma, under(opacity)) };
  };

  const stylish = attempt(styled);
  if (stylish.ratio >= rule.min_ratio) {
    return { panelOpacity: stylish.panelOpacity, text: stylish.text };
  }
  // Порог не взят ни панелью, ни стилевой смесью — берём лучшую опорную точку.
  // Хуже обеих опорных точек не отдаём НИКОГДА: это и есть провал середины.
  return [stylish, attempt(rule.text_dark), attempt(rule.text_light)].reduce((a, b) =>
    b.ratio > a.ratio ? b : a,
  );
};

// ------------------------------------------------------------------ слово

/**
 * Мягкая тень вместо обводки.
 *
 * Жирный шрифт с чёрным контуром читается как дефолтный шаблон монтажки, а под
 * панелью обводка вдобавок избыточна. Читаемость держат четыре слоя: гало без
 * смещения работает как размытый контур, дальше контактная тень, средняя и
 * широкая подложка, которая гасит светлый фон под всей строкой.
 */
const softShadow = (preset: Preset): string => {
  const s = preset.font.size;
  const c = preset.colors.shadow;
  // Плотность тени темы (`caption.shadow_strength`): тонкому шрифту обычной
  // мало. Те же числа — в `_shadows` (skia_layer.py).
  const k = preset.caption.shadow_strength ?? 1;
  const a = (alpha: number) => Math.min(1, alpha * k);
  return [
    `0 0 ${Math.round(s * 0.07)}px ${rgba(c, a(0.5))}`,
    `0 ${Math.max(1, Math.round(s * 0.012))}px ${Math.round(s * 0.03)}px ${rgba(c, a(0.55))}`,
    `0 ${Math.round(s * 0.05)}px ${Math.round(s * 0.1)}px ${rgba(c, a(0.42))}`,
    `0 ${Math.round(s * 0.11)}px ${Math.round(s * 0.26)}px ${rgba(c, a(0.3))}`,
  ].join(", ");
};

// Радиус свечения выделенного слова, доля его кегля. То же число — в
// `skia_layer.py` (`GLOW_RADIUS`).
const GLOW_RADIUS = 0.2;

/**
 * Тень слова: мягкая тень темы, а у выделенного слова темы со свечением
 * (`caption.accent_glow`) ещё и ореол его же цветом. Ореол стоит первым,
 * то есть верхним: тёмная тень под ним гасит фон, а не его.
 */
const wordShadow = (word: PlanWord, preset: Preset, color: string, size: number): string => {
  const glow = preset.caption.accent_glow ?? 0;
  const loud = word.emphasis === "accent" || word.emphasis === "shout";
  if (!(glow > 0) || !loud || !/^#([0-9a-f]{3}|[0-9a-f]{6})$/i.test(color)) {
    return softShadow(preset);
  }
  return `0 0 ${Math.round(size * GLOW_RADIUS)}px ${rgba(color, glow)}, ${softShadow(preset)}`;
};

// Печать числа (`number_type_ms`): пределы длительности и уход курсора, мс.
// Те же числа — в `skia_layer.py` (`TYPE_MIN_MS`, `TYPE_MAX_MS`, `TYPE_CURSOR_OUT_MS`).
const TYPE_MIN_MS = 240;
const TYPE_MAX_MS = 900;
const TYPE_CURSOR_OUT_MS = 140;

/** Рамка-курсор печати: размеры в пикселях от кегля слова, все целые. */
const typeCursor = (size: number) => {
  const width = Math.round(size * 0.5);
  const stroke = Math.max(2, Math.round(size * 0.05));
  return {
    width,
    height: 2 * Math.round(size * 0.43),
    stroke,
    arm: Math.max(stroke + 1, Math.round(width * 0.3)),
    gap: Math.round(size * 0.08),
  };
};

const Word: React.FC<{ word: PlanWord; preset: Preset; neutral: string; gone?: number }> = ({
  word,
  preset,
  neutral,
  gone = 0,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const state = stateOf(word, frame, fps);
  const a = preset.animation;

  // Пружина стартует в кадре, когда слово прозвучало. Ghost-слова уже
  // нарисованы на своих местах и своим кеглем, поэтому контейнер не прыгает.
  const framesSinceStart = frame - Math.round(word.start * fps);

  // Транзиентный «пшик» и ничего больше. Раньше сюда домножался accent_scale,
  // и слово навсегда застывало увеличенным: пик 1.53, постоянный наезд до
  // 122 px (AUDIT §8.1). Теперь размер — это layout, а масштаб живёт восемь
  // кадров (`MIN_ANIM_FRAMES` длиннее, чем pop_ms 130-160 в пресетах: на 30 fps
  // это 267 мс) и на 1.05 физически не может дотянуться до соседа.
  const bump = state === "ghost" ? 0 : popBump(framesSinceStart / animFrames(a.pop_ms, fps));
  const scale = 1 + (a.pop_scale - 1) * bump;

  // Угол умножается на пружину НАПРЯМУЮ, без `interpolate`. Раньше её значение
  // проходило через `interpolate(..., { extrapolateRight: "clamp" })`, и весь
  // перелёт выбрасывался: пружина выходит на 1.0 к четвёртому кадру и дальше
  // 5-19 кадров стоит полкой на своём максимуме (замер: glass 24 fps — пик
  // 1.143, пять кадров зажаты; bold 60 fps — пик 1.224, двадцать два кадра).
  // То есть длительность привели к натуральной, а упругость, ради которой это
  // делали, срезали клампом — и видимого движения оставалось 3-4 кадра при
  // законе в восемь (AUDIT §8.3). Теперь угол проскакивает цель на 14-22 % и
  // возвращается, как соседний Broll.tsx, который клампа на выходе не ставит.
  const rotate =
    word.emphasis === "shout" && state !== "ghost"
      ? a.shout_rotate *
        spring({
          frame: Math.max(0, framesSinceStart),
          fps,
          durationInFrames: springFrames(fps, {
            damping: a.spring_damping,
            stiffness: a.spring_stiffness,
            mass: a.spring_mass,
          }),
          config: {
            damping: a.spring_damping,
            stiffness: a.spring_stiffness,
            mass: a.spring_mass,
          },
        })
      : 0;

  // Акцент и крик держат свой цвет при любом фоне: это опознавательный знак
  // стиля. Контраст правит только обычное слово. Цена решения известна: в
  // пресете без панели (bold) салатовый #28E07B над светлым фоном (bg_luma
  // 0.85) даёт контраст 1.34 при пороге 4.5 — выделенное слово там держится
  // только на тени. Дать ему рычаг можно лишь данными (подложка или своя пара
  // цветов в contrast); пока этого нет, знание живёт здесь.
  //
  // Цвет держится за РОЛЬЮ слова, а не за его состоянием (С2). Пока он жил
  // только в `active`, золото вспыхивало на слове ровно на время его
  // произнесения и тут же сменялось белым: в кадре 55 эталонного плана
  // «человек» уже белый, хотя выделен. У эталона выделенное слово держит свой
  // цвет весь блок, а состояние выражено присутствием — слова ещё нет или оно
  // уже стоит в полную силу.
  const spoken = state !== "ghost";
  const color =
    word.emphasis === "accent" && spoken
      ? preset.colors.accent
      : word.emphasis === "shout" && spoken
        ? preset.colors.shout
        : neutral;

  // ghost_opacity гасит слово, но не убирает его из потока: место под него
  // зарезервировано, и панель не меняет размер, когда слово зазвучит.
  const target =
    state === "active"
      ? 1
      : state === "past"
        ? preset.colors.past_opacity
        : preset.colors.ghost_opacity;

  // Проявление слова (`word_in_ms`). Ноль — прежнее мгновенное включение.
  //
  // Раньше слово переключалось из ghost в active за ОДИН кадр: с
  // `ghost_opacity: 0.0` это значит из небытия сразу в полную силу. У эталона
  // на том же месте четыре кадра нарастающей яркости (замерено по слову
  // «вставляет», 8.9-9.2 с). Разница видна именно в движении: блок приходит
  // мягко, а слова внутри него щёлкают.
  //
  // Порог `MIN_ANIM_FRAMES` здесь не применяется, и это `fadeFrames`, а не
  // `animFrames`: восемь кадров — закон про ДВИЖЕНИЕ, а проявление эталона
  // втрое короче (см. комментарий у самого `fadeFrames`).
  // Число ПЕЧАТАЕТСЯ (`number_type_ms`): открывается слева направо за
  // рамкой-курсором из четырёх уголков, как «12 000 000 ₽» в образце «монтаж
  // за 2000». Числом считается слово с двумя цифрами и больше. Такое слово не
  // проявляется и не выезжает — его показывает сама печать.
  const typeMs = animNum(a, "number_type_ms", 0);
  const typed = typeMs > 0 && (word.text.match(/[0-9]/g) ?? []).length >= 2;
  const typeFrames = typed
    ? fadeFrames(Math.max(TYPE_MIN_MS, Math.min(TYPE_MAX_MS, typeMs * Array.from(word.text).length)), fps)
    : 0;
  const typedShare =
    !typed || state === "ghost" ? 0 : Math.min(1, (framesSinceStart + 1) / typeFrames);
  const cursorAlpha =
    typed && state !== "ghost"
      ? Math.min(1, (framesSinceStart + 1) / 2) *
        (1 -
          interpolate(
            framesSinceStart,
            [typeFrames, typeFrames + fadeFrames(TYPE_CURSOR_OUT_MS, fps)],
            [0, 1],
            { extrapolateLeft: "clamp", extrapolateRight: "clamp" },
          )) *
        (1 - gone)
      : 0;

  const reveal = animNum(a, "word_in_ms", 0);
  const revealed = typed
    ? 1
    : reveal > 0 && state !== "ghost"
      ? interpolate(framesSinceStart, [0, fadeFrames(reveal, fps)], [0, 1], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        })
      : 1;
  // Ведём от ghost к цели, а не от нуля: у темы с видимым ghost (bold, 0.22)
  // слово уже стоит в кадре, и падать до нуля ему незачем — это читалось бы
  // как моргание, а не как проявление.
  // `gone` — уход блока стиранием (`block_out_sweep`): доля, на которую это
  // слово уже стёрто. Ноль всё время, пока блок стоит.
  const opacity =
    (preset.colors.ghost_opacity + (target - preset.colors.ghost_opacity) * revealed) * (1 - gone);

  // Слово проявляется ИЗ РАСФОКУСА (`word_blur_px`) и в него же уходит при
  // стирании. Образец — «монтаж за 2000»: строка не включается, а наводится на
  // резкость. Только фильтр: метрику слова он не трогает, раскладка та же.
  // Призрак (слово ещё не прозвучало) стоит резким — у тем с видимым призраком
  // поле не включают.
  const blurPx = motionPx(a, "word_blur_px", 0);
  const blur = blurPx * Math.min(1, (state === "ghost" ? 0 : 1 - revealed) + gone);

  // Выезд слова снизу — только трансформом. Кегль и трекинг трогать нельзя:
  // ширины строк посчитал Python и сверяет с Chromium с точностью 2 px.
  const rise = motionPx(a, "word_rise_px", 0) * (1 - revealed);

  // Удар ударного слова: затухающая тряска по горизонтали сразу после того,
  // как слово прозвучало (`shout_shake_px`). Только трансформ; после окна —
  // ровно ноль, слово стоит на своём месте. Случайности нет: фаза — от кадра.
  const shakeFrames = Math.max(MIN_ANIM_FRAMES, Math.round(0.36 * fps));
  const shakeT = framesSinceStart / shakeFrames;
  const shake =
    word.emphasis === "shout" && state !== "ghost" && shakeT >= 0 && shakeT < 1
      ? motionPx(a, "shout_shake_px", 0) *
        (1 - shakeT) *
        (1 - shakeT) *
        Math.sin(Math.PI * 2 * 3 * shakeT)
      : 0;

  if (typed) {
    // Печать: текст обрезан справа по доле `typedShare`, курсор стоит сразу за
    // открытой частью. Обрезка — на внутреннем боксе, курсор — рядом с ним:
    // иначе он обрезался бы вместе с текстом. Внешний бокс той же ширины, что
    // у обычного слова: раскладку мерил Python.
    const s = wordSize(word, preset);
    const cur = typeCursor(s);
    const corner = (h: "left" | "right", v: "top" | "bottom"): React.CSSProperties => ({
      position: "absolute",
      [h]: 0,
      [v]: 0,
      width: cur.arm,
      height: cur.arm,
      boxSizing: "border-box",
      [`border${h === "left" ? "Left" : "Right"}`]: `${cur.stroke}px solid ${neutral}`,
      [`border${v === "top" ? "Top" : "Bottom"}`]: `${cur.stroke}px solid ${neutral}`,
    });
    return (
      <span
        style={{
          display: "inline-block",
          position: "relative",
          fontSize: s,
          ...accentFontStyle(word, preset),
          color,
          transform: `translate(${shake.toFixed(2)}px, 0px) scale(${scale}) rotate(${rotate}deg)`,
          transformOrigin: "center bottom",
          willChange: "transform, opacity",
        }}
      >
        <span
          style={{
            display: "inline-block",
            opacity,
            textShadow: wordShadow(word, preset, color, s),
            filter: blur > 0.01 ? `blur(${blur.toFixed(2)}px)` : undefined,
            clipPath:
              typedShare < 1
                ? `inset(-100% ${((1 - typedShare) * 100).toFixed(3)}% -100% -100%)`
                : undefined,
          }}
        >
          {word.text}
          {word.emoji ? <span style={{ textShadow: "none" }}> {word.emoji}</span> : null}
        </span>
        {cursorAlpha > 0 ? (
          <span
            style={{
              position: "absolute",
              left: `calc(${(typedShare * 100).toFixed(3)}% + ${cur.gap}px)`,
              top: "50%",
              marginTop: -cur.height / 2,
              width: cur.width,
              height: cur.height,
              opacity: cursorAlpha,
            }}
          >
            <span style={corner("left", "top")} />
            <span style={corner("right", "top")} />
            <span style={corner("left", "bottom")} />
            <span style={corner("right", "bottom")} />
          </span>
        ) : null}
      </span>
    );
  }

  return (
    <span
      style={{
        display: "inline-block",
        fontSize: wordSize(word, preset),
        ...accentFontStyle(word, preset),
        color,
        opacity,
        transform: `translate(${shake.toFixed(2)}px, ${rise}px) scale(${scale}) rotate(${rotate}deg)`,
        transformOrigin: "center bottom",
        willChange: "transform, opacity",
        textShadow: wordShadow(word, preset, color, wordSize(word, preset)),
        filter: blur > 0.01 ? `blur(${blur.toFixed(2)}px)` : undefined,
      }}
    >
      {word.text}
      {/* Эмодзи — цветной глиф: тень под ним читается как грязь, гасим. */}
      {word.emoji ? <span style={{ textShadow: "none" }}> {word.emoji}</span> : null}
    </span>
  );
};

const Block: React.FC<{ block: PlanBlock; preset: Preset }> = ({ block, preset }) => {
  const frame = useCurrentFrame();
  const { fps, width, durationInFrames } = useVideoConfig();
  const a = preset.animation;

  const startFrame = Math.round(block.start * fps);
  const endFrame = Math.round(block.end * fps);
  // Пауза между блоками (С4). Больше нуля — блок уходит ДО своего конца, и на
  // экране остаётся пустой промежуток; ноль — прежнее поведение, блок уходит
  // ПОСЛЕ конца и лежит на следующем всё время нахлёста.
  //
  // Эталон делает первое. На кадрах 165-167 в нём нет текста ВООБЩЕ — три кадра
  // пустого экрана между блоками, и нахлёста нет ни на одном стыке. Дыра,
  // которой здесь боялись, читается как пауза, а не как сбой, и именно она
  // снимает причину, по которой уходящий блок приходилось УВОДИТЬ движением:
  // разводить нечего, два текста больше не встречаются.
  const gapFrames = fadeFrames(animNum(a, "block_gap_ms", 0), fps);
  const leavesEarly = animNum(a, "block_gap_ms", 0) > 0;
  const inFrames = leavesEarly ? fadeFrames(a.block_in_ms, fps) : animFrames(a.block_in_ms, fps);
  // Хвост обязан уложиться В КОМПОЗИЦИЮ. Её длину задаёт `plan.duration`, и она
  // ничего не знает про хвост: длины хвоста нет ни в EDL, ни в плане, её решает
  // рендерер. У последнего блока эталонного ролика end приходится на кадр 441
  // при 443 кадрах композиции — из восьми кадров ухода рисуется ОДИН, и ролик
  // обрывается на альфе 0.58 жёстким срезом. Поэтому: места хватает — уходим
  // как обычно; места меньше восьми кадров — не уходим ВОВСЕ и честно стоим до
  // конца композиции. Огрызок анимации хуже её отсутствия — так же решает
  // Broll.tsx при `travel < MIN_ANIM_FRAMES`, и так же велит DoD Ф8: ни одна
  // анимация не короче восьми кадров. Настоящее лекарство — продлить
  // композицию на хвост последнего блока, но это `render_plan.py`.
  const room = durationInFrames - 1 - endFrame;
  // Уход ДО конца лежит внутри собственного времени блока, поэтому места в
  // композиции ему искать не нужно — оговорка про `room` касается только
  // прежнего режима, где хвост торчал за `end`.
  const outFrames = leavesEarly
    ? fadeFrames(a.block_out_ms, fps)
    : room >= MIN_ANIM_FRAMES
      ? Math.min(blockOutFrames(preset, fps), room)
      : 0;
  const outStart = leavesEarly ? endFrame - gapFrames - outFrames : endFrame;

  // Блок появляется от своего начала и уходит ПОСЛЕ своего конца. Раньше он
  // гас за block_out_ms до конца, то есть таял прямо на последнем слове, а
  // между соседними блоками (`a.end == b.start` после build_plan) оставалась
  // дыра. Теперь уходящий блок ещё виден, когда приходит новый: нахлёст равен
  // outFrames. Обе кривые одной природы — тормозят к своему конечному
  // состоянию, поэтому выход не линейный и не щёлкает.
  //
  // Цена нахлёста: блоки идут ВСТЫК и стоят в одном месте кадра, поэтому всё
  // время нахлёста два текста лежат друг на друге. Чистая перекрёстная
  // прозрачность это не лечит: сумма альф обязана держаться около единицы
  // (иначе кадр моргает), значит в точке пересечения обе кривые не ниже 0.4 —
  // и оба текста читаются. Замерено глазом на кадре 228 эталонного прогона:
  // «когда есть / несколько» поверх «других целей», две плашки разной ширины с
  // двойным краем. Поэтому уходящий блок не просто гаснет, а УХОДИТ: смещается
  // от места приходящего и уменьшается, а его альфа падает быстрее.
  //
  // Показатель падения берётся ОТ ОТНОШЕНИЯ хвоста ко входу, а не как есть.
  // Голое число подобрано под частный случай inFrames == outFrames (24 и
  // 30 fps): точка пересечения кривых опускается с 0.500 до 0.448. Но хвост и
  // вход округляются до кадров по-разному, и на 60 fps выходит 11 против 13 —
  // уходящий блок держится дольше приходящего, пересечение уползает обратно к
  // 0.480, а у пресета без нижней границы входа (bold: 8 против 13) — к 0.541,
  // то есть правило почти перестаёт работать ровно там, где кадров больше
  // всего. Домножение на outFrames/inFrames делает точку пересечения
  // инвариантной к fps и к пресету: 0.448 / 0.451 / 0.455 на тех же трёх парах.
  const rise = interpolate(frame, [startFrame, startFrame + inFrames], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  // Без нахлёста кривая линейна: показатель падения и `easeOut` разводили две
  // альфы, лежащие друг на друге, а разводить больше нечего. Замер эталона —
  // 0.25 / 0.60 / 1.00 за три кадра, то есть практически прямая.
  const appear = leavesEarly ? rise : easeOut(rise);
  const falloff = animNum(a, "block_leave_falloff", 1.35) * (outFrames / inFrames);
  // `outFrames === 0` — блок не уходит вовсе (до конца композиции меньше восьми
  // кадров). Отрезок [x, x] `interpolate` не принимает и роняет ВЕСЬ рендер:
  // у Bold (без паузы между блоками) так падал любой ролик, где последний
  // субтитр кончался у самого конца видео. Проверка на ноль ниже, в
  // `disappear`, до этого места уже не доживала.
  const fall =
    outFrames === 0
      ? 0
      : interpolate(frame, [outStart, outStart + outFrames], [0, 1], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        });
  const disappear =
    outFrames === 0 ? 1 : leavesEarly ? 1 - fall : Math.pow(1 - easeOut(fall), falloff);
  // Уход стиранием (`block_out_sweep`): блок не гаснет целиком и никуда не
  // едет, а стирается слева направо — слова по очереди уходят в расфокус, как
  // в образце «монтаж за 2000». Только у темы с паузой между блоками: при
  // нахлёсте уходящий блок обязан освободить место приходящему, и стоять на
  // нём он не может. Стекло, плашка списка, титр и блок за головой уходят
  // по-старому: у них есть подложка или маска, которые по словам не стереть.
  const sweepShare = Math.max(0, Math.min(0.9, animNum(a, "block_out_sweep", 0)));
  const plainBlock =
    !(preset.panel.enabled && (block as PlanBlock).panel === true) &&
    !(block as PlanBlock).pill &&
    !(block as PlanBlock).title_card &&
    !(block as PlanBlock).behind;
  const sweeps = leavesEarly && sweepShare > 0 && outFrames > 0 && plainBlock;
  const presence = sweeps ? (fall >= 1 ? 0 : appear) : Math.min(appear, disappear);
  if (presence <= 0) return null;
  const wordCount = block.lines.reduce((n, line) => n + line.length, 0);
  /** Насколько стёрто слово с порядковым номером `k` (в порядке чтения). */
  const goneOf = (k: number): number => {
    if (!sweeps) return 0;
    const delay = wordCount > 1 ? (sweepShare * k) / (wordCount - 1) : 0;
    return Math.max(0, Math.min(1, (fall - delay) / (1 - sweepShare)));
  };
  const lineOffsets: number[] = [];
  block.lines.reduce((n, line) => {
    lineOffsets.push(n);
    return n + line.length;
  }, 0);

  const p = preset.panel;
  const shift = motionPx(a, "block_shift_px", Math.round(preset.font.size * 0.28));
  // Уходим ОТ приходящего блока: он встаёт на то же место, поэтому вниз для
  // нижних и центральных, вверх для верхних — то есть к своему краю кадра.
  //
  // Ход — не меньше СОБСТВЕННОЙ высоты блока. Числом из пресета эту задачу не
  // решить: 64 px при межстрочном шаге 127 px и высоте двухстрочного блока
  // 254 px уводят уходящий текст на пол-строки, и его глифы всё равно ложатся
  // на приходящую строку (кадр 228 эталонного прогона: «целей» перечёркнуто
  // буквами «несколько»). Высота приезжает в плане прямоугольником, считана по
  // тем же метрикам шрифта и не зависит ни от кегля, ни от числа строк —
  // поэтому она и есть гарантия, что блоки разошлись. Пресетное число остаётся
  // нижней границей: оно работает там, где прямоугольника нет.
  // Пол по высоте блока — защита от НАЛОЖЕНИЯ, а не элемент стиля: он разводил
  // уходящий и приходящий текст, лежащие в одном месте кадра. Без нахлёста
  // (`block_gap_ms`) разводить нечего, и пол снимается вместе с ним, иначе блок
  // уезжал бы на свою высоту вообще без причины.
  const leave = leavesEarly
    ? motionPx(a, "block_leave_px", Math.round(preset.font.size * 0.73))
    : Math.max(
        motionPx(a, "block_leave_px", Math.round(preset.font.size * 0.73)),
        block.rect ? block.rect.height : 0,
      );
  const leaveDir = block.position === "top" ? -1 : 1;
  const offsetY = (1 - appear) * shift + (sweeps ? 0 : (1 - disappear) * leave * leaveDir);
  const leaveScale = sweeps ? 1 : animNum(a, "block_leave_scale", 0.9);
  // Наезд на входе был константой в компоненте — теперь число темы (С4): у
  // эталона ширина слова с первого же видимого кадра финальная, масштабной
  // анимации нет вовсе.
  const inZoom = animNum(a, "block_in_zoom", 0.035);
  const zoom = (1 - inZoom + appear * inZoom) * (leaveScale + (1 - leaveScale) * disappear);
  // Плашка — не у всех блоков (STYLE_PLAN §1.4): в эталоне её носят два блока
  // из тринадцати, остальные держит одна тень. Стекло (размытие и рамка) идёт
  // только с флагом; заливка может подняться и без него, если правило контраста
  // не взяло порог, — это закон, а не стиль.
  const pill = (block as PlanBlock).pill ?? null;
  const glass = p.enabled && ((block as PlanBlock).panel === true || pill !== null);
  // У плашки стекло затемнено числом темы, и текст на нём белый при любом
  // фоне: правило контраста (Ф9) ей не нужно и подбирать прозрачность по
  // яркости кадра не должно — иначе соседние плашки стопки вышли бы разными.
  // Блоку с цветами сцены (`ink`) правило контраста не нужно: их уже подобрал
  // Python под бумагу, и смесь темы перекрасила бы текст обратно.
  const inked = Boolean((block as PlanBlock).ink);
  const look = lookFor(preset, pill || inked ? null : (block as PlanBlock).bg_luma);
  // Значок стоит в окошке фиксированной ширины СЛЕВА от текста. Окошко — это
  // добавка к левому полю, а сам глиф позиционирован абсолютно: на размер
  // коробки он не влияет вовсе, и Python знает её, не зная ширины глифа.
  const icon = pill && pill.emoji && pill.emoji_box > 0 ? pill : null;
  const iconRoom = icon ? icon.emoji_box + icon.emoji_gap : 0;
  // Значок КАРТОЧКИ — круглое стеклянное окошко слева от панели. Стоит
  // абсолютно, за её левым краем: на коробку панели не влияет (её мерил
  // Python), а место под него освобождает обёртка — она сдвигает панель так,
  // чтобы по центру кадра стояла группа целиком.
  const badge = glass && !pill ? ((block as PlanBlock).icon ?? null) : null;
  const glassFill = {
    backgroundColor: glass ? rgba(p.glass_color, p.glass_opacity) : "transparent",
    backgroundImage: p.enabled
      ? `linear-gradient(${rgba(p.color, look.panelOpacity * (sweeps ? 1 - fall : 1))}, ${rgba(p.color, look.panelOpacity * (sweeps ? 1 - fall : 1))})`
      : undefined,
    backdropFilter: glass && p.blur > 0 ? `blur(${p.blur}px) saturate(1.4)` : undefined,
    WebkitBackdropFilter: glass && p.blur > 0 ? `blur(${p.blur}px) saturate(1.4)` : undefined,
  };
  // Прямоугольник блока посчитан в Python по этим же метрикам: строка в бюджет
  // уложена, и ограничивать ширину здесь незачем. План без прямоугольника
  // (пресет без метрик шрифта) — другое дело: там перенос по символам, ширину
  // строки никто не мерил, и защита от строки во весь кадр только здесь. Одного
  // потолка ширины для этого мало: строка стоит `nowrap`, `overflow` не задан,
  // и текст спокойно вылезает за зажатую панель (замерено: панель 842 px,
  // строка внутри 1186 px). Поэтому на этом пути переносит браузер — см.
  // `whiteSpace` ниже.
  //
  // Бюджет тот же, которым меряет основной путь: `geometry.max_line_width_ratio`
  // от ширины кадра плюс хром панели (`geometry.caption_text_width` вычитает его
  // из бюджета ТЕКСТА, а здесь ограничивается контейнер вместе с паддингами).
  // Раньше здесь стояли 88 % — константа раскладки мимо пресета, из-за которой
  // запасной путь переносил строку по одному бюджету, а Python по другому.
  const chrome = p.enabled ? 2 * (p.padding_x + p.border_width) : 0;
  const maxWidth = block.rect
    ? undefined
    : Math.round(width * preset.geometry.max_line_width_ratio) + chrome;

  return (
    <div
      style={{
        // flex-контейнер: панель растёт под текст, ничего не считаем руками
        display: "inline-flex",
        flexDirection: "column",
        alignItems: preset.caption.align === "left" ? "flex-start" : "center",
        // Просвет между строками. Не бывает отрицательным: CSS такой `gap` не
        // принимает — объявление невалидно и свойство остаётся нулём, — а
        // межстрочие меньше единицы у нас есть (титр, 0.5). Зажимаем явно, тем
        // же нулём его считает `geometry.line_gap`: Python меряет блок этим
        // числом, и разойтись им негде.
        gap: Math.max(0, Math.round(preset.font.size * (preset.caption.line_height - 1))),
        padding: p.enabled ? `${p.padding_y}px ${p.padding_x}px` : 0,
        paddingLeft: icon ? p.padding_x + iconRoom : undefined,
        position: icon || badge ? "relative" : undefined,
        borderRadius: p.enabled ? p.radius : 0,
        // Два разных слоя в одном свойстве: снизу стекло (стиль, только у
        // помеченных блоков), сверху заслонка (закон Ф9, у любого блока, где
        // правило не взяло порог). Обычно ненулевой ровно один из них.
        ...glassFill,
        // Рамку РИСУЕМ всегда, когда тема с панелью, — просто прозрачной там,
        // где стекла нет. Ширина рамки входит в замер `caption_rect` у всех
        // блоков одинаково, и убрать её у части из них значило бы развести
        // Python с браузером на `border_width` пикселей.
        border:
          p.enabled && p.border_width > 0
            ? `${p.border_width}px solid ${rgba(p.border_color, glass ? p.border_opacity : 0)}`
            : undefined,
        opacity: presence,
        transform: `translateY(${offsetY}px) scale(${zoom})`,
        maxWidth,
        willChange: "transform, opacity",
      }}
    >
      {badge ? (
        <span
          style={{
            position: "absolute",
            right: "100%",
            // Рамка панели лежит снаружи её поля, от которого считается `right`.
            marginRight: badge.gap + p.border_width,
            top: "50%",
            width: badge.size,
            height: badge.size,
            transform: "translateY(-50%)",
            boxSizing: "border-box",
            borderRadius: "50%",
            ...glassFill,
            border:
              p.border_width > 0
                ? `${p.border_width}px solid ${rgba(p.border_color, p.border_opacity)}`
                : undefined,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            fontFamily: EMOJI_FONT,
            fontSize: badge.emoji_size,
            fontWeight: 400,
            lineHeight: 1,
            letterSpacing: 0,
            wordSpacing: 0,
            textShadow: "none",
          }}
        >
          {badge.emoji}
        </span>
      ) : null}
      {icon ? (
        <span
          style={{
            position: "absolute",
            left: p.padding_x,
            top: 0,
            bottom: 0,
            width: icon.emoji_box,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            fontFamily: EMOJI_FONT,
            fontSize: icon.emoji_size,
            fontWeight: 400,
            lineHeight: 1,
            letterSpacing: 0,
            wordSpacing: 0,
            // Цветной глиф: тень под ним читается как грязь (как и у эмодзи в слове).
            textShadow: "none",
          }}
        >
          {icon.emoji}
        </span>
      ) : null}
      {block.lines.map((line, li) => (
        <div
          key={li}
          style={{
            // Строка — один инлайновый бокс: слова разделяет настоящий пробел
            // кеглем строки. Перенос уже сделан в Python — но только там, где
            // есть прямоугольник. Без него ширину не мерил никто, и переносить
            // обязан браузер, иначе строка запасного пути уезжает за кадр.
            whiteSpace: block.rect ? "nowrap" : "normal",
            textAlign: preset.caption.align,
          }}
        >
          {line.map((word, wi) => (
            <React.Fragment key={word.word_idx}>
              {wi > 0 ? <span style={gapStyle(line, preset)}>{" "}</span> : null}
              <Word
                word={word}
                preset={preset}
                neutral={look.text}
                gone={goneOf(lineOffsets[li] + wi)}
              />
            </React.Fragment>
          ))}
        </div>
      ))}
    </div>
  );
};

export const Captions: React.FC<{
  blocks: PlanBlock[];
  preset: Preset;
  /** Камера кадра: маска «за головой» обязана ехать вместе с видео. */
  camera?: CameraState;
}> = ({ blocks, preset, camera }) => {
  const frame = useCurrentFrame();
  const { fps, width, height } = useVideoConfig();
  // Безопасная зона у края кадра: пресет может попросить margin 0, но прижатый
  // к краю текст обрезается плеером и интерфейсом ленты. Доля приезжает из
  // пресета — тем же числом её знает `geometry.safe_margin_y`.
  //
  // Считается по пресету БЛОКА, а не темы: у тихого регистра свой отступ от
  // верхнего края (140 px против 380 у плаката), и этим же числом Python
  // посчитал его прямоугольник.
  const marginOf = (ps: Preset) =>
    Math.max(ps.caption.margin, Math.round(height * ps.geometry.safe_area_ratio));
  // Хвост ровно тот же, что у Block: блок живёт на outFrames дольше своего
  // конца и обязан пережить фильтр, иначе нахлёст срежется здесь. Регистр на
  // него не влияет: про вход и уход верхнего блока эталон ничего отдельного не
  // говорит, и числа анимации у регистров общие.
  const tail = blockOutFrames(preset, fps);
  // Маски блоков, уходящих за голову. Хук стоит ДО раннего выхода: он держит
  // рендер, пока маски не загружены, и обязан вызываться на каждом кадре.
  const masks = useBehindMasks(blocks);

  const visible = blocks.filter(
    (b) => frame >= Math.round(b.start * fps) && frame <= Math.round(b.end * fps) + tail,
  );
  if (visible.length === 0) return null;

  const justify = (position: string) =>
    position === "top" ? "flex-start" : position === "center" ? "center" : "flex-end";

  /**
   * Смещение блока, привязанного к голове (М2). Путь приходит ГОТОВЫМ: его
   * считает `src/core/anchor.py` вместе с предохранителями, мёртвой зоной и
   * плавным откатом. Здесь только выборка по кадру — рендерер решений не
   * принимает (§0), и физика привязки не исключение: кадров конечное число,
   * трек известен заранее, значит и путь известен заранее.
   *
   * Индекс зажимается в конец: блок живёт на `tail` кадров дольше своего конца
   * (нахлёст с приходящим), а путь посчитан по самому блоку. Держать последнее
   * смещение во время ухода правильнее, чем возвращать блок в покой: он в этот
   * момент уже уезжает и растворяется, и лишний скачок был бы виден.
   */
  const anchorShift = (block: PlanBlock): [number, number] => {
    const path = block.anchor_path;
    if (!path || path.length === 0) return [0, 0];
    const i = Math.min(path.length - 1, Math.max(0, frame - Math.round(block.start * fps)));
    const point = path[i];
    return [point[0] ?? 0, point[1] ?? 0];
  };

  return (
    <>
      {/* Порядок сохраняем: во время нахлёста уходящий блок лежит под приходящим. */}
      {visible.map((block) => {
        // Пресет РЕГИСТРА этого блока: тема или её тихий верхний регистр.
        // Кегль контейнера здесь не украшение — им рисуется пробел между
        // словами и струт строки, и теми же числами Python мерил строку.
        const ps = registerPreset(preset, block);
        const quiet = quietRegister(preset, block);
        // Тихий блок стоит у ЛЕВОГО края кадра, а не по центру (§1.4.1).
        // Отступ считается той же формулой, что `Quiet.left_x` в Python, — без
        // округления, иначе прямоугольник плана и бокс в кадре разойдутся.
        // Плашка стоит ровно в своём прямоугольнике: место стопки выбрано под
        // лицо, а не под край кадра, и безопасную зону Python уже учёл.
        // Блок за головой стоит там же, где его мерила маска: место — число из
        // плана, а не полоса темы (`matte.measure_blocks`). Титр ставит тема.
        // Блок у говорящего (`seated`, `src/core/seat.py`) — так же: его место
        // посчитано по лицу, и стоит он в своём прямоугольнике, где бы ни была
        // полоса его позиции.
        const spot =
          (block.pill || (block.behind && !block.title_card) || block.seated) && block.rect
            ? block.rect
            : null;
        const left = spot
          ? spot.x
          : quiet && quiet.edge === "left"
            ? width * quiet.edge_ratio
            : null;
        const margin = spot ? spot.y : marginOf(ps);
        // Карточка со значком: панель центрируется в кадре БЕЗ полосы под
        // значок, то есть по центру встаёт группа «значок + панель» — тем же
        // числом Python сдвинул прямоугольник блока.
        const badgeRoom = block.icon && !spot ? block.icon.size + block.icon.gap : 0;
        return (
          <div
            // Ключ — начало блока, а не его номер в ОТФИЛЬТРОВАННОМ списке: номер
            // сдвигается, как только уходящий блок выпадает из фильтра, и React
            // пересоздаёт узел приходящего прямо посреди его появления.
            key={block.start}
            style={{
              position: "absolute",
              inset: 0,
              display: "flex",
              alignItems: spot ? "flex-start" : justify(block.position),
              justifyContent: left === null ? "center" : "flex-start",
              paddingTop: spot || block.position === "top" ? margin : 0,
              paddingBottom: !spot && block.position === "bottom" ? margin : 0,
              paddingLeft: left === null ? badgeRoom : left,
              fontFamily: `"ReelbotCaption", "${ps.font.family}", sans-serif`,
              fontWeight: ps.font.weight,
              fontSize: ps.font.size,
              lineHeight: ps.caption.line_height,
              letterSpacing: `${ps.font.letter_spacing}em`,
              // Пробел между словами — настоящий символ в этом контейнере,
              // поэтому поправку темы к нему несёт `word-spacing`. Слова её
              // наследуют уже в пикселях, как и letter-spacing (measure.mjs
              // объявляет то же самое на `#stage`).
              wordSpacing: `${ps.font.word_spacing ?? 0}em`,
              textAlign: ps.caption.align,
              pointerEvents: "none",
              // Смещение живёт на контейнере, а не на самом блоке: у блока свой
              // transform под появление и уход, и складывать два движения в одну
              // строку значило бы, что правка одного молча ломает другое.
              transform: (([dx, dy]) =>
                dx || dy ? `translate(${dx}px, ${dy}px)` : undefined)(anchorShift(block)),
              willChange: block.anchor_path ? "transform" : undefined,
              // Блок за головой: маска «не человек» на весь кадр. Обёртка и есть
              // кадр, а собственное движение блока идёт под неподвижной маской.
              ...behindStyle(block, frame, masks, camera),
            }}
          >
            <Block block={block} preset={ps} />
          </div>
        );
      })}
    </>
  );
};
