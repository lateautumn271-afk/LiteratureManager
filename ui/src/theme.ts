import type { ActiveTheme } from "./types";

export const SYSTEM_QUERY = "(prefers-color-scheme: dark)";
const STYLE_ID = "lm-theme-plugin-css";

export function systemPrefersDark(): boolean {
  return window.matchMedia(SYSTEM_QUERY).matches;
}

/** Token map actually in force: a light base may carry a dark companion. */
export function resolveTokens(theme: ActiveTheme, prefersDark: boolean): Record<string, string> {
  if (theme.tokens_dark && (theme.base === "dark" || prefersDark)) {
    return { ...theme.tokens, ...theme.tokens_dark };
  }
  return theme.tokens;
}

export function resolveBase(theme: ActiveTheme, prefersDark: boolean): "light" | "dark" {
  return theme.base === "dark" ? "dark" : prefersDark ? "dark" : "light";
}

export function applyTheme(theme: ActiveTheme, prefersDark: boolean): string {
  const root = document.documentElement;
  const tokens = resolveTokens(theme, prefersDark);
  for (const [name, value] of Object.entries(tokens)) {
    if (!name.startsWith("--lm-")) continue;
    root.style.setProperty(name, value);
  }
  const base = resolveBase(theme, prefersDark);
  root.dataset.theme = base;
  root.dataset.themeId = theme.id;
  root.style.colorScheme = base;

  let style = document.getElementById(STYLE_ID) as HTMLStyleElement | null;
  if (!style) {
    style = document.createElement("style");
    style.id = STYLE_ID;
    document.head.appendChild(style);
  }
  style.textContent = theme.css ?? "";
  return base;
}

export function clearTheme(): void {
  const root = document.documentElement;
  for (const sheet of Array.from(document.styleSheets)) {
    void sheet;
  }
  for (const name of Array.from(root.style)) {
    if (name.startsWith("--lm-")) root.style.removeProperty(name);
  }
}
