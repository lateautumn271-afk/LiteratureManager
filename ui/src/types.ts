export interface ThemeSummary {
  id: string;
  name: string;
  version: string;
  author: string;
  base: "light" | "dark";
  backdrop: "mica" | "acrylic" | "solid";
  builtin: boolean;
  system_auto?: boolean;
  error?: { code: string; detail: string } | null;
}

export interface ActiveTheme {
  id: string;
  base: "light" | "dark";
  backdrop: "mica" | "acrylic" | "solid";
  system_auto: boolean;
  tokens: Record<string, string>;
  tokens_dark?: Record<string, string> | null;
  css?: string;
}

export interface ThemesPayload {
  ok: boolean;
  active: string;
  base: "light" | "dark";
  backdrop: string;
  themes: ThemeSummary[];
  theme: ActiveTheme;
  themes_dir: string;
}

export interface UiSettings {
  ui_theme: string;
  ui_terminal_dock: "bottom" | "right";
  codebuddy_cli_path: string;
  codebuddy_config_dir: string;
  campus_lit_dir: string;
  campus_chrome_port: number;
}

export interface Health {
  ok: boolean;
  version: string;
  portable_root: string;
  web_dir: string;
  db_locked: boolean;
  active_theme: string;
  theme_base: "light" | "dark";
  backdrop: string;
  host: string;
  python: string;
}

export interface Overview {
  ok: boolean;
  libraries?: number;
  library_names?: string[];
  works?: number;
  files?: number;
  job_items?: number;
  latest_job?: {
    id: number;
    kind: string;
    stage: string;
    state: string;
    updated_at: string;
    total: number;
    by_state: Record<string, number>;
  } | null;
  error?: string;
  detail?: string;
}

export interface TerminalSession {
  id: string;
  preset: "codebuddy" | "powershell";
  title: string;
  pid: number | null;
  closed: boolean;
  exit_code: number | null;
}

export type NavId =
  | "discover"
  | "download"
  | "library"
  | "review"
  | "theme"
  | "settings";
