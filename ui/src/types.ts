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

/** `GET /api/agents` —— 一个 Agent 引擎（内置预设或用户自定义）。 */
export interface AgentEngine {
  id: string;
  name: string;
  preset: string;
  builtin: boolean;
  /** 用户显式配置的命令；空表示"交给 PATH 探测"。 */
  command: string;
  /** PATH 上探测到的路径；内置预设才有。 */
  detected_command: string;
  effective_command: string;
  installed: boolean;
  args: string[];
  env: Record<string, string>;
  cwd: string;
  enabled: boolean;
  is_default: boolean;
  /** 该引擎习惯用哪个环境变量重定位配置目录（仅内置预设）。 */
  env_hint: string;
}

export interface AgentPreset {
  id: string;
  name: string;
  env_hint: string;
}

export interface AgentsPayload {
  ok: boolean;
  default_agent_id: string;
  agents: AgentEngine[];
  presets: AgentPreset[];
  legacy: { codebuddy_cli_path: string; codebuddy_config_dir: string };
}

/** 提交给 `POST /api/agents` 的最小载荷。 */
export interface AgentDraft {
  id: string;
  name: string;
  preset?: string;
  command: string;
  args: string[];
  env: Array<{ key: string; value: string }>;
  cwd: string;
  enabled?: boolean;
}

export type NavId = "discover" | "download" | "library" | "review";

export type SettingsSection = "appearance" | "general" | "sources" | "help";

export type Tier = "A" | "B" | "C" | "DIRECT";

/** 一条待核实条目带走的候选（`POST /api/discover/start` 的合并结果）。 */
export interface DiscoverCandidateDict {
  doi?: string;
  title?: string;
  authors?: string[];
  first_author_family?: string;
  year?: number;
  venue?: string;
  journal?: string;
  volume?: string;
  page?: string;
  kind?: string;
  source?: string;
  score?: number;
  title_score?: number;
  [key: string]: unknown;
}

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
  /* ---------------------------------------------------- V3.5-W23 batch ---- */
  /** 合并表里的稳定行号（`r0001`…）；单文件解析没有这个字段。 */
  row_id?: string;
  /**
   * V4.3-W34：会话行的稳定排序键（服务端 `query_rows` 附加）。
   *
   * 「Agent 已拒」要合并 `rejected` / `blocked` 两次查询的结果，两次都没有的
   * 排序键就是 `row_id`，按它排才对得回原顺序。
   */
  row_seq?: number;
  /** 这一行来自哪些文件（去重、按首次出现顺序）。 */
  sources?: string[];
  source_count?: number;
  /** 仅 `review` 行有：前 5 条候选，供下一步裁决。 */
  candidates?: DiscoverCandidateDict[];
  /** 脚本给出的判定说明（没有就是空串）。 */
  script_note?: string;
  /* -------------------------------------------------------- V3.5-W24 ---- */
  /**
   * Agent 裁决的理由（`confirmed` 是采纳依据，`blocked` / `rejected` 是拦下原因）。
   *
   * 只用于**显示**：它不参与任何判定，也不会被送进下载队列。
   */
  adjudication_reason?: string;
  /**
   * V4.0-W26：这一行已经拿到过的正式裁决结论。
   *
   * 它是**游标**，不是状态：`confirmed` / `rejected` / `blocked` 三者都表示"这一
   * 行已经有结论了，下一批不要再送"。此前只按 `confirmation_status !== "confirmed"`
   * 过滤，导致 92 条被拒条目每批都原样重发，游标永远停在 378。
   *
   * 只在发现页内使用：`toQueueRecord()` 会剥掉它，`pristine` 不记录它。
   */
  adjudication_verdict?: "confirmed" | "rejected" | "blocked";
  /* -------------------------------------------------------- V4.4-W35B ----
   * 中文文献的书目扩展。Wave 35A 的后端已经把它们放进 `BibRecordDict`，
   * 前端此前一个都不认识，于是「无 DOI 的中文文献」在界面上只剩一个 `—`。 */
  /** 平台标识（`{ cnki: "CJFD2024:JYYJ202401002" }`）；有它就不再要求 DOI。 */
  external_ids?: Record<string, string>;
  /** 来源落地页（CNKI / 万方 / 学位论文库等）。 */
  source_url?: string;
  /** `THESIS` / `CONFERENCE` / `JOURNAL` / `""`。 */
  doc_type?: string;
  /** 学位（`硕士` / `博士`）。 */
  degree?: string;
  /** 学位授予单位。 */
  institution?: string;
  /** `zh` / `en` / `""`。 */
  language?: string;
  /** 稳定身份键：`doi:…` / `cnki:…` / `wanfang:…` / `cqvip:…` / `ncpssd:…` /
   *  `pubscholar:…` / `fp:<16hex>`。 */
  work_key?: string;
  /** 中文期刊期号。 */
  issue?: string;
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
  /* ---------------------------------------------------- V3.5-W23 batch ---- */
  /** 参与本次批量的文件名（后端顺序）——结果表的「来源文件」筛选就靠它。 */
  sources?: string[];
  /** 用户选了几份文件（含失败的）；比 `sources` 大时有文件没产出任何条目。 */
  file_count?: number;
  completed_files?: number;
  failed_files?: { name: string; error: string }[];
  /** 用户按了「中止」：`records` 是**已完成的**那部分，不是完整结果。 */
  cancelled?: boolean;
  /* ---------------------------------------------------- V4.3-W34 会话 ---- */
  /**
   * V4.3-W34：这一批结果背后是否有一个持久化会话。
   *
   * `records` 最多只内联前 500 条（`INLINE_RECORDS_LIMIT`）；`records_truncated`
   * 为真时**必须**改走 `GET /api/discover/sessions/{id}/rows` 分页读，
   * 否则 3,000 行的结果只有前 500 行能看见。
   */
  session_id?: string;
  records_truncated?: boolean;
  total_records?: number;
  session_status?: string;
  pending_files?: number;
  resumable?: boolean;
}

/** 单条 DOI 的注册接口查询结果（`POST /api/discover/lookup-doi`）。 */
export interface LookupMetadata {
  title: string;
  first_author_family: string;
  authors: string[];
  year: number | null;
  journal: string;
  volume: string;
  pages: string;
  kind: string;
}

export interface LookupPayload {
  ok: boolean;
  doi: string;
  found: boolean;
  metadata: LookupMetadata;
}

/* ------------------------------------------------------------ V3.2-W16 ---- */

/** One `lm.candidates.v1` item after the server normalised it. */
export interface DiscoveryCandidate {
  index: number;
  doi: string | null;
  title: string | null;
  authors: string[];
  first_author_family: string | null;
  year: number | null;
  journal: string | null;
  abstract: string | null;
  /** `zh` / `en`, derived from the title, never guessed. */
  language: string;
  kind: string;
  external_ids: Record<string, string>;
  landing_url: string | null;
  notes: string | null;
  /** DOI, `cstr:`/`cnki:`/…, or `fp:<hex>` — the identity the DB will use. */
  work_key: string;
}

export interface DiscoveryCandidateSummary {
  schema: string;
  topic: string;
  generated_at: string;
  total: number;
  with_doi: number;
  without_doi: number;
  zh_count: number;
  en_count: number;
  skipped: number;
}

/** `GET /api/discovery/candidates` — `found: false` is a normal state. */
export interface DiscoveryCandidatesPayload {
  ok: boolean;
  found: boolean;
  path: string;
  staging_dir: string;
  summary: DiscoveryCandidateSummary | null;
  items: DiscoveryCandidate[];
  records: BibRecordDict[];
}

/** `POST /api/discovery/import-candidates`. */
export interface ImportCandidatesPayload {
  ok: boolean;
  library_id: string;
  job_id: number | null;
  imported: number;
  with_doi: number;
  without_doi: number;
  zh_count: number;
  en_count: number;
  skipped: number;
  work_ids: number[];
  records: BibRecordDict[];
}


export interface LibraryEntry {
  id: string;
  name: string;
  root_path: string;
  relocatable?: number;
}

/* ------------------------------------------------------------ V3.0-M3 ---- */

export interface LibraryWorkFile {
  file_id: number;
  rel_path: string;
  /** V3.6-W25: absolute path on disk. Batch actions copy/hand off this, so a
   *  selection made on page 1 still has a usable path on page 7. */
  abs_path?: string;
  exists: boolean;
  size_bytes: number;
  sha256: string | null;
  is_primary: boolean;
  validation_status: string;
}

export interface LibraryWork {
  work_id: number;
  doi: string | null;
  title: string | null;
  first_author_family: string | null;
  year: number | null;
  journal: string | null;
  authors: string[];
  kind: string;
  /** V3.2-W15: CSTR / CNKI / Wanfang / VIP identifiers for a Chinese work that
   *  has no DOI. Empty object for a normal DOI work. */
  external_ids?: Record<string, string>;
  /** V3.2-W15: Chinese journals print an abstract on the landing page; the
   *  detail panel folds it behind a disclosure so the list stays scannable. */
  abstract?: string;
  /** ``zh`` / ``en`` — taken from the source record, never inferred from the title. */
  language?: string;
  /** Stable identity for a DOI-less work (`fp:<16 hex>`). */
  fingerprint?: string;
  /** V3.6-W25: absolute path of the PDF a batch action should use (primary file
   *  that still exists, else the first present one). ``null`` when the work has
   *  no files at all. */
  primary_abs_path?: string | null;
  files: LibraryWorkFile[];
}

export interface LibraryWorksPayload {
  ok: boolean;
  library: LibraryEntry;
  total: number;
  /** ``missing`` is ``null`` on a large library: counting it would mean one
   *  ``stat`` per file, so the server reports ``missing_checked: false``. */
  counts: { works: number; files: number; missing: number | null };
  missing_checked?: boolean;
  limit: number;
  offset: number;
  items: LibraryWork[];
}

export interface PlanAction {
  op_type: "MOVE" | "DELETE" | "REPLACE";
  source_path: string;
  target_path: string | null;
  expected_source_sha256: string | null;
  work_doi: string | null;
}

/** ADR-0003 审批前必须人工过目的一条动作。字段与服务端一一对应。 */
export interface PlanReviewItem {
  path?: string;
  work_id?: number;
  /** 机器原因码（`sha_mismatch` 等）。前端负责翻译，原样保留作为分组。 */
  reason: string;
  /** 可选的补充说明（多副本冲突时是另一条的路径）。 */
  detail?: string;
  /** V3.1-W10：E_TARGET_EXISTS 时被占用的目标路径。 */
  target?: string;
  title?: string | null;
  doi?: string | null;
}

/** V3.1-W9：已经在规范路径上的文件不产生动作，只在这里计数。 */
export interface PlanSummary {
  total: number;
  by_type: Record<string, number>;
  bytes: number;
  skipped_unchanged?: number;
}

export interface PlanPayload {
  ok: boolean;
  kind: "dedup" | "organize";
  library_id: string;
  /** V3.1-W7：动作表按此前缀裁成相对路径；缺失时退回原样显示。 */
  library_root?: string;
  plan_sha256: string;
  plan_path: string;
  summary: PlanSummary;
  review_required: PlanReviewItem[];
  actions: PlanAction[];
  recursive: boolean;
  /** V3.1-W12：本次计划是否使用了 ``strict_rename``（保守模式的反面）。 */
  strict_rename?: boolean;
}

/* ---------------------------------------------------------- V3.1-W12 ---- */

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

/**
 * `POST /api/discover/start` —— 发现任务的快照。
 *
 * 与通用 `TaskSnapshot` 的区别只有三个字段，但它们正是「暂停/继续」与双层
 * 进度所需要的：没有 `pausable` 就不该画暂停按钮，没有 `meta` 就画不出
 * 「文件 2/5 · 联网核验 18/42」。
 */
export interface DiscoverTaskSnapshot extends TaskSnapshot {
  pausable: boolean;
  paused: boolean;
  meta: Record<string, unknown>;
}

export interface DiscoverStartPayload {
  ok: boolean;
  task_id: string;
  task: DiscoverTaskSnapshot;
  /** V4.3-W34：批量发现恒建会话；单文件/粘贴文本没有（`""` 或缺失）。 */
  session_id?: string;
}

/** `POST /api/discover/start` 的 JSON 请求体（四选一，优先级由后端决定）。 */
export interface DiscoverStartBody {
  text?: string;
  folder_path?: string;
  recursive?: boolean;
  file_paths?: string[];
  file_path?: string;
  use_grobid?: boolean;
  offline?: boolean;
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

/** `POST /api/libraries/plans/open` —— 用系统默认程序打开计划 JSON。 */
export interface PlanOpenResult {
  ok: boolean;
  path: string;
  error?: string;
  detail?: string;
}

/* ------------------------------------------------------------ V3.1-W5 ---- */

/** `GET /api/libraries/{id}/unindexed-probe` —— 轻量探针，不是扫描。 */
export interface AdoptProbe {
  ok: boolean;
  library_id: string;
  indexed_files: number;
  disk_pdfs_sampled: number;
  truncated: boolean;
  has_unindexed: boolean;
}

/** `GET /api/libraries/adopt/status` —— 只读内存，DB 忙时也能回答。 */
export interface AdoptStatus {
  ok?: boolean;
  running: boolean;
  library_id: string | null;
  phase: string;
  total: number;
  processed: number;
  adopted: number;
  updated: number;
  skipped: number;
  with_doi: number;
  without_doi: number;
  enriched: number;
  resolved_dois: number;
  corrupt: number;
  single_page: number;
  report_path: string | null;
  error: string | null;
  cancelled: boolean;
  started_at?: string | null;
  finished_at?: string | null;
  /* V3.1-W12：由服务端派生的进度字段，前端不再自己算百分比。 */
  done?: number;
  percent?: number | null;
  elapsed_ms?: number;
  eta_ms?: number | null;
  current_item?: string | null;
  /* V3.3-W19：OpenAlex 429 熔断后由 Crossref / Europe PMC / DataCite 接力。 */
  openalex_quota_exhausted?: boolean;
  sources_used?: Record<string, number>;
  /* V3.4.1：中止是一个"窗口"，不是一个瞬间。
   * `cancelling` 只在 `running && cancel_requested_at` 时为真——它是"请求已受理、
   * 线程仍在收尾"；`cancelled` 在按下按钮的那一刻就为真（乐观状态需要它），所以
   * 它**不能**同时表示"已经停下"。`cancel_elapsed_ms` 是这段收尾等待的毫秒数，
   * 没在取消中时为 `null`。 */
  cancelling?: boolean;
  cancel_elapsed_ms?: number | null;
}

/**
 * `POST /api/libraries/adopt/cancel` 与 `GET /api/libraries/adopt/status` 的载荷。
 *
 * 与 {@link AdoptStatus} 是同一个形状：别名存在的意义只是让调用处读起来像
 * "一份 status 载荷"，而不是另一个需要同步维护的接口。
 */
export type AdoptStatusPayload = AdoptStatus;

export interface JobEntry {
  id: number;
  library_id: string;
  kind: string;
  stage: string;
  state: string;
  updated_at: string;
  total: number;
  by_state: Record<string, number>;
}

export interface ReviewValidation {
  tech: {
    status: string;
    page_count: number;
    has_text_layer: boolean;
    is_image_scan: boolean;
    anomalies: string[];
    sha256: string;
    checked_at: string;
  } | null;
  identity: {
    method: string;
    title_similarity: number | null;
    author_family_found: boolean | null;
    year_found: boolean | null;
    created_at: string;
  } | null;
}

export interface ReviewItem {
  job_item_id: number;
  doi: string | null;
  stage: string;
  state: string;
  source: string | null;
  error_code: string | null;
  title: string | null;
  first_author_family: string | null;
  year: number | null;
  journal: string | null;
  archived_rel_path: string | null;
  validation: ReviewValidation | null;
}

export interface ReviewPayload {
  ok: boolean;
  job_id: number;
  library_id: string;
  job: { kind: string; stage: string; state: string };
  state: string;
  counts: {
    total: number;
    by_state: Record<string, number>;
    by_stage: Record<string, number>;
    shown: number;
  };
  items: ReviewItem[];
}

export interface SourceEnv {
  name: string;
  present: boolean;
  /** Declared as required (as opposed to an equivalent alias or a knob). */
  required: boolean;
  /** This exact name is why the source cannot run — the only case worth warning. */
  missing: boolean;
}

export interface SourceEntry {
  name: string;
  display_name: string;
  version: string;
  description: string;
  kind: "builtin" | "custom" | "last_resort";
  enabled: boolean;
  effective_enabled: boolean;
  last_resort: boolean;
  required_env: string[];
  optional_env: string[];
  missing_env: string[];
  order_index: number;
  plugin_path: string;
  load_error: string;
  needs_validation: boolean;
  env: SourceEnv[];
}

export interface RuntimeConfig {
  workflow_mode: "two-stage" | "unattended";
  proxy_url: string | null;
  proxy_has_credentials: boolean;
  prefetch_concurrency: number;
  prefetch_min: number;
  prefetch_max: number;
  temp_max_bytes: number;
}

export interface SourcesPayload {
  ok: boolean;
  sources: SourceEntry[];
  last_resort: string[];
  runtime: RuntimeConfig;
  config_path: string;
  env_refreshed?: boolean;
  env_refreshed_names?: string[];
}

/* ---------------------------------------------------------- V3.0-M4 ------ */

export interface BrowseCrumb {
  name: string;
  rel_path: string;
}

export interface BrowseDir {
  name: string;
  rel_path: string;
}

export interface BrowseFile {
  name: string;
  rel_path: string;
  /** V3.6-W25: absolute path, composed server-side (one authority, no separator
   *  guessing on the client). */
  abs_path?: string;
  size_bytes: number;
  indexed: boolean;
  work_id: number | null;
  doi: string | null;
  title: string | null;
  year: number | null;
}

export interface LibraryBrowsePayload {
  ok: boolean;
  library_id: string;
  root_path: string;
  rel_path: string;
  breadcrumbs: BrowseCrumb[];
  dirs: BrowseDir[];
  files: BrowseFile[];
}


/** V4.2-W31A：一条 DOI 在某个源上的一次真实尝试（后端已脱敏 url）。 */
export interface PipelineAttempt {
  source: string;
  http_status?: number | null;
  error_type?: string | null;
  url?: string;
  /**
   * V4.3-W40B：冷却剩余秒数 / 下载通道的人话补充。
   *
   * 服务端把 `detail` 写在 `source_attempts.candidate_json` 里，而状态快照的
   * `attempts` 只回四个字段——所以这两个键**可能没有**，界面必须容错。
   */
  detail?: string | null;
  /** `builtin_segmented` / `builtin_single` / `external:<id>`。 */
  channel?: string | null;
}

export interface PipelineItem {
  doi?: string;
  /** V4.4-W35B：`doi` 位上可能是 `cnki:…` / `fp:…` 这类平台键，完整键放这里。 */
  work_key?: string | null;
  doc_type?: string | null;
  external_ids?: Record<string, string>;
  source_url?: string | null;
  title?: string;
  status?: string;
  stage?: string;
  error_code?: string | null;
  detail?: string;
  rel_path?: string | null;
  /** 逐源诊断：没有记录时后端给空列表，形状恒定。 */
  attempts?: PipelineAttempt[];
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
  /** V4.2-W31A：整批失败原因分布，例如 `{ FORBIDDEN: 4, CAPTCHA_REQUIRED: 2 }`。 */
  failure_breakdown?: Record<string, number>;
  items: PipelineItem[];
  unresolved_count: number | null;
  pending_approval_plans: unknown[];
  warnings: string[];
  /** V4.3-W38A：`E_TEMP_BUDGET` 表示临时配额用尽，不是错误。 */
  pause_reason?: string | null;
  error: { code: string; detail: string } | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface Stage3Item {
  job_item_id?: number;
  doi?: string | null;
  /** Namespaced identity (`fp:…`, `cstr:…`) — the only key a Chinese work has. */
  work_key?: string | null;
  /** V4.4-W35B：学位论文 / 会议论文等类型与平台标识，用于标识列的紧凑展示。 */
  doc_type?: string | null;
  external_ids?: Record<string, string>;
  source_url?: string | null;
  publisher_hint?: string;
  state?: string;
  stage?: string;
  error_code?: string | null;
  title?: string | null;
  suggested_filename?: string | null;
  year?: number | null;
}

/** Stage-3 需要人工介入时的状态（浏览器下载回调 / 终端标记）。 */
export interface Stage3Attention {
  active: boolean;
  publisher: string;
  count: number;
  reason: string;
  message: string;
  at: string;
  sid: string;
}

export interface PublisherGroup {
  publisher_hint: string;
  count: number;
  tier: string;
}

export interface Stage3Payload {
  ok: boolean;
  job_id: number | null;
  library_id: string | null;
  unresolved_count: number;
  total_items: number;
  /** V3.6-W25: rows the user explicitly gave up on (`state = 'SKIPPED'`). They
   *  are excluded from ``items`` but still counted, so the panel can say "3 条已
   *  放弃" instead of silently shrinking the total. */
  skipped_rows?: number;
  items: Stage3Item[];
  publisher_groups?: PublisherGroup[];
  attention?: Stage3Attention;
  chrome_port: number;
  chrome_running: boolean;
  campus_lit_dir: string;
  campus_lit_dir_exists: boolean;
  staging_dir: string;
  staging_pdf_count: number;
  manifest_path: string;
  chrome_script: string;
  chrome_script_exists: boolean;
  chrome_browser?: string;
  chrome_browser_family?: string;
  chrome_profile_dir?: string;
}

/** `POST /api/stage3/unresolved/dismiss`：把未完成条目标记为 SKIPPED。 */
export interface Stage3DismissPayload {
  ok: boolean;
  job_id: number | null;
  /** 本次真正改写的行数（`SUCCESS` / 已 `SKIPPED` 的不计）。 */
  dismissed: number;
  dismissed_ids?: number[];
  unresolved_count: number;
  skipped_rows: number;
  total_items?: number;
  items?: Stage3Item[];
  publisher_groups?: PublisherGroup[];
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

/** `POST /api/stage3/resume`：人工验证完验证码/登录后，第二轮的提示词。 */
export interface Stage3ResumePayload {
  ok: boolean;
  prompt: string;
  manifest_path: string;
  staging_dir: string;
  chrome_running: boolean;
  port: number;
}

export interface Stage3ImportPayload {
  ok: boolean;
  imported: number;
  scanned: number;
  candidate_count: number;
  counts: Record<string, number>;
  items: Array<{
    status: string;
    error_code?: string | null;
    detail?: string;
    doi?: string | null;
    file?: string;
    filled?: string[];
    matched_by?: string;
  }>;
  staging_dir: string;
  staging_pdf_count: number;
  used_manifest: boolean;
}

/* ------------------------------------------------------------ V3.3-W17 ---- */

/** Zotero 的「链接附件根目录」体检结论。`aligned: null` 表示还没登记文献库。 */
export interface ZoteroAlignment {
  aligned: boolean | null;
  base_attachment_path: string;
  library_roots: string[];
  code: string;
  message: string;
  /** 恒为 true：本程序只体检，不修改 Zotero 的任何配置。 */
  read_only: boolean;
  anchor: string;
}

export interface ZoteroAddon {
  id: string;
  name: string;
}

/** `GET /api/zotero/status` —— 只读探测，不复制 `zotero.sqlite`。 */
export interface ZoteroStatusPayload {
  ok: boolean;
  installed: boolean;
  exe_path: string;
  version: string;
  source: "override" | "registry" | "fallback" | "none";
  profile_dir: string;
  data_dir: string;
  sqlite_path: string;
  sqlite_exists: boolean;
  base_attachment_path: string;
  local_api_enabled: boolean;
  running: boolean;
  local_api_reachable: boolean;
  addons: ZoteroAddon[];
  exe_override: string;
  data_dir_override: string;
  alignment: ZoteroAlignment;
  anchor: string;
  counts?: { ok: boolean; items: number; collections: number; source?: string };
}

/** 一篇 Litman 文献在 Zotero 里的对应条目。 */
export interface ZoteroMatch {
  item_key: string;
  select_uri: string;
  collections: string[];
}

export interface ZoteroMatchesPayload {
  ok: boolean;
  library_id: string;
  total_items: number;
  index_source: string;
  works_total: number;
  matches: Record<string, ZoteroMatch>;
}

export interface ZoteroExportPayload {
  ok: boolean;
  format: "bib" | "ris";
  output_path: string;
  output_dir: string;
  exported: number;
  skipped_existing: number;
  total_candidates: number;
  with_pdf: number;
  anchor: string;
}

export interface ZoteroPushPayload {
  ok: boolean;
  pushed: number;
  with_pdf: number;
  endpoint: string;
  library_id: string;
  anchor: string;
}

export interface ZoteroLaunchPayload {
  ok: boolean;
  already_running: boolean;
  exe_path: string;
  pid?: number;
  anchor: string;
}

/* ------------------------------------------------------------ V3.3-W18 ---- */

/** `GET /api/zotero/collections` —— 只读分类树，供缺 PDF 面板的下拉使用。 */
export interface ZoteroCollection {
  key: string;
  name: string;
  parent_key: string | null;
  item_count: number;
}

/**
 * 一条「Zotero 有书目、但没有可用本地 PDF」的条目。
 * `missing_reason` 只有两种：`no_pdf`（一条 PDF 子附件都没有）与
 * `broken_link`（有 PDF 记录，但磁盘上的文件不存在）。
 */
export interface ZoteroMissingItem {
  item_key: string;
  item_type: string;
  title: string;
  authors: string[];
  year: number | null;
  doi: string | null;
  venue: string;
  abstract: string;
  url: string;
  extra: string;
  collections: string[];
  missing_reason: "no_pdf" | "broken_link";
  /** 断链时我们去找过、但没找到的路径（排查用，不是可点击的链接）。 */
  broken_paths: string[];
  select_uri: string;
}

/** `GET /api/zotero/missing-pdfs` —— 只读反向扫描的结果。 */
export interface ZoteroMissingPayload {
  ok: boolean;
  source: "sqlite" | "local_api";
  sqlite_path: string;
  collection_key: string;
  scanned: number;
  total: number;
  no_pdf_count: number;
  broken_link_count: number;
  truncated: boolean;
  limit: number;
  items: ZoteroMissingItem[];
  collections: ZoteroCollection[];
  alignment: ZoteroAlignment;
  read_only: boolean;
  anchor: string;
}

export interface ZoteroCollectionsPayload {
  ok: boolean;
  total: number;
  collections: ZoteroCollection[];
  read_only: boolean;
  anchor: string;
}

/** `POST /api/zotero/import-missing` —— 只把元数据写进库，不写 SUCCESS。 */
export interface ZoteroImportMissingPayload {
  ok: boolean;
  library_id: string;
  collection_key: string;
  source: string;
  scanned: number;
  missing_total: number;
  selected: number;
  imported: number;
  /** 这次选中的条目里，本来就在 Litman 库里的条数（幂等导入的证据）。 */
  skipped_existing: number;
  rejected: number;
  with_doi: number;
  without_doi: number;
  job_id: number | null;
  work_ids: number[];
  anchor: string;
}

/* ------------------------------------------------------------ V3.4-W20 ---- */

/**
 * `POST /api/system/pick-folder`。
 *
 * 三种结果都走 200：`cancelled: true` 是"用户关掉了对话框"，不是失败；
 * 只有本机根本没有 GUI 选择器时才返回 `E_FOLDER_PICKER_UNAVAILABLE`（501）。
 */
export interface FolderPickPayload {
  ok: boolean;
  cancelled?: boolean;
  /** 选中的绝对路径；取消时为空串。 */
  path?: string;
  /** 文件夹名，用来回填「库名」——用户仍然可以改。 */
  suggested_name?: string;
}

/**
 * `DELETE /api/libraries/{id}` —— **取消登记**，不是删文件。
 *
 * `disk_touched` 永远是 `false`：这个接口只会写数据库，硬盘上的 PDF 一个字节都不动。
 */
export interface LibraryRemovePayload {
  ok: boolean;
  library_id: string;
  library?: LibraryEntry;
  removed_files: number;
  reassigned_files: number;
  merged_files?: number;
  removed_works: number;
  /** 非空库取消登记前的在线备份；空库为 `""`。 */
  backup_path: string;
  disk_touched: boolean;
}

/** 409 `E_LIBRARY_NON_EMPTY` 的载荷：前端用它把"到底有多少东西"说清楚。 */
export interface LibraryNonEmptyPayload {
  ok: false;
  error: string;
  detail?: string;
  library: LibraryEntry;
  file_count: number;
  work_count: number;
  job_count: number;
}

/* ------------------------------------------------------------ V3.4-W21 ---- */

/** 一个 MCP 工具的摘要（只用于设置页展示，真正的 schema 在服务端）。 */
export interface McpToolSummary {
  name: string;
  title: string;
  description: string;
  readonly: boolean;
}

/**
 * `GET /api/mcp/config` —— 只读：报告 `.mcp.json` 现状和"将会写入"的配置。
 *
 * `config_ok: false` 表示用户手改坏了这个文件；后端**不会**覆盖它，
 * `config_error` / `config_detail` 是原样交回的原因。
 */
export interface McpConfigPayload {
  ok: boolean;
  server_name: string;
  server: { command: string; args: string[]; env?: Record<string, string> };
  config_path: string;
  config_relative: string;
  config_exists: boolean;
  config_ok: boolean;
  config_error?: string;
  config_detail?: string;
  merged_ok: boolean;
  server_names: string[];
  /** 可直接粘贴进任意客户端的完整 JSON（保留用户已有的其他 server）。 */
  config_json: string;
  mcpServers: Record<
    string,
    { command: string; args: string[]; env?: Record<string, string> }
  >;
  tool_count: number;
  tools: McpToolSummary[];
  protocol_versions: string[];
  transport: string;
}

/* ---------------------------------------------------------- V3.5-W24 ---- */
/**
 * 侧栏 Agent 裁决的三种载荷（`lm.adjudicate_request.v1` /
 * `lm.adjudicate_result.v1`）。
 *
 * 契约只有一条：**结论必须由服务端复核**。`verdict` 是校验之后的值，
 * `blocked` / `rejected` 也是结论，前端不许把它们"升级"成 confirmed。
 */

/** 请求里的一条真实候选（白名单）：Class A 只能从这里挑 DOI。 */
export interface AdjudicationCandidate {
  doi: string;
  title: string;
  authors: string[];
  year: number | null;
  venue: string;
  volume: string;
  pages: string;
  kind: string;
  source: string;
  abstract: string;
  /** 脚本的参考意见：题名相似度 / 作者是否一致 / 年份差。 */
  title_score: number | null;
  author_ok: boolean | null;
  year_gap: number | null;
  type_ok: boolean | null;
}

/** 一条待核实引文。`mode=decide` 有候选；`recover` 一条都没有。 */
export interface AdjudicationItem {
  row_id: string;
  mode: "decide" | "recover";
  confirmation_status: string;
  raw_citation: string;
  parsed: Record<string, unknown>;
  script_note: string;
  candidates: AdjudicationCandidate[];
}

/** `POST /api/discover/adjudicate/prepare`：写批次 + 一段可直接送进侧栏的提示词。 */
export interface AdjudicationPreparePayload {
  ok: boolean;
  batch_id: string;
  request_path: string;
  total: number;
  decide_count: number;
  recover_count: number;
  /** V4.0-W26：这一批之后还剩多少条待裁决（游标是否前进的可见证据）。 */
  remaining?: number;
  prompt: string;
}

/** `GET /api/discover/adjudicate/result`：Agent 还没提交时是 `found: false`。 */
export interface AdjudicationResultPayload {
  ok: boolean;
  found: boolean;
  validated?: boolean;
  auto_validated?: boolean;
  path?: string;
  batch_id?: string;
  created_at?: string;
  source_name?: string;
  anchors?: string[];
  reason?: string;
  summary?: {
    total: number;
    decided: number;
    confirmed: number;
    recovered: number;
    rejected: number;
    blocked: number;
    ignored: number;
  };
  decisions?: AdjudicationDecision[];
}

/** 一条已过门的结论。`metadata` 才是将来入库的那份书目。 */
export interface AdjudicationDecision {
  row_id: string;
  mode: string;
  /** `confirmed` 可入库；`rejected` 无结论；`blocked` 没过 ADR-0002 硬门。 */
  verdict: "confirmed" | "rejected" | "blocked";
  doi: string | null;
  reason: string;
  confidence: number | null;
  override_used: boolean;
  recovered: boolean;
  metadata: Partial<BibRecordDict>;
}

/* ---------------------------------------------------------- V4.3-W34 ---- */

/**
 * 持久化发现会话（`sessions.sqlite3`）的对外摘要。
 *
 * 字段与 `GET /api/discover/sessions/{id}` 一一对应。`failed_files` 只有详情接口
 * 才带（列表接口省掉它），所以是可选的。
 */
export interface DiscoverySessionSummary {
  session_id: string;
  status: "running" | "paused" | "completed" | "failed" | "cancelled";
  source_name: string;
  input_kind: string;
  /** 上传临时文件的会话是 `false`：任务结束时文件已清理，续跑无从谈起。 */
  resumable: boolean;
  options: Record<string, unknown>;
  total_files: number;
  completed_files: number;
  failed_files_count: number;
  /** 还没解析的文件数；`> 0` 且 `resumable` 时界面要给「继续解析剩余文件」。 */
  pending_files: number;
  counts: { total: number; confirmed: number; review: number; not_found: number };
  tier_counts: Record<string, number>;
  sources: string[];
  warnings: string[];
  grobid_used: boolean;
  created_at: string;
  updated_at: string;
  failed_files?: {
    file_index: number;
    path: string;
    display_name: string;
    error: string | null;
  }[];
}

export type SessionSelectionMode =
  | "all_confirmed"
  | "include_row_ids"
  | "exclude_row_ids";

/**
 * 会话态的选择集——**按 `row_id`，不按数组下标**。
 *
 * 这是"零 413"的另一半：5,000 条已确认文献不需要全塞进浏览器再 POST 回去，
 * 只发一个 `mode`（外加必要的 `row_ids`）即可。
 */
export interface SessionSelection {
  mode: SessionSelectionMode;
  row_ids?: string[];
}

/**
 * 「送入下载队列」在会话态下交给 App 的轻量载荷。
 *
 * `previewRows` **只是首屏预览**：完整数据在服务端 `sessions.sqlite3` 里，
 * Stage-2 启动时按 `session_id + selection` 取，前端一个字节都不多传。
 */
export interface SessionQueueHandoff {
  session_id: string;
  selection: SessionSelection;
  /** 这一批一共多少条（服务端口径），不是 `previewRows.length`。 */
  totalCount: number;
  previewRows: BibRecordDict[];
  sourceName?: string;
}

export interface DiscoverSessionLatestPayload {
  ok: boolean;
  found: boolean;
  session: DiscoverySessionSummary | null;
}

export interface DiscoverSessionDetailPayload {
  ok: boolean;
  session: DiscoverySessionSummary;
}

/** `GET /api/discover/sessions/{id}/rows` 的查询条件（全部可空）。 */
export interface DiscoverSessionRowsQuery {
  status?: string;
  tier?: string;
  source?: string;
  q?: string;
  adjudication?: string;
  only_with_doi?: boolean;
  /** V4.4-W35B：只回「能进队列」的行——无 DOI 但已确认的中文文献也算出数。 */
  only_queueable?: boolean;
  offset?: number;
  limit?: number;
}

export interface DiscoverSessionRowsPayload {
  ok: boolean;
  session_id: string;
  counts: { total: number; confirmed: number; review: number; not_found: number };
  tier_counts: Record<string, number>;
  /** 满足筛选条件的总行数（不是 `rows.length`）。 */
  total: number;
  offset: number;
  limit: number;
  rows: BibRecordDict[];
}

/** `PATCH /api/discover/sessions/{id}/rows/{row_id}`。 */
export interface DiscoverSessionRowPatchPayload {
  ok: boolean;
  session_id: string;
  row: BibRecordDict;
  counts: { total: number; confirmed: number; review: number; not_found: number };
  tier_counts: Record<string, number>;
}

export interface DiscoverSessionResumePayload {
  ok: boolean;
  task_id: string;
  session_id: string;
  resumed_files: number;
  task: DiscoverTaskSnapshot;
}

export interface SessionExportDoisPayload {
  ok: boolean;
  session_id: string;
  dois: string[];
  count: number;
}

/** `POST /api/discover/adjudicate/apply`——服务端原子写回会话库。 */
export interface AdjudicateApplyPayload {
  ok: boolean;
  /** `false` 表示 Agent 还没提交：正常状态，不是错误。 */
  found: boolean;
  session_id: string;
  batch_id: string;
  applied: number;
  confirmed?: number;
  recovered?: number;
  rejected?: number;
  blocked?: number;
  counts: { total: number; confirmed: number; review: number; not_found: number };
  tier_counts: Record<string, number>;
  summary: Record<string, number>;
  result: AdjudicationResultPayload;
}


/* ------------------------------------------------------------ V4.4-W37B ----
 * 知网（CNKI）Chrome :9333 确定性 CDP 链路的三种载荷。
 *
 * 能力 A 只读用户**已经**在校园网里打开的那一页；能力 B / C 是长任务，
 * 所以都有 `state` 与 `pause_reason`——`PAUSED_NEED_HUMAN` 不是失败，是
 * "该你上一步了"（登录 / 验证码 / 限流 / 无权限）。 */

export type CnkiRunState =
  | "IDLE"
  | "RUNNING"
  /** V4.3.1-W42A：**用户自己按的**暂停，与"等你去过验证码"是两件事。 */
  | "PAUSED"
  | "PAUSED_NEED_HUMAN"
  | "DONE"
  | "STOPPED"
  | "ERROR";

/** `POST /api/discover/cnki/capture`。 */
export interface CnkiCaptureResult {
  ok: boolean;
  session_id: string;
  session: DiscoverySessionSummary;
  captured_count: number;
  pages_captured: number;
  page_url: string;
  page_title: string;
}

/** 能力 B：按需补查知网元数据的长任务状态。 */
export interface CnkiEnrichStatus {
  ok: boolean;
  state: CnkiRunState;
  run_id: string;
  session_id: string;
  total: number;
  completed: number;
  enriched: number;
  skipped: number;
  failed: number;
  current_index: number;
  current_row_id: string;
  current_title: string;
  pause_reason: string;
  pause_detail: string;
  delay_min: number;
  delay_max: number;
  notes: string[];
  error: { code: string; detail: string } | null;
}

export interface CnkiStage3ItemResult {
  job_item_id: number;
  work_key: string;
  title: string;
  status: string;
  error_code: string | null;
  archived_rel_path: string | null;
  /** V4.3.1-W42A：小写状态枚举，界面据此挑徽章与文案。 */
  status_key?: string;
  /** `job_item_id` 的别名（任务书里的名字，指向同一个值）。 */
  item_id?: number | null;
  /** `archived_rel_path` 的别名（任务书里的名字，指向同一个值）。 */
  pdf_path?: string | null;
  /** 失败原因的可读说明（服务端有就带，没有就空）。 */
  detail?: string | null;
}

/**
 * 能力 C：Stage-3 确定性批量下 PDF 的长任务状态。
 *
 * Wave 42A 只在**末尾追加**新键，老键一个都没改名——前端按老键读也不会坏。
 */
export interface CnkiStage3Status {
  ok: boolean;
  state: CnkiRunState;
  run_id: string;
  job_id: number | null;
  library_id: string | null;
  total: number;
  completed: number;
  archived: number;
  caj_only: number;
  need_review: number;
  failed: number;
  skipped: number;
  current_index: number;
  current_item: { job_item_id: number; work_key: string; title: string } | null;
  pause_reason: string;
  pause_detail: string;
  delay_min: number;
  delay_max: number;
  items: CnkiStage3ItemResult[];
  error: { code: string; detail: string } | null;
  /* ------------------------------ V4.3.1-W42A 追加 ---------------------- */
  /** 实时步骤：界面据此显示"第几篇卡在哪一步"。 */
  current_step?: string;
  can_pause?: boolean;
  can_resume?: boolean;
  can_stop?: boolean;
}

/* ------------------------------------------------------- V4.3-W40B ------ */

/**
 * `GET /api/pipeline/checkpoint` 的断点摘要。
 *
 * `remaining` 是**条数**（整份待跑记录留在断点文件里，续跑由服务端自己读）。
 */
export interface PipelineCheckpoint {
  job_id: number | null;
  library: string | null;
  total: number;
  completed: number;
  remaining: number;
  state: string;
  reason: string;
  updated_at: string;
  started_at: string;
}

export interface PipelineCheckpointPayload {
  ok: boolean;
  has_checkpoint: boolean;
  checkpoint: PipelineCheckpoint | null;
  state: string;
}

/** `POST /api/pipeline/resume` / `DELETE /api/pipeline/checkpoint` 的响应。 */
export interface PipelineCheckpointAction {
  ok: boolean;
  resumed?: number;
  cleared?: boolean;
  total?: number;
  error?: string;
  detail?: string;
}

/** 一个外部下载器条目（内置预设与自定义项同形）。 */
export interface DownloaderEntry {
  id: string;
  name: string;
  kind: "aria2_rpc" | "cli";
  /** `aria2_rpc` 专用：只接受回环地址。 */
  endpoint: string;
  /** 只填**环境变量名**，绝不存明文密钥。 */
  rpc_secret_env: string;
  executable: string;
  args: string[];
  env: Record<string, string>;
  enabled: boolean;
  builtin: boolean;
  /** 本机探测到的可执行文件（`cli`）；`aria2_rpc` 不探测。 */
  resolved_executable?: string;
  detected?: boolean;
  is_default?: boolean;
}

/** `GET /api/downloaders` 与其余四个动词共用的读视图。 */
export interface DownloadersView {
  ok: boolean;
  enabled: boolean;
  default_id: string;
  min_mb: number;
  downloaders: DownloaderEntry[];
}

/** `POST /api/downloaders/{id}/test`：只探测连通性，绝不发真实下载任务。 */
export interface DownloaderTestResult {
  ok: boolean;
  id?: string;
  kind?: string;
  version?: string;
  enabled_features?: string[];
  executable?: string;
  elapsed_ms?: number;
  error?: string;
  detail?: string;
  /**
   * V4.3.1-W43B：`aria2_rpc` 专用的两个**布尔**探针。
   *
   * 服务端只回布尔、绝不回密钥值。两者组合出三种不同的排查路径：
   * 未配置变量名 / 配了但环境里没读到 / 读到了但被 Motrix 拒绝。
   */
  secret_env_configured?: boolean;
  secret_env_present?: boolean;
}

/* ------------------------------------------------------- V4.3.1-W43B ----
 * 跨库迁移（ADR-0003 审批门）。计划阶段是**纯只读**的：服务端一个文件都不动，
 * 只把"要搬什么、搬到哪、哪些跳过"算清楚；执行阶段必须带 `approved: true`。 */

export interface MigratePlanFile {
  file_id: number;
  src_path: string;
  dst_path: string;
  rel_path: string;
  dst_rel: string;
  action_type: "move" | "skip";
  reason: string;
  size_bytes: number;
  sha256: string;
}

export interface MigratePlanAction {
  work_key: string;
  work_id: number | null;
  title: string;
  source_library_id: string;
  target_library_id: string;
  action_type: "move" | "skip";
  reason: string;
  files: MigratePlanFile[];
}

export interface MigratePlanWarning {
  work_key: string;
  code: string;
  detail: string;
}

/** `POST /api/library/migrate/plan` 的响应（`ok` 由服务端补上）。 */
export interface MigratePlan {
  ok: boolean;
  plan_id: string;
  kind: "migrate";
  created_at: number;
  target_library_id: string;
  target_library_name: string;
  target_root: string;
  library_roots?: Record<string, string>;
  total_works: number;
  movable_works: number;
  skipped_works: number;
  total_files: number;
  total_bytes: number;
  actions: MigratePlanAction[];
  warnings: MigratePlanWarning[];
  plan_sha256: string;
}

/** `POST /api/library/migrate/execute` 的响应。 */
export interface MigrateResult {
  ok: boolean;
  plan_id: string;
  target_library_id: string;
  target_library_name: string;
  migrated_works: number;
  migrated_files: number;
  skipped_works: number;
  failed: number;
  errors: unknown[];
}

/** 迁移计划请求：`work_keys` 与 `job_id` 至少给一个。 */
export interface MigratePlanBody {
  target_library_id: string;
  work_keys?: string[];
  job_id?: number;
}

/** 迁移执行请求：`approved` 必须是字面量 `true`，服务端在最前面就把门关死。 */
export interface MigrateExecuteBody {
  plan_id: string;
  approved: true;
  plan_sha256?: string;
}
