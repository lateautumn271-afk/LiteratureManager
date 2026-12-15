/** 跨页共享的基础类型：主题、设置、健康、导航、任务快照。 */
import type { PlanSummary } from "./library";
import type { DownloaderEntry } from "./settings";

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
  ui_stage3_notifications: boolean;
  /** V4.4-W37B：知网 CDP 防风控间隔（秒），默认 3–6，越界服务端回 E_CONFIG_CNKI_DELAY。 */
  cnki_delay_min?: number;
  cnki_delay_max?: number;
  ui_language: "auto" | "zh-CN" | "en";
  /** V3.1 Wave 10：外观工作台。三色覆盖由前端派生其余令牌。 */
  ui_contrast: "default" | "high";
  ui_font_family: "system" | "segoe" | "yahei" | "inter" | "mono";
  ui_font_size: number;
  ui_theme_overrides: Record<string, string>;
  /**
   * V4.0-W26：动效与微交互音效。
   *
   * 三者都是纯装饰：`ui_sound_enabled` 关掉后 `sound.ts` 一次都不合成；
   * `ui_motion === "reduced"` 把根节点写成 `data-motion="reduced"`，与
   * `prefers-reduced-motion` 走同一条 CSS 分支。
   */
  ui_sound_enabled: boolean;
  ui_sound_volume: number;
  ui_motion: "full" | "reduced";
  /** V3.1 Wave 8：GROBID 外挂。地址只接受回环，启动脚本可选。 */
  grobid_base: string;
  grobid_launch_cmd: string;
  grobid_auto_start: boolean;
  /** V3.3 Wave 17：Zotero 手动覆盖。空字符串 = 自动探测，永不写入 Zotero。 */
  zotero_exe_path: string;
  zotero_data_dir: string;
  /**
   * V4.3-W39A：内置双层下载加速 + 外部下载器。
   *
   * `temp_max_mb` 是 `temp_max_bytes` 的整数 MiB 视图（唯一非持久化键）；
   * `downloaders` 本体也能从 `PATCH /api/settings/ui` 写，但界面只走
   * `/api/downloaders` 系列——两路共用服务端同一条规范化。
   */
  temp_max_mb?: number;
  download_concurrency?: number;
  download_segments?: number;
  download_segment_min_mb?: number;
  external_downloader_enabled?: boolean;
  default_downloader_id?: string;
  external_downloader_min_mb?: number;
  downloaders?: DownloaderEntry[];
  /**
   * V4.3.1-W42A：页面布局与终端尺寸的**服务端**持久化。
   *
   * 之前布局只写 `localStorage`，而桌面端每次启动都换随机端口，浏览器把
   * origin 当成新的——所以重启就丢。改成写 `settings.json` 后跨重启 100% 保持。
   * 形状由前端自己定（服务端只做 `normalize_ui_state` 的字典校验）。
   */
  ui_page_layouts?: Record<string, unknown>;
  ui_terminal_sizes?: Record<string, unknown>;
}
/** `GET /api/grobid/status` —— 本机 GROBID 的实时状态（只读，不含任何路径隐私）。 */
export interface GrobidStatus {
  ok: boolean;
  available: boolean;
  base: string;
  detail: string;
  launch_cmd: string;
  launch_configured: boolean;
  auto_start: boolean;
  starting: boolean;
  log_path: string;
  /** 仅 `POST /api/grobid/start` 的响应会带这三个标记。 */
  started?: boolean;
  already_running?: boolean;
  already_starting?: boolean;
}
/** `GET /api/diagnostics` —— 帮助页「环境自检」的唯一数据源（只读、不回密钥）。 */
export interface PathProbe {
  configured: boolean;
  exists: boolean;
  path: string;
}
export interface DiagnosticsPayload {
  ok: boolean;
  portable_root: string;
  grobid: { available: boolean; base: string; optional: boolean; anchor: string };
  codebuddy: {
    cli: PathProbe;
    config_dir: PathProbe;
    campus_lit: PathProbe & { ready: boolean };
    ready: boolean;
    optional: boolean;
    anchor: string;
    chrome_port: number;
  };
  sources: {
    total: number;
    enabled: number;
    effective: number;
    unpaywall_ready: boolean;
    anchor: string;
    error?: string;
  };
  libraries_count: number;
  db: { ok: boolean; error: string };
  suggested_paths: {
    codebuddy_cli_path: string;
    campus_lit_dir: string;
    codebuddy_config_dir: string;
    detected_from_system: boolean;
  };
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
  /** 任意已注册的 Agent id，或 `powershell`。V3.1-W7 起不再是字面量联合。 */
  preset: string;
  title: string;
  pid: number | null;
  closed: boolean;
  exit_code: number | null;
}
export type NavId = "discover" | "download" | "library" | "review";
export type SettingsSection = "appearance" | "general" | "sources" | "help";
export type Tier = "A" | "B" | "C" | "DIRECT";
/**
 * `GET /api/tasks/{id}` —— 后台长任务的一张快照。字段与服务端一一对应。
 *
 * `percent` 为 `null` 表示"还数不清总数"（walk 阶段），UI 此时必须画不确定
 * 波纹条而不是 0% 的死进度条；`eta_ms` 同样可能为 `null`。
 */
export interface TaskSnapshot {
  task_id: string;
  kind: string;
  library_id: string | null;
  state: "queued" | "running" | "paused" | "done" | "cancelled" | "error";
  phase: string;
  done: number;
  total: number;
  percent: number | null;
  current_item: string | null;
  message: string;
  elapsed_ms: number;
  eta_ms: number | null;
  cancellable: boolean;
  cancelled: boolean;
  /** V3.5-W23：只有申请过暂停能力的任务才是 `true`。 */
  pausable?: boolean;
  paused?: boolean;
  /** 批量的双层进度（文件序号 / 当前文件内的条目计数）。 */
  meta?: Record<string, unknown>;
  result: unknown;
  error: string | null;
  started_at: string;
  finished_at: string | null;
  revision: number;
}
/** `POST /api/tasks/{id}/pause|resume|cancel` 的响应。 */
export interface TaskControlPayload {
  ok: boolean;
  paused?: boolean;
  resumed?: boolean;
  cancelled?: boolean;
  task: TaskSnapshot;
}
/** `POST .../plan/start` 与 `POST .../apply/start` 的 202 响应。 */
export interface TaskStartPayload {
  ok: boolean;
  task_id: string;
  task: TaskSnapshot;
  plan_sha256?: string;
}
/** `apply/start` 成功后 `task.result` 的形状。 */
export interface ApplyResultPayload {
  ok: boolean;
  approval_id: string;
  expires_at?: string | null;
  plan_sha256: string;
  count: number;
  total: number;
  cancelled: boolean;
  remaining: number;
  reconcile: unknown[];
  summary?: PlanSummary;
}
