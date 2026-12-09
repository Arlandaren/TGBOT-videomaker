/**
 * Социальный момент (`kind: "social"`): нарисованный кусок интерфейса соцсети,
 * в котором на глазах зрителя нажимается кнопка.
 *
 * Просьба владельца 09.12.2026: «если человек говорит "под постом
 * подписывайтесь", должна произойти анимация, где рисуется пост как в
 * инстаграме или тиктоке со всеми кнопками и происходит анимация лайка —
 * такие моменты нужно везде, но разные». Виджетов семь (`SocialWidget`):
 *
 * - `post` — кадр становится постом. Окно поста (`social.hole`) ПРОЗРАЧНО:
 *   говорящий в нём — живое видео из-под слоя графики, а не стоп-кадр. Всё
 *   вокруг закрыто размытым кадром (`social.backdrop`) с вырезом под окно;
 * - `like` — колонка кнопок у края кадра, как в ленте коротких видео;
 * - `follow`, `comment`, `share`, `save`, `bell` — строка интерфейса.
 *
 * Компонент ничего не решает, как и остальная графика: место, размеры,
 * подписи, кегль и кадр нажатия приезжают из плана (`overlays._Dresser.social`),
 * ход нажатия считает `socialAt` из `motion.mjs`. Здесь только вид. Доли модуля
 * `unit` в раскладке строк — те же, по которым Python посчитал ширину коробки
 * (`social_sizes`): менять их можно только вместе.
 *
 * Чужих логотипов и названий нет намеренно: это жанр интерфейса, не копия
 * приложения. Фильтров и `backdrop-filter` нет — причины те же, что в шапке
 * `Overlays.tsx`.
 */

import React from "react";
import { continueRender, delayRender, useCurrentFrame, useVideoConfig } from "remotion";
import { Picture, assetUrl } from "./Overlays";
import {
  TAP_POP_BY,
  TAP_SQUEEZE,
  frameOf,
  overlayAt,
  smoothstep,
  socialAt,
  type SocialState,
} from "./motion.mjs";
import type { PlanOverlay, PlanSocial } from "./types";

// --------------------------------------------------------------------------- цвет и шрифт

const INK = "#111318";
const SOFT = "#8B919C";
const BAR = "#D5D9E0";
const FIELD = "#EEF0F3";
const WHITE = "#FFFFFF";
const BLUE = "#1D8CF8";
const RED = "#FF3355";
const GREEN = "#1FB86A";
const AMBER = "#FFB020";

const UI_FONT = '"ReelbotUI", "ReelbotCaption", sans-serif';

const rgb = (hex: string): [number, number, number] => [
  parseInt(hex.slice(1, 3), 16),
  parseInt(hex.slice(3, 5), 16),
  parseInt(hex.slice(5, 7), 16),
];

/** Цвет на пути от `a` к `b`: кнопка меняет вид не щелчком, а за несколько кадров. */
const mix = (a: string, b: string, t: number): string => {
  const x = rgb(a);
  const y = rgb(b);
  const k = t >= 1 ? 1 : t > 0 ? t : 0;
  const c = x.map((v, i) => Math.round(v + (y[i] - v) * k));
  return `rgb(${c[0]}, ${c[1]}, ${c[2]})`;
};

const easeOut = (t: number): number => {
  const x = 1 - (t >= 1 ? 1 : t > 0 ? t : 0);
  return 1 - x * x * x;
};

/** Шрифт грузится один раз на адрес, сколько бы виджетов его ни просило. */
const fontJobs = new Map<string, Promise<void>>();

/**
 * Шрифт интерфейса под `delayRender`: кадр не снимается, пока шрифт не готов.
 * Не загрузился — подписи наберёт шрифт темы: виджет украшение, и ронять
 * из-за него рендер нельзя.
 */
const useUiFont = (url: string | null): void => {
  React.useLayoutEffect(() => {
    if (!url) return;
    const handle = delayRender(`шрифт интерфейса: ${url.slice(-60)}`);
    let job = fontJobs.get(url);
    if (!job) {
      const face = new FontFace("ReelbotUI", `url(${url})`, { weight: "700" });
      job = face
        .load()
        .then((ready) => {
          // Тот же приём, что в `DevReel.tsx`: в типах DOM у набора нет `add`.
          (document.fonts as unknown as { add(f: FontFace): void }).add(ready);
        })
        .catch((err) => {
          console.warn(`[visuals] шрифт интерфейса не загрузился: ${url}`, err);
        });
      fontJobs.set(url, job);
    }
    job.finally(() => continueRender(handle));
  }, [url]);
};

// --------------------------------------------------------------------------- значки

/** Контуры значков на поле 24×24. Рисуются обводкой или заливкой. */
const PATHS = {
  heart:
    "M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 " +
    "4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 " +
    "11.54L12 21.35z",
  comment:
    "M12 3.2c-5 0-9 3.5-9 7.9 0 2.4 1.2 4.5 3.1 6l-.9 3.7 4.1-2.1c.9.2 1.8.3 2.7.3 " +
    "5 0 9-3.5 9-7.9s-4-7.9-9-7.9z",
  plane: "M21.6 2.6 2.7 9.7l7 2.9 2.9 7 9-17z",
  bookmark: "M6.2 3h11.6v18.2L12 16.6l-5.8 4.6V3z",
  bell: "M12 2.8a6 6 0 0 0-6 6v4.1l-1.9 3.3v1.3h15.8v-1.3L18 12.9V8.8a6 6 0 0 0-6-6z",
  clapper: "M9.8 19.6a2.3 2.3 0 0 0 4.4 0",
  check: "M4.5 12.6l5 5L19.5 7",
  up: "M12 19.5V5M5.8 11.2 12 5l6.2 6.2",
  plus: "M12 5.5v13M5.5 12h13",
} as const;

type IconName = keyof typeof PATHS;

/**
 * Значок. `filled` — заливкой, иначе обводкой. `shadow` — тёмная копия под
 * значком со сдвигом вниз: белому значку на видео без неё не на чем читаться,
 * а фильтр `drop-shadow` на каждом кадре дорог.
 */
const Icon: React.FC<{
  name: IconName;
  size: number;
  color: string;
  filled?: boolean;
  weight?: number;
  shadow?: boolean;
  extra?: IconName;
}> = ({ name, size, color, filled = false, weight = 2, shadow = false, extra }) => {
  const draw = (ink: string, key: string, dy: number, alpha: number): React.ReactNode => (
    <svg
      key={key}
      viewBox="0 0 24 24"
      width={size}
      height={size}
      style={{ position: "absolute", left: 0, top: dy, display: "block", opacity: alpha }}
    >
      <path
        d={PATHS[name]}
        fill={filled ? ink : "none"}
        stroke={ink}
        strokeWidth={filled ? weight * 0.5 : weight}
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      {extra ? (
        <path
          d={PATHS[extra]}
          fill="none"
          stroke={ink}
          strokeWidth={weight}
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      ) : null}
    </svg>
  );
  return (
    <div style={{ position: "relative", width: size, height: size, flex: "none" }}>
      {shadow ? draw("#000000", "shadow", size * 0.05, 0.32) : null}
      {draw(color, "ink", 0, 1)}
    </div>
  );
};

/** Силуэт в кружке аватара — пока снимок лица не загрузился или его нет. */
const Silhouette: React.FC = () => (
  <svg
    viewBox="0 0 24 24"
    width="100%"
    height="100%"
    style={{ position: "absolute", inset: 0, display: "block" }}
  >
    <circle cx="12" cy="9.4" r="4.2" fill="rgba(255, 255, 255, 0.92)" />
    <path d="M3.6 24c0-5.2 3.8-8.6 8.4-8.6s8.4 3.4 8.4 8.6z" fill="rgba(255, 255, 255, 0.92)" />
  </svg>
);

/** Аватар: снимок лица говорящего в кружке. `ring` — цветное кольцо, как у истории. */
const Avatar: React.FC<{ src: string | null; size: number; ring?: boolean; edge?: boolean }> = ({
  src,
  size,
  ring = false,
  edge = false,
}) => (
  <div
    style={{
      width: size,
      height: size,
      flex: "none",
      boxSizing: "border-box",
      borderRadius: "50%",
      padding: ring ? size * 0.06 : 0,
      background: ring
        ? "conic-gradient(from 210deg, #FFB03A, #FF3D71, #B43CFF, #FFB03A)"
        : "transparent",
    }}
  >
    <div
      style={{
        position: "relative",
        width: "100%",
        height: "100%",
        boxSizing: "border-box",
        borderRadius: "50%",
        overflow: "hidden",
        border: ring || edge ? `${(size * 0.04).toFixed(1)}px solid ${WHITE}` : "none",
        background: "linear-gradient(#C9CED7, #969EAB)",
      }}
    >
      <Silhouette />
      {src ? <Picture src={src} fit="cover" /> : null}
    </div>
  </div>
);

/**
 * Палец на кнопке: полупрозрачное пятно, пока он прижат, и круг, расходящийся
 * от точки нажатия. Стоит в центре своего родителя.
 */
const Touch: React.FC<{ state: SocialState; size: number; color: string }> = ({
  state,
  size,
  color,
}) => {
  const spread = size * (0.5 + 1.3 * easeOut(state.ripple));
  const live = state.since > -1 && state.ripple < 1;
  return (
    <>
      <div
        style={{
          position: "absolute",
          left: "50%",
          top: "50%",
          width: size * 0.7,
          height: size * 0.7,
          marginLeft: -size * 0.35,
          marginTop: -size * 0.35,
          borderRadius: "50%",
          backgroundColor: color,
          opacity: 0.3 * state.press,
          pointerEvents: "none",
        }}
      />
      {live ? (
        <div
          style={{
            position: "absolute",
            left: "50%",
            top: "50%",
            width: spread,
            height: spread,
            marginLeft: -spread / 2,
            marginTop: -spread / 2,
            boxSizing: "border-box",
            borderRadius: "50%",
            border: `${Math.max(2, size * 0.05).toFixed(1)}px solid ${color}`,
            opacity: 0.55 * (1 - state.ripple),
            pointerEvents: "none",
          }}
        />
      ) : null}
    </>
  );
};

/** Сердечки, разлетающиеся от нажатого сердца. Стоят в центре своего родителя. */
const Burst: React.FC<{ state: SocialState; reach: number; size: number; up?: boolean }> = ({
  state,
  reach,
  size,
  up = false,
}) => {
  if (!(state.burst > 0 && state.burst < 1)) return null;
  // Веер: вверх — узкий, как у сердечек в ленте; вокруг — на все стороны.
  const angles = up ? [-52, -24, 0, 26, 50] : [-150, -98, -40, 18, 76, 142];
  const out = easeOut(state.burst);
  return (
    <>
      {angles.map((deg, i) => {
        const far = reach * (0.7 + 0.3 * ((i * 7) % 5) / 4) * out;
        const a = ((deg - 90) * Math.PI) / 180;
        const side = size * (0.7 + 0.3 * ((i * 3) % 4) / 3);
        return (
          <div
            key={i}
            style={{
              position: "absolute",
              left: "50%",
              top: "50%",
              marginLeft: -side / 2,
              marginTop: -side / 2,
              opacity: 1 - smoothstep((state.burst - 0.35) / 0.65),
              transform:
                `translate(${(Math.cos(a) * far).toFixed(2)}px, ` +
                `${(Math.sin(a) * far).toFixed(2)}px) scale(${(0.5 + 0.5 * out).toFixed(3)})`,
              pointerEvents: "none",
            }}
          >
            <Icon name="heart" size={side} color={RED} filled />
          </div>
        );
      })}
    </>
  );
};

/** Полоска вместо строки текста: имя, подпись — как в заготовке интерфейса. */
const Bar: React.FC<{ width: number; height: number; color: string }> = ({
  width,
  height,
  color,
}) => (
  <div style={{ width, height, borderRadius: height / 2, backgroundColor: color, flex: "none" }} />
);

const labelStyle = (social: PlanSocial, color: string): React.CSSProperties => ({
  fontFamily: UI_FONT,
  fontWeight: 700,
  fontSize: social.font_size,
  lineHeight: 1,
  letterSpacing: 0,
  whiteSpace: "nowrap",
  color,
});

/** Тень строки интерфейса — от её высоты, как у плашки. */
const pillShadow = (h: number): string =>
  [
    `0 ${(h * 0.16).toFixed(1)}px ${(h * 0.4).toFixed(1)}px rgba(0, 0, 0, 0.30)`,
    `0 ${(h * 0.03).toFixed(1)}px ${(h * 0.08).toFixed(1)}px rgba(0, 0, 0, 0.22)`,
  ].join(", ");

/** Белая капсула во всю коробку элемента: в ней лежит строка интерфейса. */
const Pill: React.FC<{ unit: number; children: React.ReactNode }> = ({ unit, children }) => (
  <div
    style={{
      position: "absolute",
      inset: 0,
      boxSizing: "border-box",
      display: "flex",
      alignItems: "center",
      borderRadius: unit / 2,
      backgroundColor: WHITE,
      boxShadow: pillShadow(unit),
    }}
  >
    {children}
  </div>
);

/**
 * Смена подписи: старая гаснет за первую половину, новая проявляется за
 * вторую. Обычный кроссфейд на середине показывал бы две надписи друг на друге.
 */
const leaving = (done: number): number => 1 - smoothstep(done * 2);
const arriving = (done: number): number => smoothstep(done * 2 - 1);

/** Масштаб кнопки под пальцем: сжимается к нажатию и чуть подпрыгивает после. */
const pressed = (state: SocialState, bounce = 0.06): string =>
  `scale(${(1 - TAP_SQUEEZE * state.press + bounce * state.pop).toFixed(4)})`;

// --------------------------------------------------------------------------- строки

type RowProps = { social: PlanSocial; state: SocialState; avatar: string | null };

/** «Подписаться» → «Вы подписаны»: строка профиля с кнопкой. */
const Follow: React.FC<RowProps> = ({ social, state, avatar }) => {
  const u = social.unit;
  const h = u * 0.64;
  return (
    <Pill unit={u}>
      <div style={{ width: u * 0.16, flex: "none" }} />
      <Avatar src={avatar} size={u * 0.74} />
      <div style={{ width: u * 0.18, flex: "none" }} />
      <div style={{ flex: "1 1 0", minWidth: 0, display: "flex", flexDirection: "column" }}>
        <Bar width={u * 1.06} height={u * 0.15} color={INK} />
        <div style={{ height: u * 0.12 }} />
        <Bar width={u * 0.7} height={u * 0.11} color={BAR} />
      </div>
      <div style={{ width: u * 0.18, flex: "none" }} />
      <div
        style={{
          position: "relative",
          width: social.button,
          height: h,
          flex: "none",
          borderRadius: h * 0.34,
          backgroundColor: mix(BLUE, FIELD, state.done),
          transform: pressed(state),
        }}
      >
        <div
          style={{
            position: "absolute",
            inset: 0,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            opacity: leaving(state.done),
            ...labelStyle(social, WHITE),
          }}
        >
          {social.label}
        </div>
        <div
          style={{
            position: "absolute",
            inset: 0,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            gap: social.font_size * 0.25,
            opacity: arriving(state.done),
            ...labelStyle(social, INK),
          }}
        >
          <span>{social.done}</span>
          <Icon name="check" size={social.font_size * 0.95} color={GREEN} weight={3} />
        </div>
        <Touch state={state} size={h} color={INK} />
      </div>
      <div style={{ width: u * 0.16, flex: "none" }} />
    </Pill>
  );
};

/** Поле комментария: текст печатается, кнопка отправки нажимается. */
const Comment: React.FC<RowProps> = ({ social, state, avatar }) => {
  const u = social.unit;
  const chars = Array.from(social.text ?? "");
  const shown = chars.slice(0, Math.round(state.typed * chars.length)).join("");
  const d = u * 0.68;
  return (
    <Pill unit={u}>
      <div style={{ width: u * 0.16, flex: "none" }} />
      <Avatar src={avatar} size={u * 0.74} />
      <div style={{ width: u * 0.2, flex: "none" }} />
      <div
        style={{
          width: social.field,
          flex: "none",
          display: "flex",
          alignItems: "center",
          overflow: "hidden",
          ...labelStyle(social, INK),
        }}
      >
        <span>{shown}</span>
        <div
          style={{
            width: Math.max(2, social.font_size * 0.07),
            height: social.font_size * 1.1,
            marginLeft: social.font_size * 0.08,
            borderRadius: social.font_size * 0.04,
            backgroundColor: BLUE,
            opacity: state.caret ? 1 : 0,
            flex: "none",
          }}
        />
      </div>
      <div style={{ width: u * 0.16, flex: "none" }} />
      <div
        style={{
          position: "relative",
          width: d,
          height: d,
          flex: "none",
          borderRadius: "50%",
          backgroundColor: mix(BLUE, GREEN, state.done),
          transform: pressed(state, 0.12),
        }}
      >
        <div
          style={{
            position: "absolute",
            inset: d * 0.22,
            opacity: 1 - state.done,
            transform: `translateY(${(-d * 0.5 * state.done).toFixed(2)}px)`,
          }}
        >
          <Icon name="up" size={d * 0.56} color={WHITE} weight={2.6} />
        </div>
        <div style={{ position: "absolute", inset: d * 0.22, opacity: state.done }}>
          <Icon name="check" size={d * 0.56} color={WHITE} weight={3} />
        </div>
        <Touch state={state} size={d} color={INK} />
      </div>
      <div style={{ width: u * 0.16, flex: "none" }} />
    </Pill>
  );
};

/** «Поделиться», «Сохранить», «Уведомления»: значок в кружке и подпись. */
const Action: React.FC<RowProps> = ({ social, state }) => {
  const u = social.unit;
  const d = u * 0.68;
  const side = d * 0.56;
  const tone = social.widget === "share" ? BLUE : social.widget === "save" ? INK : AMBER;
  const ink = mix(INK, WHITE, state.done);
  let icon: React.ReactNode;
  if (social.widget === "share") {
    // Самолётик улетает вверх-вправо, на его месте остаётся галочка.
    const gone = smoothstep(state.fly / 0.8);
    icon = (
      <>
        <div
          style={{
            position: "absolute",
            inset: (d - side) / 2,
            opacity: 1 - gone,
            transform:
              `translate(${(d * 0.9 * easeOut(state.fly)).toFixed(2)}px, ` +
              `${(-d * 0.9 * easeOut(state.fly)).toFixed(2)}px)`,
          }}
        >
          <Icon name="plane" size={side} color={ink} filled />
        </div>
        <div
          style={{
            position: "absolute",
            inset: (d - side) / 2,
            opacity: smoothstep((state.fly - 0.5) / 0.5),
          }}
        >
          <Icon name="check" size={side} color={WHITE} weight={3} />
        </div>
      </>
    );
  } else if (social.widget === "save") {
    icon = (
      <div style={{ position: "absolute", inset: (d - side) / 2 }}>
        <Icon name="bookmark" size={side} color={ink} filled={state.done > 0.5} weight={2.2} />
      </div>
    );
  } else {
    // Колокольчик качается вокруг ушка и получает красную точку.
    icon = (
      <>
        <div
          style={{
            position: "absolute",
            inset: (d - side) / 2,
            transformOrigin: "50% 8%",
            transform: `rotate(${(24 * state.ring).toFixed(2)}deg)`,
          }}
        >
          <Icon name="bell" extra="clapper" size={side} color={ink} filled weight={2} />
        </div>
        <div
          style={{
            position: "absolute",
            right: d * 0.08,
            top: d * 0.06,
            width: d * 0.3,
            height: d * 0.3,
            boxSizing: "border-box",
            borderRadius: "50%",
            border: `${(d * 0.045).toFixed(1)}px solid ${WHITE}`,
            backgroundColor: RED,
            transform: `scale(${(state.done * (1 + 0.5 * state.pop)).toFixed(3)})`,
          }}
        />
      </>
    );
  }
  return (
    <Pill unit={u}>
      <div style={{ width: u * 0.17, flex: "none" }} />
      <div
        style={{
          position: "relative",
          width: d,
          height: d,
          flex: "none",
          borderRadius: "50%",
          backgroundColor: mix(FIELD, tone, state.done),
          transform: pressed(state, 0.14),
        }}
      >
        {icon}
        <Touch state={state} size={d} color={INK} />
      </div>
      <div style={{ width: u * 0.2, flex: "none" }} />
      <div style={{ position: "relative", width: social.field, height: u, flex: "none" }}>
        <div
          style={{
            position: "absolute",
            inset: 0,
            display: "flex",
            alignItems: "center",
            opacity: leaving(state.done),
            ...labelStyle(social, INK),
          }}
        >
          {social.label}
        </div>
        <div
          style={{
            position: "absolute",
            inset: 0,
            display: "flex",
            alignItems: "center",
            opacity: arriving(state.done),
            ...labelStyle(social, INK),
          }}
        >
          {social.done}
        </div>
      </div>
    </Pill>
  );
};

// --------------------------------------------------------------------------- колонка кнопок

/**
 * Колонка кнопок у края кадра: аватар с плюсом, сердце, комментарий,
 * «поделиться». Подложки нет — белые значки лежат прямо на видео, как в ленте.
 * Нажимается сердце: краснеет, подпрыгивает, от него вверх летят сердечки.
 */
const Rail: React.FC<{
  overlay: PlanOverlay;
  social: PlanSocial;
  state: SocialState;
  avatar: string | null;
}> = ({ overlay, social, state, avatar }) => {
  const d = social.unit;
  const gap = Math.max(0, (overlay.rect.height - 4 * d) / 3);
  const side = d * 0.84;
  const cell: React.CSSProperties = {
    position: "relative",
    width: d,
    height: d,
    display: "flex",
    alignItems: "center",
    justifyContent: "center",
  };
  return (
    <div style={{ position: "absolute", inset: 0, display: "flex", flexDirection: "column", gap }}>
      <div style={cell}>
        <Avatar src={avatar} size={d} edge />
        <div
          style={{
            position: "absolute",
            left: "50%",
            bottom: -d * 0.14,
            width: d * 0.38,
            height: d * 0.38,
            marginLeft: -d * 0.19,
            borderRadius: "50%",
            backgroundColor: RED,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
          }}
        >
          <Icon name="plus" size={d * 0.28} color={WHITE} weight={3.4} />
        </div>
      </div>
      <div style={cell}>
        <Burst state={state} reach={d * 1.9} size={d * 0.42} up />
        <div
          style={{
            transform: `scale(${(1 - TAP_SQUEEZE * 2 * state.press + TAP_POP_BY * state.pop).toFixed(4)})`,
          }}
        >
          <Icon name="heart" size={side} color={mix(WHITE, RED, state.done)} filled shadow />
        </div>
        <Touch state={state} size={d} color={WHITE} />
      </div>
      <div style={cell}>
        <Icon name="comment" size={side} color={WHITE} filled shadow />
      </div>
      <div style={cell}>
        <Icon name="plane" size={side * 0.92} color={WHITE} filled shadow />
      </div>
    </div>
  );
};

// --------------------------------------------------------------------------- пост

/**
 * Пост вокруг говорящего. Слои снизу вверх: размытый кадр с вырезом под окно,
 * тень карточки, шапка, подвал, большое сердце и круг нажатия в окне.
 *
 * Окно стоит неподвижно всю жизнь поста: под ним живое видео, и любое движение
 * окна поехало бы по лицу. Двигаются шапка и подвал — они съезжаются к окну.
 */
const Post: React.FC<{
  overlay: PlanOverlay;
  social: PlanSocial;
  state: SocialState;
  prefix: string;
  avatar: string | null;
}> = ({ overlay, social, state, prefix, avatar }) => {
  const { width: W, height: H } = useVideoConfig();
  const { rect } = overlay;
  const hole = social.hole ?? rect;
  const head = social.head ?? 0;
  const foot = social.foot ?? 0;
  const fade = Math.min(smoothstep(state.t), smoothstep(state.q));
  const come = 1 - easeOut(state.t);
  const leave = (1 - state.q) * (1 - state.q);
  const shift = come + 0.6 * leave;
  const corner = rect.width * 0.05;
  const [bare, setBare] = React.useState(!social.backdrop);

  // Вырез под окно: внешний контур по кадру, внутренний — по окну (`evenodd`).
  const cut =
    `polygon(evenodd, 0px 0px, ${W}px 0px, ${W}px ${H}px, 0px ${H}px, 0px 0px, ` +
    `${hole.x}px ${hole.y}px, ${hole.x + hole.width}px ${hole.y}px, ` +
    `${hole.x + hole.width}px ${hole.y + hole.height}px, ` +
    `${hole.x}px ${hole.y + hole.height}px, ${hole.x}px ${hole.y}px)`;

  // Большое сердце двойного нажатия: выскакивает, стоит, уплывает вверх.
  const big = rect.width * 0.34;
  const h = state.heart;
  const rise = smoothstep((h - 0.55) / 0.45);
  const grow =
    h < 0.16 ? 0.3 + 0.86 * easeOut(h / 0.16) : h < 0.27 ? 1.16 - 0.16 * ((h - 0.16) / 0.11) : 1;
  const icon = social.icon ?? foot * 0.3;
  const lines = social.lines ?? 2;
  const icons = icon * 0.5;

  return (
    <>
      <div style={{ position: "absolute", inset: 0, clipPath: cut, opacity: fade }}>
        <div
          style={{
            position: "absolute",
            inset: 0,
            backgroundColor: bare ? "rgba(8, 10, 14, 0.74)" : "#0B0D12",
          }}
        />
        {social.backdrop && !bare ? (
          <Picture
            src={assetUrl(prefix, social.backdrop)}
            fit="cover"
            onFail={() => setBare(true)}
          />
        ) : null}
      </div>

      {/* Тень карточки: `box-shadow` внутрь коробки не рисуется, окно остаётся чистым. */}
      <div
        style={{
          position: "absolute",
          left: rect.x,
          top: rect.y,
          width: rect.width,
          height: rect.height,
          borderRadius: corner,
          boxShadow: `0 ${(rect.width * 0.04).toFixed(1)}px ${(rect.width * 0.12).toFixed(1)}px rgba(0, 0, 0, 0.5)`,
          opacity: fade * (1 - shift),
        }}
      />

      <div
        style={{
          position: "absolute",
          left: rect.x,
          top: rect.y,
          width: rect.width,
          height: head,
          boxSizing: "border-box",
          padding: `0 ${(head * 0.2).toFixed(1)}px`,
          display: "flex",
          alignItems: "center",
          borderRadius: `${corner}px ${corner}px 0 0`,
          backgroundColor: WHITE,
          opacity: fade,
          transform: `translateY(${(-head * 0.4 * shift).toFixed(2)}px)`,
        }}
      >
        <Avatar src={avatar} size={head * 0.66} ring />
        <div style={{ width: head * 0.16, flex: "none" }} />
        <div style={{ flex: "1 1 0", minWidth: 0, display: "flex", flexDirection: "column" }}>
          <Bar width={rect.width * 0.3} height={head * 0.12} color={INK} />
          <div style={{ height: head * 0.1 }} />
          <Bar width={rect.width * 0.19} height={head * 0.09} color={BAR} />
        </div>
        <div style={{ display: "flex", gap: head * 0.06 }}>
          {[0, 1, 2].map((i) => (
            <div
              key={i}
              style={{
                width: head * 0.075,
                height: head * 0.075,
                borderRadius: "50%",
                backgroundColor: INK,
              }}
            />
          ))}
        </div>
      </div>

      <div
        style={{
          position: "absolute",
          left: rect.x,
          top: hole.y + hole.height,
          width: rect.width,
          height: foot,
          boxSizing: "border-box",
          padding:
            `${(lines > 0 ? foot * 0.14 : (foot - icon) / 2).toFixed(1)}px ` +
            `${(icon * 0.42).toFixed(1)}px 0`,
          borderRadius: `0 0 ${corner}px ${corner}px`,
          backgroundColor: WHITE,
          opacity: fade,
          transform: `translateY(${(foot * 0.3 * shift).toFixed(2)}px)`,
        }}
      >
        <div style={{ display: "flex", alignItems: "center", height: icon }}>
          <div style={{ position: "relative", width: icon, height: icon, flex: "none" }}>
            <Burst state={state} reach={icon * 1.5} size={icon * 0.4} />
            <div
              style={{
                transform: `scale(${(1 - TAP_SQUEEZE * state.press + TAP_POP_BY * state.pop).toFixed(4)})`,
              }}
            >
              <Icon
                name="heart"
                size={icon}
                color={mix(INK, RED, state.done)}
                filled={state.done > 0.5}
                weight={2}
              />
            </div>
          </div>
          <div style={{ width: icons, flex: "none" }} />
          <Icon name="comment" size={icon} color={INK} weight={2} />
          <div style={{ width: icons, flex: "none" }} />
          <Icon name="plane" size={icon * 0.94} color={INK} weight={2} />
          <div style={{ flex: "1 1 0" }} />
          <Icon name="bookmark" size={icon} color={INK} weight={2} />
        </div>
        {lines > 0 ? (
          <>
            <div style={{ height: foot * 0.11 }} />
            <Bar width={rect.width * 0.34} height={foot * 0.075} color={INK} />
            <div style={{ height: foot * 0.075 }} />
            <Bar width={rect.width * 0.62} height={foot * 0.06} color={BAR} />
          </>
        ) : null}
      </div>

      <div
        style={{
          position: "absolute",
          left: hole.x,
          top: hole.y,
          width: hole.width,
          height: hole.height,
          opacity: fade,
        }}
      >
        <Touch state={state} size={rect.width * 0.2} color={WHITE} />
        {state.since > 0 && h < 1 ? (
          <div
            style={{
              position: "absolute",
              left: "50%",
              top: "50%",
              marginLeft: -big / 2,
              marginTop: -big / 2,
              opacity: 1 - rise,
              transform:
                `translateY(${(-rect.width * 0.22 * rise).toFixed(2)}px) ` +
                // Лёгкий наклон: ровно стоящее сердце выглядит значком, а не жестом.
                `rotate(-9deg) scale(${(grow * (1 - 0.12 * rise)).toFixed(4)})`,
            }}
          >
            <Icon name="heart" size={big} color={WHITE} filled shadow />
          </div>
        ) : null}
      </div>
    </>
  );
};

// --------------------------------------------------------------------------- вход

/**
 * Социальный момент на кадре. Строки и колонка входят и уходят тем же
 * движением, что любой элемент (`overlayAt`); пост стоит на месте и собирается
 * вокруг говорящего сам.
 */
export const Social: React.FC<{ overlay: PlanOverlay; prefix: string }> = ({
  overlay,
  prefix,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const social = overlay.social ?? null;
  // Хук стоит до раннего выхода: шрифт грузится, пока виджета ещё нет в кадре.
  useUiFont(social?.font ? assetUrl(prefix, social.font) : null);
  if (!social) return null;
  if (!(frame > frameOf(overlay.start, fps) && frame < frameOf(overlay.end, fps))) return null;

  const state = socialAt(overlay, frame, fps);
  const avatar = social.avatar ? assetUrl(prefix, social.avatar) : null;
  if (social.widget === "post") {
    return (
      <Post overlay={overlay} social={social} state={state} prefix={prefix} avatar={avatar} />
    );
  }

  const at = overlayAt(overlay, frame, fps);
  if (!at.visible) return null;
  const { rect } = overlay;
  const body =
    social.widget === "like" ? (
      <Rail overlay={overlay} social={social} state={state} avatar={avatar} />
    ) : social.widget === "follow" ? (
      <Follow social={social} state={state} avatar={avatar} />
    ) : social.widget === "comment" ? (
      <Comment social={social} state={state} avatar={avatar} />
    ) : (
      <Action social={social} state={state} avatar={avatar} />
    );
  return (
    <div
      style={{
        position: "absolute",
        left: rect.x,
        top: rect.y,
        width: rect.width,
        height: rect.height,
        opacity: at.opacity,
        transform:
          `translate(${at.dx.toFixed(2)}px, ${at.dy.toFixed(2)}px) ` +
          `rotate(${at.rotate.toFixed(3)}deg) scale(${at.scale.toFixed(4)})`,
        willChange: "transform, opacity",
      }}
    >
      {body}
    </div>
  );
};
