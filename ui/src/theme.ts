import type { ActiveTheme } from "./types";

export const SYSTEM_QUERY = "(prefers-color-scheme: dark)";
const STYLE_ID = "lm-theme-plugin-css";
/** Server-rendered first-paint sheet (see `server/app.inject_boot_theme`). */
const BOOT_STYLE_ID = "lm-boot-theme";

/** 外观工作台偏好（V3.1 Wave 10）。全部可选 → 老调用点原样可用。 */
export interface ThemePrefs {
  contrast?: "default" | "high";
  fontFamily?: "system" | "segoe" | "yahei" | "inter" | "mono";
  fontSize?: number;
  /** 只认 `--lm-bg` / `--lm-fg` / `--lm-accent`，其余键在后端已被拒绝。 */
  overrides?: Record<string, string>;
}

export function systemPrefersDark(): boolean {
  return window.matchMedia(SYSTEM_QUERY).matches;
}

/**
 * 只有 `system_auto` 的主题才允许跟着系统走。
 *
 * V4.0.1（Wave 28）修的线上故障：在深色 Windows 上显式选「Win11 浅色」
 * （`base: "light"` + `system_auto: false`）之后，界面**仍然**是深色——因为旧实现
 * 一看到 `prefersDark` 就翻面，完全无视用户显式选了浅色。跟随系统是一种**选择**，
 * 不是一条无法关闭的全局规则。
 */
function followsSystem(theme: ActiveTheme, prefersDark: boolean): boolean {
  return Boolean(theme.system_auto) && prefersDark;
}

/** Token map actually in force: a light base may carry a dark companion. */
export function resolveTokens(theme: ActiveTheme, prefersDark: boolean): Record<string, string> {
  if (theme.tokens_dark && (theme.base === "dark" || followsSystem(theme, prefersDark))) {
    return { ...theme.tokens, ...theme.tokens_dark };
  }
  return theme.tokens;
}

export function resolveBase(theme: ActiveTheme, prefersDark: boolean): "light" | "dark" {
  return theme.base === "dark" || followsSystem(theme, prefersDark) ? "dark" : "light";
}

/* ------------------------------------------------------- colour maths ---- */
/* 零依赖、零联网：一个 3 色覆盖要在本地长成 13 个协调的令牌，只能自己算。
   混色用 sRGB 线性插值，明暗判定用 WCAG 相对亮度（人眼感知权重）。 */

type RGB = [number, number, number];

const HEX6 = /^#?([0-9a-f]{6})$/i;
const HEX3 = /^#?([0-9a-f]{3})$/i;

export function parseHex(value: string | undefined | null): RGB | null {
  const text = String(value ?? "").trim();
  const six = HEX6.exec(text);
  if (six) {
    const body = six[1];
    return [
      parseInt(body.slice(0, 2), 16),
      parseInt(body.slice(2, 4), 16),
      parseInt(body.slice(4, 6), 16),
    ];
  }
  const three = HEX3.exec(text);
  if (three) {
    const body = three[1];
    return [
      parseInt(body[0] + body[0], 16),
      parseInt(body[1] + body[1], 16),
      parseInt(body[2] + body[2], 16),
    ];
  }
  return null;
}

const clamp = (n: number) => Math.max(0, Math.min(255, Math.round(n)));

export function toHex(rgb: RGB): string {
  return `#${rgb.map((part) => clamp(part).toString(16).padStart(2, "0")).join("")}`;
}

/** `a` 与 `b` 按 `weight`（0..1）混合，1 表示完全取 `b`。 */
export function mixHex(a: RGB, b: RGB, weight: number): RGB {
  const t = Math.max(0, Math.min(1, weight));
  return [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t];
}

const WHITE: RGB = [255, 255, 255];
const BLACK: RGB = [0, 0, 0];

/** WCAG 2.1 相对亮度。 */
export function relativeLuminance(rgb: RGB): number {
  const channel = (value: number) => {
    const v = clamp(value) / 255;
    return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
  };
  return 0.2126 * channel(rgb[0]) + 0.7152 * channel(rgb[1]) + 0.0722 * channel(rgb[2]);
}

export function contrastRatio(a: RGB, b: RGB): number {
  const la = relativeLuminance(a);
  const lb = relativeLuminance(b);
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05);
}

/** 按亮度判明暗：0.35 是"深色底"与"浅色底"之间的稳妥分界。 */
export function isDark(rgb: RGB): boolean {
  return relativeLuminance(rgb) < 0.35;
}

function rgba(rgb: RGB, alpha: number): string {
  return `rgba(${clamp(rgb[0])}, ${clamp(rgb[1])}, ${clamp(rgb[2])}, ${alpha})`;
}

/** 前景色在给定底色上最清楚的那一个（`#0b0d10` 或 `#ffffff`）。 */
function readableOn(rgb: RGB): string {
  const dark: RGB = [11, 13, 16];
  return contrastRatio(rgb, WHITE) >= contrastRatio(rgb, dark) ? "#ffffff" : "#0b0d10";
}

/** WCAG AA 正文线：低于它的前景/背景组合一律重派生，不问用户是否愿意。 */
export const MIN_READABLE_CONTRAST = 4.5;

/* ------------------------------------------------------- font stacks ---- */

export const FONT_STACKS: Record<string, string> = {
  system: "\"Segoe UI Variable Text\", \"Segoe UI\", \"Microsoft YaHei UI\", "
    + "\"PingFang SC\", system-ui, -apple-system, sans-serif",
  segoe: "\"Segoe UI\", \"Segoe UI Variable Text\", \"Microsoft YaHei UI\", "
    + "system-ui, sans-serif",
  yahei: "\"Microsoft YaHei UI\", \"Microsoft YaHei\", \"PingFang SC\", "
    + "\"Segoe UI\", system-ui, sans-serif",
  inter: "\"Inter\", \"Segoe UI Variable Text\", \"Segoe UI\", "
    + "\"Microsoft YaHei UI\", system-ui, sans-serif",
  mono: "\"Cascadia Mono\", Consolas, \"Sarasa Mono SC\", ui-monospace, monospace",
};

export const FONT_SIZE_MIN = 12;
export const FONT_SIZE_MAX = 16;

/* --------------------------------------------------------- derivation --- */

/**
 * 把一个 3 色覆盖铺成整套 13 个令牌。
 *
 * 规则（与后端 `UI_THEME_OVERRIDE_KEYS` 的白名单一一对应）：
 *  - 只给背景色 → 卡片比底色略亮（深色底）或接近纯白（浅色底），
 *    次级层再暗/亮一档，终端底色与背景同族；
 *  - 只给前景色 → 弱化文字、边框、终端文字都从它派生，保证同一色相；
 *  - 只给强调色 → 在其上自动选黑/白作为按钮文字，终端光标跟随强调色。
 *
 * 这样用户永远不可能配出"深底配深字"或"强调色上白字看不清"。
 */
export function deriveTokens(
  tokens: Record<string, string>,
  overrides: Record<string, string>,
  fallbackBase: "light" | "dark" = "light",
): { tokens: Record<string, string>; base: "light" | "dark" | null } {
  const next: Record<string, string> = { ...tokens };
  let base: "light" | "dark" | null = null;

  const bg = parseHex(overrides["--lm-bg"]);
  if (bg) {
    const dark = isDark(bg);
    base = dark ? "dark" : "light";
    next["--lm-bg"] = toHex(bg);
    if (dark) {
      next["--lm-bg-layer"] = rgba(bg, 0.74);
      next["--lm-bg-card"] = rgba(mixHex(bg, WHITE, 0.1), 0.9);
      next["--lm-bg-subtle"] = toHex(mixHex(bg, WHITE, 0.07));
      next["--lm-terminal-bg"] = toHex(mixHex(bg, BLACK, 0.18));
    } else {
      next["--lm-bg-layer"] = rgba(bg, 0.8);
      next["--lm-bg-card"] = rgba(mixHex(bg, WHITE, 0.88), 0.94);
      next["--lm-bg-subtle"] = toHex(mixHex(bg, BLACK, 0.05));
      next["--lm-terminal-bg"] = toHex(mixHex(bg, WHITE, 0.45));
    }
  }

  const fg = parseHex(overrides["--lm-fg"]);
  if (fg) {
    const onDark = bg ? isDark(bg) : fallbackBase === "dark";
    next["--lm-fg"] = toHex(fg);
    next["--lm-fg-muted"] = toHex(mixHex(fg, bg ?? (onDark ? BLACK : WHITE), 0.36));
    next["--lm-terminal-fg"] = toHex(fg);
    next["--lm-border"] = rgba(fg, onDark ? 0.14 : 0.16);
  }

  const accent = parseHex(overrides["--lm-accent"]);
  if (accent) {
    next["--lm-accent"] = toHex(accent);
    next["--lm-accent-fg"] = readableOn(accent);
    next["--lm-terminal-cursor"] = toHex(accent);
  }

  /* V4.0.1（Wave 28）对比度兜底：只改了背景、没改前景时，前景必须跟着重算。
   *
   * 线上故障是"用户在 Dracula 上把背景手动调成白"——前景仍是 `#f8f8f2`，
   * 于是整页白底白字，谁也读不出来。覆盖是用户给的，但**可读性不是用户该负责
   * 的事**：只要前景与新背景的对比度跌破 WCAG AA 正文线（4.5:1），就把
   * `--lm-fg` / `--lm-fg-muted` / `--lm-border` / `--lm-terminal-fg` 整套重派生。
   *
   * 用户显式给了 `--lm-fg` 就不动——那是他本人的决定，界面不该覆盖。 */
  if (bg && !fg) {
    const currentFg = parseHex(next["--lm-fg"]);
    if (currentFg && contrastRatio(currentFg, bg) < MIN_READABLE_CONTRAST) {
      const fixed = parseHex(readableOn(bg));
      if (fixed) {
        const onDark = isDark(bg);
        next["--lm-fg"] = toHex(fixed);
        next["--lm-fg-muted"] = toHex(mixHex(fixed, bg, 0.36));
        next["--lm-terminal-fg"] = toHex(fixed);
        next["--lm-border"] = rgba(fixed, onDark ? 0.14 : 0.16);
      }
    }
  }

  return { tokens: next, base };
}

/* ------------------------------------------------------------ apply ---- */

export function applyTheme(
  theme: ActiveTheme,
  prefersDark: boolean,
  prefs?: ThemePrefs,
): "light" | "dark" {
  const root = document.documentElement;
  const overrides = sanitizeOverrides(prefs?.overrides);
  const { tokens, base: derived } = deriveTokens(
    resolveTokens(theme, prefersDark),
    overrides,
    resolveBase(theme, prefersDark),
  );
  /* V4.0.1（Wave 28）：先把上一套主题留下的内联令牌清掉，再写新的。
   *
   * 线上故障是"Dracula → Win11 浅色"之后背景仍然停在 `#252732`：上一套主题写过
   * 内联 `--lm-bg`，新主题的令牌表里如果**没有**这个键（或者值不同但被覆盖逻辑
   * 漏掉），那条旧值就永远钉在 `<html>` 上，优先级还高于任何样式表。清一遍是
   * 唯一能保证"换主题＝换整套颜色"的做法。
   *
   * `--lm-font` / `--lm-font-size` 是用户偏好而不是主题令牌，保留给下面统一处理。 */
  const preserved = new Set(["--lm-font", "--lm-font-size"]);
  for (const name of Array.from(root.style)) {
    if (!name.startsWith("--lm-")) continue;
    if (preserved.has(name)) continue;
    if (name in tokens) continue;
    root.style.removeProperty(name);
  }
  for (const [name, value] of Object.entries(tokens)) {
    if (!name.startsWith("--lm-")) continue;
    root.style.setProperty(name, value);
  }
  // 背景覆盖决定了明暗：把它写回去，`[data-theme]` 的规则（徽章、错误色）
  // 与浏览器自带的控件配色都要跟着换。
  const base = derived ?? resolveBase(theme, prefersDark);
  root.dataset.theme = base;
  root.dataset.themeId = theme.id;
  root.style.colorScheme = base;

  root.dataset.contrast = prefs?.contrast === "high" ? "high" : "default";

  if (prefs?.fontFamily !== undefined) {
    const stack = FONT_STACKS[prefs.fontFamily] ?? FONT_STACKS.system;
    root.style.setProperty("--lm-font", stack);
  }
  if (prefs?.fontSize !== undefined) {
    const size = Math.max(FONT_SIZE_MIN, Math.min(FONT_SIZE_MAX, Math.round(prefs.fontSize)));
    root.style.setProperty("--lm-font-size", `${size}px`);
  }

  let style = document.getElementById(STYLE_ID) as HTMLStyleElement | null;
  if (!style) {
    style = document.createElement("style");
    style.id = STYLE_ID;
    document.head.appendChild(style);
  }
  style.textContent = theme.css ?? "";

  // 首帧样式已完成使命：真实令牌已经以元素内联样式写在 <html> 上（优先级高于
  // 任何样式表），留着只会和主题插件 CSS 抢同一条级联。幂等，每次调用都清。
  document.getElementById(BOOT_STYLE_ID)?.remove();
  return base;
}

function sanitizeOverrides(raw: Record<string, string> | undefined): Record<string, string> {
  const clean: Record<string, string> = {};
  if (!raw) return clean;
  for (const key of ["--lm-bg", "--lm-fg", "--lm-accent"]) {
    const value = parseHex(raw[key]);
    if (value) clean[key] = toHex(value);
  }
  return clean;
}

export function clearTheme(): void {
  const root = document.documentElement;
  for (const sheet of Array.from(document.styleSheets)) {
    void sheet;
  }
  for (const name of Array.from(root.style)) {
    if (name.startsWith("--lm-")) root.style.removeProperty(name);
  }
  delete root.dataset.contrast;
}
