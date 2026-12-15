/** 下载与补齐：管道、Stage-3、复核报告、断点。 */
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
  /**
   * V4.4-W48B：实时进度帧（`type: "progress"`）带回的**阶段**与**人话详情**。
   *
   * 快照本身（`GET /api/pipeline/status`）不带这两个键，它们只走 WebSocket 帧；
   * 预取阶段（`stage === "PREFETCH"`）要靠它们才能说出"正在预取 OpenAlex 元数据
   * （120/100）…"，否则续跑大批量时界面看起来像卡死在首条。
   */
  stage?: string;
  detail?: string | null;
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
/**
 * `GET /api/pipeline/temp/status`：便携目录 `temp/` 下载缓存的用量与配额。
 *
 * `review_hold_*` 是**待核实文件**占的那部分——清理永远不碰它们，界面也必须把
 * 这句话说清楚，否则用户会以为点一下按钮就把他刚下回来的 PDF 删了。
 */
export interface PipelineTempStatusPayload {
  ok: boolean;
  usage_bytes: number;
  quota_bytes: number;
  file_count: number;
  active_count: number;
  review_hold_bytes: number;
  review_hold_count: number;
  root: string;
}
/** `POST /api/pipeline/temp/clean`：只清空闲临时缓存；待核实文件与文献库不动。 */
export interface PipelineTempCleanPayload {
  ok: boolean;
  freed_bytes: number;
  removed_count: number;
  usage_bytes: number;
  quota_bytes: number;
  review_hold_bytes: number;
  review_hold_count: number;
}
