/** 发现与导入：解析结果、会话、裁决、知网三条链路。 */
import type { TaskSnapshot, Tier } from "./common";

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
