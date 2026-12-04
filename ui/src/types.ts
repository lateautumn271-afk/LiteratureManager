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

export type NavId = "discover" | "download" | "library" | "review";

export type SettingsSection = "appearance" | "general" | "sources" | "help";

export type Tier = "A" | "B" | "C" | "DIRECT";

export interface BibRecordDict {
  doi?: string | null;
  title?: string;
  first_author_family?: string | null;
  authors?: string[];
  year?: number | null;
  kind?: string;
  isbn?: string;
  edition?: string;
  journal?: string;
  volume?: string;
  pages?: string;
  confirmation_status: "confirmed" | "review" | "not_found";
  decided_by?: string;
  source?: string;
  tier?: Tier;
  raw_citation?: string;
}

export interface DiscoverPayload {
  ok: boolean;
  input_kind: string;
  source_name: string;
  records: BibRecordDict[];
  counts: { total: number; confirmed: number; review: number; not_found: number };
  tier_counts: Record<string, number>;
  grobid_used: boolean;
  llm_summary: Record<string, unknown>;
  warnings: string[];
}

export interface LibraryEntry {
  id: string;
  name: string;
  root_path: string;
  relocatable?: number;
}

export interface PipelineItem {
  doi?: string;
  title?: string;
  status?: string;
  stage?: string;
  error_code?: string;
  detail?: string;
  rel_path?: string | null;
}

export interface PipelineProgress {
  index: number;
  total: number;
  doi: string;
  stage: string;
  percent: number;
}

export interface PipelineSnapshot {
  ok: boolean;
  state: "IDLE" | "RUNNING" | "STOPPING" | "DONE" | "PAUSED" | "ERROR";
  job_id: number | null;
  library_id: string | null;
  allow_network: boolean;
  progress: PipelineProgress;
  counts: Record<string, number>;
  source_hits: Record<string, number>;
  items: PipelineItem[];
  unresolved_count: number | null;
  pending_approval_plans: unknown[];
  warnings: string[];
  error: { code: string; detail: string } | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface Stage3Item {
  job_item_id?: number;
  doi?: string | null;
  publisher_hint?: string;
  state?: string;
  stage?: string;
  error_code?: string | null;
  title?: string | null;
  suggested_filename?: string | null;
  year?: number | null;
}

export interface Stage3Payload {
  ok: boolean;
  job_id: number | null;
  library_id: string | null;
  unresolved_count: number;
  total_items: number;
  items: Stage3Item[];
  chrome_port: number;
  chrome_running: boolean;
  campus_lit_dir: string;
  campus_lit_dir_exists: boolean;
  staging_dir: string;
  staging_pdf_count: number;
  manifest_path: string;
  chrome_script: string;
  chrome_script_exists: boolean;
}

export interface Stage3ExportPayload {
  ok: boolean;
  job_id: number;
  path: string;
  unresolved_count: number;
  total_items: number;
  prompt: string;
  staging_dir: string;
  staging_pdf_count: number;
  manifest_path: string;
}

export interface Stage3ImportPayload {
  ok: boolean;
  imported: number;
  scanned: number;
  candidate_count: number;
  counts: Record<string, number>;
  items: Array<{ status: string; error_code?: string | null; detail?: string; doi?: string }>;
  staging_dir: string;
  staging_pdf_count: number;
  used_manifest: boolean;
}
