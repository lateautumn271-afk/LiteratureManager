import type {
  AdjudicateApplyPayload,
  AdjudicationPreparePayload,
  AdjudicationResultPayload,
  BibRecordDict,
  CnkiCaptureResult,
  CnkiEnrichStatus,
  CnkiStage3Status,
  DiscoverSessionDetailPayload,
  DiscoverSessionLatestPayload,
  DiscoverSessionRowPatchPayload,
  DiscoverSessionRowsPayload,
  DiscoverSessionRowsQuery,
  DiscoverSessionResumePayload,
  DiscoverStartBody,
  DiscoverStartPayload,
  DiscoveryCandidatesPayload,
  DownloaderEntry,
  DownloadersView,
  DownloaderTestResult,
  FolderPickPayload,
  ImportCandidatesPayload,
  LibraryRemovePayload,
  LibraryWorksRemovePayload,
  McpConfigPayload,
  MigrateExecuteBody,
  MigratePlan,
  MigratePlanBody,
  MigrateResult,
  OpenCnkiPayload,
  PipelineCheckpointAction,
  PipelineCheckpointPayload,
  PipelineTempCleanPayload,
  PipelineTempStatusPayload,
  SearchBriefStatusPayload,
  SearchHistoryPayload,
  SearchPromptPayload,
  SearchResultPayload,
  SessionExportDoisPayload,
  SessionSelection,
  Stage3DismissPayload,
  TaskControlPayload,
  UiSettings,
  WebAiCapturePayload,
  WebAiPresetsPayload,
  WebAiSendPayload,
  WebAiWatchSnapshot,
  ZoteroCollectionsPayload,
  ZoteroExportPayload,
  ZoteroImportMissingPayload,
  ZoteroLaunchPayload,
  ZoteroMatchesPayload,
  ZoteroMissingPayload,
  ZoteroPushPayload,
  ZoteroStatusPayload,
} from "./types";

const TOKEN_HEADER = "X-Litman-Token";

export function getToken(): string {
  const meta = document.querySelector('meta[name="litman-token"]');
  return meta?.getAttribute("content") ?? "";
}

export class ApiError extends Error {
  code: string;
  status: number;
  /** V4.4-W37B：409 `E_CNKI_NEED_HUMAN` 带回的暂停原因（login / captcha / …）。 */
  pauseReason: string;
  /**
   * V4.3.1-W43B：错误响应的**完整** JSON 体。
   *
   * 之前只留 `code` / `detail` / `pause_reason`，其余字段一律丢在 `request()` 里。
   * 下载器连接测试的 `secret_env_configured` / `secret_env_present` 就是这样被
   * 丢掉的——而界面要靠这两个布尔区分"没填变量名 / 填了没读到 / 读到了被拒"
   * 三种排查路径。带原始体不引入任何新请求，只是别再把证据扔了。
   */
  payload: Record<string, unknown>;

  constructor(
    code: string,
    message: string,
    status: number,
    pauseReason = "",
    payload: Record<string, unknown> = {},
  ) {
    super(message);
    this.code = code;
    this.status = status;
    this.pauseReason = pauseReason;
    this.payload = payload;
  }

  /** 读一个布尔字段；缺失或类型不对时回 `undefined`（而不是假装是 false）。 */
  flag(name: string): boolean | undefined {
    const value = this.payload[name];
    return typeof value === "boolean" ? value : undefined;
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { [TOKEN_HEADER]: getToken() };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  const response = await fetch(path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    credentials: "omit",
    cache: "no-store",
  });
  let payload: unknown = null;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }
  if (!response.ok) {
    const record = (payload ?? {}) as Record<string, unknown>;
    throw new ApiError(
      String(record.error ?? "E_HTTP"),
      String(record.detail ?? record.error ?? `HTTP ${response.status}`),
      response.status,
      String(record.pause_reason ?? ""),
      record,
    );
  }
  return payload as T;
}

/**
 * 知网两条链路（Stage-3 下 PDF / 会话补查）的状态响应有**两种形状**。
 *
 * - `POST …/start|pause|resume|stop` 回 `{"ok": true, "status": {state, total, …}}`；
 * - `GET  …/status` 直接回平铺的 snapshot。
 *
 * 不解包的话，POST 回来的对象里 `state` / `total` / `completed` 全是 `undefined`，
 * 界面拿到的是「0/0 · 0%」，轮询也不会启动。这里把两种形状归一：外层包了
 * `status` 就拆一层，否则原样返回——两种形态都兼容，以后哪边改了形状也不会炸。
 *
 * 判定要求 `status` **本身是个对象**：逐条结果里的 `items[].status` 是字符串，
 * 平铺 snapshot 顶层也没有 `status` 键，所以不会误拆。
 */
function unwrapCnkiStatus<T>(raw: T | { status?: T }): T {
  if (raw && typeof raw === "object") {
    const inner = (raw as { status?: unknown }).status;
    if (inner && typeof inner === "object") return inner as T;
  }
  return raw as T;
}

/** multipart upload: the browser sets Content-Type (with its boundary) itself. */
async function uploadForm<T>(path: string, form: FormData): Promise<T> {
  const response = await fetch(path, {
    method: "POST",
    headers: { [TOKEN_HEADER]: getToken() },
    body: form,
    credentials: "omit",
    cache: "no-store",
  });
  let payload: unknown = null;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }
  if (!response.ok) {
    const record = (payload ?? {}) as Record<string, unknown>;
    throw new ApiError(
      String(record.error ?? "E_HTTP"),
      String(record.detail ?? record.error ?? `HTTP ${response.status}`),
      response.status,
      String(record.pause_reason ?? ""),
      record,
    );
  }
  return payload as T;
}

export const api = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body?: unknown) => request<T>("POST", path, body ?? {}),
  patch: <T>(path: string, body: unknown) => request<T>("PATCH", path, body),
  /** DELETE 也可以带 body（部分客户端/REST 约定需要）；不带时行为不变。 */
  remove: <T>(path: string, body?: unknown) => request<T>("DELETE", path, body),
  upload: uploadForm,
  /* -------------------------------------------------------- V3.2-W16 ---- */
  /** Detect the agent's `candidates.json` (pass `path` to inspect a specific file). */
  discoveryCandidates: (path?: string) =>
    request<DiscoveryCandidatesPayload>(
      "GET",
      path
        ? `/api/discovery/candidates?path=${encodeURIComponent(path)}`
        : "/api/discovery/candidates",
    ),
  /* -------------------------------------------------------- V3.3-W17 ---- */
  /** Read-only Zotero probe (+ optional snapshot counts). Never copies the DB. */
  zoteroStatus: (includeCounts = false) =>
    request<ZoteroStatusPayload>(
      "GET",
      `/api/zotero/status${includeCounts ? "?include_counts=1" : ""}`,
    ),
  zoteroLaunch: () => request<ZoteroLaunchPayload>("POST", "/api/zotero/launch", {}),
  /** Which of this library's works Zotero already has (DOI, then fingerprint). */
  zoteroMatches: (libraryId: string) =>
    request<ZoteroMatchesPayload>(
      "GET",
      `/api/zotero/matches?library_id=${encodeURIComponent(libraryId)}`,
    ),
  zoteroExport: (body: {
    library_id: string;
    work_ids?: number[];
    format?: "bib" | "ris";
    incremental_only?: boolean;
  }) => request<ZoteroExportPayload>("POST", "/api/zotero/export", body),
  zoteroPush: (body: { library_id: string; work_ids: number[] }) =>
    request<ZoteroPushPayload>("POST", "/api/zotero/push", body),
  /** Hand a validated `zotero://select/…` URI to the OS (server-side whitelist). */
  zoteroOpen: (selectUri: string) =>
    request<{ ok: boolean }>("POST", "/api/zotero/open", { select_uri: selectUri }),
  /* -------------------------------------------------------- V3.3-W18 ---- */
  /** Zotero 的分类树：只读，只为缺 PDF 面板的下拉。 */
  zoteroCollections: () =>
    request<ZoteroCollectionsPayload>("GET", "/api/zotero/collections"),
  /**
   * 反向扫描：Zotero 里有条目、却没有可用本地 PDF 的那些文献。
   * 只读——服务端复制一份快照读完即删，不写 `zotero.sqlite`。
   */
  zoteroMissingPdfs: (collectionKey?: string, limit?: number) => {
    const params = new URLSearchParams();
    if (collectionKey) params.set("collection", collectionKey);
    if (limit) params.set("limit", String(limit));
    const query = params.toString();
    return request<ZoteroMissingPayload>(
      "GET",
      `/api/zotero/missing-pdfs${query ? `?${query}` : ""}`,
    );
  },
  /** 把勾选的缺 PDF 条目导入目标库的下载队列（只写元数据 + 一个 QUEUED 任务）。 */
  zoteroImportMissing: (body: {
    library_id: string;
    item_keys?: string[];
    collection_key?: string;
  }) => request<ZoteroImportMissingPayload>("POST", "/api/zotero/import-missing", body),
  /* -------------------------------------------------------- V3.4-W20 ---- */
  /**
   * 打开系统原生文件夹选择框。
   *
   * 对话框是模态的、可能开很久，所以后端把它丢到工作线程；这里只需要等。
   * `initial_dir` 只是"从哪儿开始"，不存在时后端会忽略它。
   */
  pickFolder: (initialDir?: string) =>
    request<FolderPickPayload>("POST", "/api/system/pick-folder",
      initialDir ? { initial_dir: initialDir } : {}),
  /**
   * 取消登记一个库：只删数据库里的登记与索引，**绝不删硬盘上的 PDF**。
   *
   * `reassign_children: true` 同时是两件事——把落在子库目录下的文件改归子库，
   * 以及服务端要求的"人工已确认"信号。不传 `force`：这个按钮不打算跳过任何
   * 安全闸门，只想把该说的话说清楚。
   */
  removeLibrary: (libraryId: string, body?: { force?: boolean; reassign_children?: boolean }) =>
    request<LibraryRemovePayload>(
      "DELETE", `/api/libraries/${encodeURIComponent(libraryId)}`,
      { reassign_children: true, ...(body ?? {}) }),
  /**
   * V4.3.2-W47B：从一个库里摘掉若干文献记录——**只删数据库索引，绝不删磁盘文件**。
   *
   * 与 `removeLibrary` 的区别是粒度：那个注销整座库，这个只解绑选中的作品。
   * 响应里的 `disk_touched` 恒为 `false`，界面必须把这句话原样告诉用户。
   */
  removeLibraryWorks: (libId: string, workIds: number[]) =>
    request<LibraryWorksRemovePayload>(
      "POST", `/api/libraries/${encodeURIComponent(libId)}/works/remove`,
      { work_ids: workIds }),
  /** One-click import: metadata + a `CANDIDATE_IMPORT` job, no downloads. */
  importCandidates: (body: {
    library_id: string;
    path?: string;
    payload?: unknown;
    create_job?: boolean;
  }) => request<ImportCandidatesPayload>("POST", "/api/discovery/import-candidates", body),
  /* -------------------------------------------------------- V3.4-W21 ---- */
  /**
   * 只读的 MCP 配置快照：`.mcp.json` 现状 + 可直接粘贴的完整 JSON + 17 个工具摘要。
   * 服务端不写文件——写入口只有终端启动时的非破坏性合并。
   */
  mcpConfig: () => request<McpConfigPayload>("GET", "/api/mcp/config"),
  /* -------------------------------------------------------- V3.5-W23 ---- */
  /**
   * 把发现任务变成后端长任务：立即返回 202 + 快照，进度走 SSE。
   *
   * 单文件、多路径、目录扫描、粘贴文本共用这一个入口——批量的上限、合并与
   * 去重都在服务端做，前端只负责"选了哪些"。
   */
  discoverStart: (body: DiscoverStartBody) =>
    request<DiscoverStartPayload>("POST", "/api/discover/start", body),
  /** 多文件上传走 multipart：每个文件一个 `file` 字段。 */
  discoverStartUpload: (form: FormData) =>
    uploadForm<DiscoverStartPayload>("/api/discover/start", form),
  /** 冻结一个可暂停的任务；已暂停或已结束都是 200，不是错误。 */
  pauseTask: (taskId: string) =>
    request<TaskControlPayload>(
      "POST",
      `/api/tasks/${encodeURIComponent(taskId)}/pause`,
      {},
    ),
  resumeTask: (taskId: string) =>
    request<TaskControlPayload>(
      "POST",
      `/api/tasks/${encodeURIComponent(taskId)}/resume`,
      {},
    ),
  /** 中止：任务自己决定在下一个检查点停下，已完成的条目会保留。 */
  cancelTask: (taskId: string) =>
    request<TaskControlPayload>(
      "POST",
      `/api/tasks/${encodeURIComponent(taskId)}/cancel`,
      {},
    ),
  /* -------------------------------------------------------- V3.5-W24 ---- */
  /**
   * 把待核实条目写成一份裁决批次（`lm.adjudicate_request.v1`），并取回一段
   * 可直接送进侧栏的提示词。只落 `staging_discovery/` 一个文件：不开库、不联网。
   *
   * V4.0-W26：`exclude_row_ids` 是游标——已经裁决过（含被拒/被拦）的行号。
   * 服务端也会按 `adjudication_verdict` 自查一遍，两道路径互为兜底。
   */
  adjudicatePrepare: (body: {
    records?: BibRecordDict[];
    session_id?: string;
    source_name?: string;
    anchors?: string[];
    enrich_abstracts?: boolean;
    abstract_budget?: number;
    exclude_row_ids?: string[];
  }) =>
    request<AdjudicationPreparePayload>(
      "POST",
      "/api/discover/adjudicate/prepare",
      body,
    ),
  /** 轮询裁决结果；Agent 还没提交时是 `found: false`，不是错误。 */
  adjudicateResult: (batchId?: string) =>
    request<AdjudicationResultPayload>(
      "GET",
      `/api/discover/adjudicate/result${
        batchId ? `?batch_id=${encodeURIComponent(batchId)}` : ""
      }`,
    ),
  /** 校验并落盘：ADR-0002 的硬门全在服务端，前端拿到的就是最终结论。 */
  adjudicateSubmit: (body: { batch_id: string; decisions: unknown[] }) =>
    request<AdjudicationResultPayload>(
      "POST",
      "/api/discover/adjudicate/submit",
      body,
    ),
  /* -------------------------------------------------------- V4.3-W34 ---- */
  /**
   * 页面重开时"上次那批还在不在"。`found: false` 是正常状态（还没跑过批量）。
   *
   * 这是"刷新不丢结果"的唯一入口：会话在 `sessions.sqlite3` 里，浏览器内存
   * 丢了它也还在。
   */
  discoverSessionLatest: () =>
    request<DiscoverSessionLatestPayload>("GET", "/api/discover/sessions/latest"),
  discoverSession: (sessionId: string) =>
    request<DiscoverSessionDetailPayload>(
      "GET",
      `/api/discover/sessions/${encodeURIComponent(sessionId)}`,
    ),
  /**
   * 服务端筛选 + 搜索 + 分页：大结果的分发口。
   *
   * 任务 result 里只内联前 500 条，剩下的（以及筛选后的任意视图）都从这里按需取，
   * `limit` 上限 1000。
   */
  discoverSessionRows: (sessionId: string, query: DiscoverSessionRowsQuery = {}) => {
    const params = new URLSearchParams();
    for (const key of [
      "status", "tier", "source", "q", "adjudication",
      /* V4.5 Wave 55：检索会话的立场与质量软过滤（空值前端已过滤，不传）。 */
      "stance", "quality_filter",
    ] as const) {
      const value = query[key];
      if (value) params.set(key, String(value));
    }
    if (query.only_with_doi) params.set("only_with_doi", "1");
    /* V4.4-W35B：中文无 DOI 文献也该出现在队列预览里——服务端按 `is_queueable`
       精确判定，`only_with_doi` 留着只是兼容旧调用方。 */
    if (query.only_queueable) params.set("only_queueable", "1");
    if (query.offset) params.set("offset", String(query.offset));
    if (query.limit) params.set("limit", String(query.limit));
    const tail = params.toString();
    return request<DiscoverSessionRowsPayload>(
      "GET",
      `/api/discover/sessions/${encodeURIComponent(sessionId)}/rows${tail ? `?${tail}` : ""}`,
    );
  },
  /**
   * 人工确认 / 改行直接落库。
   *
   * 以前这一步只活在前端内存里，刷新一次就回到原样；现在 `counts` 由服务端
   * 当场重算回传，前端不自己算。
   */
  patchSessionRow: (sessionId: string, rowId: string, patch: Record<string, unknown>) =>
    request<DiscoverSessionRowPatchPayload>(
      "PATCH",
      `/api/discover/sessions/${encodeURIComponent(sessionId)}/rows/${encodeURIComponent(rowId)}`,
      patch,
    ),
  /** 只跑剩下的 `pending` 文件：中途暂停/取消/重启之后接着解析。 */
  resumeSession: (sessionId: string, includeFailed = false) =>
    request<DiscoverSessionResumePayload>(
      "POST",
      `/api/discover/sessions/${encodeURIComponent(sessionId)}/resume`,
      { include_failed: includeFailed },
    ),
  /**
   * 去重保序的完整 DOI 列表。
   *
   * 大队列里前端只有一张虚拟列表、没有全量记录——这条接口在库里筛、在库里排序，
   * 只回一列字符串，所以 5,000 条也能一次复制全。
   */
  exportSessionDois: (sessionId: string, selection: SessionSelection) =>
    request<SessionExportDoisPayload>(
      "POST",
      `/api/discover/sessions/${encodeURIComponent(sessionId)}/export-dois`,
      { selection },
    ),
  /**
   * 裁决结果原子写回会话库。
   *
   * `found: false` 是正常状态：Agent 还在读批次。
   */
  adjudicateApply: (sessionId: string, batchId?: string) =>
    request<AdjudicateApplyPayload>(
      "POST",
      "/api/discover/adjudicate/apply",
      batchId ? { session_id: sessionId, batch_id: batchId } : { session_id: sessionId },
    ),
  /* -------------------------------------------------------- V4.5-W55 ----
   * 一框式文献全景检索（Wave 54 后端 `/api/discover/search/*` 全套封装）。
   * 全部只连本机回环；不绕过验证码、不写 Zotero、不碰影子库。 */
  discoverSearchQuick: (body: Record<string, unknown>) =>
    request<SearchResultPayload>("POST", "/api/discover/search/quick", body),
  discoverSearchQuickTask: (taskId: string) =>
    request<SearchResultPayload>(
      "GET",
      `/api/discover/search/quick/${encodeURIComponent(taskId)}`,
    ),
  discoverSearchPrompt: (body: Record<string, unknown>) =>
    request<SearchPromptPayload>("POST", "/api/discover/search/prompt", body),
  discoverSearchBriefStatus: (briefId: string) =>
    request<SearchBriefStatusPayload>(
      "GET",
      `/api/discover/search/brief/status?brief_id=${encodeURIComponent(briefId)}`,
    ),
  discoverSearchImportAi: (body: Record<string, unknown>) =>
    request<SearchResultPayload>("POST", "/api/discover/search/import-ai", body),
  discoverSearchWebAiSend: (body: Record<string, unknown>) =>
    request<WebAiSendPayload>("POST", "/api/discover/search/web-ai/send", body),
  discoverSearchWebAiCapture: (body: Record<string, unknown>) =>
    request<WebAiCapturePayload>("POST", "/api/discover/search/web-ai/capture", body),
  discoverSearchWebAiStatus: () =>
    request<WebAiWatchSnapshot>("GET", "/api/discover/search/web-ai/status"),
  discoverSearchWebAiCancel: () =>
    request<WebAiWatchSnapshot>("POST", "/api/discover/search/web-ai/cancel", {}),
  discoverSearchPresets: () =>
    request<WebAiPresetsPayload>("GET", "/api/discover/search/web-ai/presets"),
  discoverSearchSavePresets: (body: { sites: unknown[]; default_id?: string }) =>
    request<WebAiPresetsPayload>("PUT", "/api/discover/search/web-ai/presets", body),
  discoverSearchHistory: (limit = 20) =>
    request<SearchHistoryPayload>(
      "GET",
      `/api/discover/search/history?limit=${encodeURIComponent(String(limit))}`,
    ),
  discoverSearchOpenCnki: (body: Record<string, unknown>) =>
    request<OpenCnkiPayload>("POST", "/api/discover/search/open-cnki", body),
  /* -------------------------------------------------------- V3.6-W25 ---- */
  /**
   * 把 Stage-3 未完成条目标记为“放弃”（`SKIPPED`）。
   *
   * 只写 `job_items.state`：不碰 `works`、不碰硬盘上的 PDF。三种形状共用这一条
   * 路由——逐行/勾选传 `job_item_ids`，按标识符传 `dois`，整批清空传
   * `dismiss_all`。三者都空时服务端回 400 `E_BAD_INPUT`，所以这里绝不允许发出
   * 一个“什么都不选”的空请求。
   */
  dismissUnresolved: (body: {
    job_id?: number | string | null;
    job_item_ids?: number[];
    dois?: string[];
    dismiss_all?: boolean;
  }) => request<Stage3DismissPayload>("POST", "/api/stage3/unresolved/dismiss", body),
  /* -------------------------------------------------------- V4.4-W37B ----
   * 知网 Chrome :9333 确定性 CDP。三条链路都**不检索**：读的是用户已经打开的
   * 那一页，下的是已经入队的条目。`PAUSED_NEED_HUMAN` 走 409，`pauseReason`
   * 由 `ApiError` 带回来，界面据此提示"该你上一步了"。 */
  /** 能力 A：把当前知网标签页读成一个发现会话。 */
  captureCnkiTab: (body: { max_pages?: number; port?: number } = {}) =>
    request<CnkiCaptureResult>("POST", "/api/discover/cnki/capture", body),
  /** 能力 B：按需补查知网元数据（`row_ids` 省略即整会话）。 */
  startCnkiEnrich: (
    sessionId: string,
    body: { row_ids?: string[]; delay_min?: number; delay_max?: number } = {},
  ) =>
    request<CnkiEnrichStatus>(
      "POST",
      `/api/discover/sessions/${encodeURIComponent(sessionId)}/enrich-cnki`,
      body,
    ).then(unwrapCnkiStatus),
  resumeCnkiEnrich: (sessionId: string) =>
    request<CnkiEnrichStatus>(
      "POST",
      `/api/discover/sessions/${encodeURIComponent(sessionId)}/enrich-cnki/resume`,
      {},
    ).then(unwrapCnkiStatus),
  stopCnkiEnrich: (sessionId: string) =>
    request<CnkiEnrichStatus>(
      "POST",
      `/api/discover/sessions/${encodeURIComponent(sessionId)}/enrich-cnki/stop`,
      {},
    ).then(unwrapCnkiStatus),
  getCnkiEnrichStatus: (sessionId: string) =>
    request<CnkiEnrichStatus>(
      "GET",
      `/api/discover/sessions/${encodeURIComponent(sessionId)}/enrich-cnki/status`,
    ).then(unwrapCnkiStatus),
  /** 能力 C：Stage-3 串行下 PDF 并归档（`job_item_ids` 省略即整批知网候选）。 */
  startStage3Cnki: (
    body: {
      job_id?: number;
      library_id?: string;
      job_item_ids?: number[];
      delay_min?: number;
      delay_max?: number;
    } = {},
  ) =>
    request<CnkiStage3Status>("POST", "/api/stage3/cnki/start", body).then(unwrapCnkiStatus),
  resumeStage3Cnki: () =>
    request<CnkiStage3Status>("POST", "/api/stage3/cnki/resume", {}).then(unwrapCnkiStatus),
  /** V4.3.1-W42A：用户主动暂停，落 `PAUSED`（与"等你过验证码"分开）。 */
  pauseStage3Cnki: () =>
    request<CnkiStage3Status>("POST", "/api/stage3/cnki/pause", {}).then(unwrapCnkiStatus),
  stopStage3Cnki: () =>
    request<CnkiStage3Status>("POST", "/api/stage3/cnki/stop", {}).then(unwrapCnkiStatus),
  getStage3CnkiStatus: () =>
    request<CnkiStage3Status>("GET", "/api/stage3/cnki/status").then(unwrapCnkiStatus),
  /* -------------------------------------------------------- V4.4-W48B ---- */
  /** 便携目录 `temp/` 下载缓存的用量 / 配额 / 待核实占用（只读）。 */
  pipelineTempStatus: () =>
    request<PipelineTempStatusPayload>("GET", "/api/pipeline/temp/status"),
  /**
   * 一键清理**空闲**临时下载缓存。
   *
   * 只动 `temp/` 里已经不再使用的分片与 `.part`；待核实文件（`review_hold_*`）与
   * 文献库里的 PDF 一个字节都不碰。运行中服务端会回 409 `E_PIPELINE_BUSY`。
   */
  cleanPipelineTemp: () =>
    request<PipelineTempCleanPayload>("POST", "/api/pipeline/temp/clean", {}),
};

/* ---------------------------------------------------------- V4.3-W40B ----
 * 跨重启断点（Stage-2）与外部下载器注册表。
 *
 * 这两组都走独立的具名函数而不是塞进 `api` 对象：断点续跑只在「下载与补齐」页
 * 用一次，下载器只在设置页用一次，具名导出让调用点的意图一眼可读。 */

export function getPipelineCheckpoint(): Promise<PipelineCheckpointPayload> {
  return request<PipelineCheckpointPayload>("GET", "/api/pipeline/checkpoint");
}

/** 202：已按断点重排剩余条目；409 `E_PIPELINE_BUSY` / 404 `E_NO_CHECKPOINT` 走 ApiError。 */
export function resumePipelineCheckpoint(): Promise<PipelineCheckpointAction> {
  return request<PipelineCheckpointAction>("POST", "/api/pipeline/resume", {});
}

/** 只删断点文件，不删任何记录。 */
export function clearPipelineCheckpoint(): Promise<PipelineCheckpointAction> {
  return request<PipelineCheckpointAction>("DELETE", "/api/pipeline/checkpoint");
}

export function listDownloaders(): Promise<DownloadersView> {
  return request<DownloadersView>("GET", "/api/downloaders");
}

/** 新增自定义项或覆盖内置预设；`make_default` 同时把它设为默认。 */
export function upsertDownloader(
  downloader: Partial<DownloaderEntry> & { id: string },
  makeDefault = false,
): Promise<DownloadersView> {
  return request<DownloadersView>("POST", "/api/downloaders", {
    downloader,
    make_default: makeDefault,
  });
}

export function setDefaultDownloader(id: string): Promise<DownloadersView> {
  return request<DownloadersView>("POST", "/api/downloaders/default", { id });
}

/** 内置预设删不掉：服务端回 409 `E_DOWNLOADER_BUILTIN`。 */
export function deleteDownloader(id: string): Promise<DownloadersView> {
  return request<DownloadersView>("DELETE", `/api/downloaders/${encodeURIComponent(id)}`);
}

/**
 * 连通性自测。**失败也是 HTTP 400**，所以这里会抛 `ApiError`——调用方要用
 * `catch` 读 `code` / `message`，而不是判断返回值里的 `ok`。
 */
export function testDownloader(id: string): Promise<DownloaderTestResult> {
  return request<DownloaderTestResult>(
    "POST",
    `/api/downloaders/${encodeURIComponent(id)}/test`,
    {},
  );
}

/* ---------------------------------------------------------- V4.3.1-W43B ----
 * 跨库迁移（ADR-0003）与布局持久化。
 *
 * 迁移必须走"先 plan 再 execute"：plan 是只读的，一个文件都不动；execute 的
 * `approved` 是字面量 `true`，服务端在读计划文件之前就把门关死了。 */

/** 只读算计划：`work_keys` 与 `job_id` 至少给一个，否则服务端回 `E_PLAN_EMPTY`。 */
export function planLibraryMigrate(body: MigratePlanBody): Promise<MigratePlan> {
  return request<MigratePlan>("POST", "/api/library/migrate/plan", body);
}

/** 审批之后才真正搬文件；`plan_sha256` 让服务端能发现计划被手改过。 */
export function executeLibraryMigrate(body: MigrateExecuteBody): Promise<MigrateResult> {
  return request<MigrateResult>("POST", "/api/library/migrate/execute", body);
}

/** `GET /api/settings/ui` 的读视图。 */
export function getUiSettings(): Promise<{ ok: boolean; settings: UiSettings }> {
  return request<{ ok: boolean; settings: UiSettings }>("GET", "/api/settings/ui");
}

/**
 * 局部写 UI 设置：只发一个键，**绝不整份覆盖**。
 *
 * 布局与终端尺寸是按页面/按面板分别存的，谁后写谁覆盖别人的话，两个面板同时
 * 拖一下就会互相吃掉。所以每个写入点只 PATCH 自己那一个键。
 */
export function patchUiSetting<K extends keyof UiSettings>(
  key: K,
  value: UiSettings[K],
): Promise<{ ok: boolean; settings: UiSettings }> {
  return request<{ ok: boolean; settings: UiSettings }>("PATCH", "/api/settings/ui", {
    [key]: value,
  });
}

export function wsUrl(path: string): string {
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  const separator = path.includes("?") ? "&" : "?";
  return `${scheme}://${location.host}${path}${separator}token=${encodeURIComponent(getToken())}`;
}

/* ------------------------------------------------------------ V3.1-W12 ---- */

export type TaskEventName = "progress" | "done" | "cancelled" | "error";

export interface TaskStreamHandlers {
  onEvent?: (event: TaskEventName, snapshot: unknown) => void;
  /** 流被服务端关闭或整理完毕；不再有任何后续事件。 */
  onClose?: () => void;
  /** 网络层失败（含 403 / 404）。`AbortError` 不会走到这里。 */
  onError?: (error: unknown) => void;
}

/**
 * 消费 ``GET /api/tasks/{id}/events``。
 *
 * `EventSource` 不能带自定义 header，而把会话 token 放进 query string 就是
 * "token 落进日志"的经典方式（见 ``task_runner`` 模块头的说明）。所以这里用
 * ``fetch()`` + ``ReadableStream`` 手工解析 SSE 帧：
 *
 * * 空行是帧分隔符；以 ``:`` 开头的是心跳注释，直接丢；
 * * 同一个帧里的 ``event:`` / ``data:`` 可以多行，``data`` 用 ``\n`` 拼接；
 * * ``AbortController`` 是可取消的——组件卸载时必须真的断开，否则服务端会
 *   一直轮询到任务结束。
 *
 * 返回一个断开函数（等价于 ``controller.abort()``）。
 */
export function streamTask(taskId: string, handlers: TaskStreamHandlers): () => void {
  const controller = new AbortController();
  const path = `/api/tasks/${encodeURIComponent(taskId)}/events`;

  const run = async () => {
    const response = await fetch(path, {
      method: "GET",
      headers: { [TOKEN_HEADER]: getToken(), Accept: "text/event-stream" },
      credentials: "omit",
      cache: "no-store",
      signal: controller.signal,
    });
    if (!response.ok || !response.body) {
      throw new ApiError("E_TASK_STREAM", `HTTP ${response.status}`, response.status);
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      // 只处理完整帧：最后一段可能是半帧，留给下一次读取。
      let split = buffer.indexOf("\n\n");
      while (split !== -1) {
        const frame = buffer.slice(0, split);
        buffer = buffer.slice(split + 2);
        dispatchFrame(frame, handlers);
        split = buffer.indexOf("\n\n");
      }
    }
    handlers.onClose?.();
  };

  void run().catch((error) => {
    if ((error as { name?: string })?.name === "AbortError") return;
    handlers.onError?.(error);
  });

  return () => controller.abort();
}

function dispatchFrame(frame: string, handlers: TaskStreamHandlers): void {
  let event: TaskEventName = "progress";
  const data: string[] = [];
  for (const line of frame.split("\n")) {
    if (!line || line.startsWith(":")) continue;
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    const raw = colon === -1 ? "" : line.slice(colon + 1);
    const value = raw.startsWith(" ") ? raw.slice(1) : raw;
    if (field === "event") {
      event = (value || "progress") as TaskEventName;
    } else if (field === "data") {
      data.push(value);
    }
  }
  if (!data.length) return;
  try {
    handlers.onEvent?.(event, JSON.parse(data.join("\n")));
  } catch {
    /* 一个坏帧不该断掉整条流 */
  }
}
