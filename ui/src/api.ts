import type {
  AdjudicationPreparePayload,
  AdjudicationResultPayload,
  BibRecordDict,
  DiscoverStartBody,
  DiscoverStartPayload,
  DiscoveryCandidatesPayload,
  FolderPickPayload,
  ImportCandidatesPayload,
  LibraryRemovePayload,
  McpConfigPayload,
  Stage3DismissPayload,
  TaskControlPayload,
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

  constructor(code: string, message: string, status: number) {
    super(message);
    this.code = code;
    this.status = status;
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
    );
  }
  return payload as T;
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
  /** One-click import: metadata + a `CANDIDATE_IMPORT` job, no downloads. */
  importCandidates: (body: {
    library_id: string;
    path?: string;
    payload?: unknown;
    create_job?: boolean;
  }) => request<ImportCandidatesPayload>("POST", "/api/discovery/import-candidates", body),
  /* -------------------------------------------------------- V3.4-W21 ---- */
  /**
   * 只读的 MCP 配置快照：`.mcp.json` 现状 + 可直接粘贴的完整 JSON + 14 个工具摘要。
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
    records: BibRecordDict[];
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
};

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
