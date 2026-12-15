/** 文献库：条目、文件、计划、Zotero、跨库迁移。 */
export interface LibraryEntry {
  id: string;
  name: string;
  root_path: string;
  relocatable?: number;
}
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
/** `POST /api/libraries/plans/open` —— 用系统默认程序打开计划 JSON。 */
export interface PlanOpenResult {
  ok: boolean;
  path: string;
  error?: string;
  detail?: string;
}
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
/**
 * V4.3.2-W47B：`POST /api/libraries/{lib_id}/works/remove` 的响应。
 *
 * 这个接口**只摘数据库里的索引记录**：`unlinked` 是解绑的文件行数，
 * `removed_works` 是彻底失去所有文件引用的作品行数，`disk_touched` 恒为 `false`
 * ——磁盘上的 PDF 一个字节都不会动。`deleted_orphan_work_ids` 是随之清掉的
 * 孤儿作品行，`missing_work_ids` 是请求里本就不存在的 id。
 */
export interface LibraryWorksRemovePayload {
  ok: boolean;
  library_id: string;
  unlinked: number;
  removed_files: number;
  removed_works: number;
  removed_work_ids: number[];
  deleted_orphan_work_ids: number[];
  missing_work_ids: number[];
  disk_touched: false;
}
