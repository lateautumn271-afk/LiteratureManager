import { Fragment, memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ChevronRight,
  Chrome,
  ClipboardCopy,
  Copy,
  Download,
  Eraser,
  FileDown,
  Hammer,
  ListX,
  Pause,
  Pin,
  Play,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Square,
  Wrench,
} from "lucide-react";
import { api, clearPipelineCheckpoint, getPipelineCheckpoint, resumePipelineCheckpoint, wsUrl } from "../api";
import ActivityBar from "../components/ActivityBar";
import { ContextMenu, copyText, useContextMenu, type MenuItem } from "../components/ContextMenu";
import EmptyState from "../components/EmptyState";
import { useLayoutSlot } from "../components/LayoutRegistry";
import ModuleGrid, { type GridHandle, type GridPreset } from "../components/ModuleGrid";
import MigrateLibraryModal from "../components/MigrateLibraryModal";
import PopoverMenu from "../components/PopoverMenu";
import VirtualRows from "../components/VirtualRows";
import { playSound } from "../sound";
import type {
  BibRecordDict,
  CnkiStage3Status,
  LibraryEntry,
  PipelineAttempt,
  PipelineCheckpoint,
  PipelineSnapshot,
  PipelineTempStatusPayload,
  SessionQueueHandoff,
  Stage3DismissPayload,
  Stage3ExportPayload,
  Stage3ImportPayload,
  Stage3Payload,
  Stage3ResumePayload,
} from "../types";
import { useT } from "../i18n";
import useMultiSelect from "../hooks/useMultiSelect";
import { CNKI_PAUSE_LABEL, identifierBadge, isCnkiCandidateItem, isRealDoi, recordDegreeLabel, recordIdentifierBadge } from "../lib/workKey";

interface Props {
  queue: BibRecordDict[];
  /** V4.3-W34：会话队列（与 `queue` 互斥，App 保证同一时刻只有一个非空）。 */
  sessionQueue: SessionQueueHandoff | null;
  /** 两种队列的合计条数：会话队列用服务端 `totalCount`，不是预览行数。 */
  queuedCount: number;
  onConsumed: () => void;
  onRemoveQueued: (index: number) => void;
  /** 会话队列按 `row_id` 移出：App 改的是 `selection`，不是内存数组。 */
  onRemoveSessionRow: (rowId: string) => void;
  /** 「加载更多预览」拉回来的行交给 App 统一持有，去重也在那儿做。 */
  onAppendSessionPreview: (rows: BibRecordDict[]) => void;
  onClearQueue: () => void;
  onSendPrompt: (prompt: string) => Promise<void>;
  onNotice: (text: string) => void;
  onOverviewRefresh: () => void;
  libraryCount: number;
  onOpenLibrary: () => void;
  onOpenHelp: (anchor: string) => void;
  /**
   * V4.3.1-W43B：**下载目标文献库**由 App 统一持有。
   *
   * 「发现与导入」的「送入下载队列」与本页的「开始下载」都要用到它，两页各存一份
   * 必然漂移。默认是空串 `""`——绝不默默选中第一个库，那正是"下错库"的根因。
   */
  targetLibraryId: string;
  onTargetLibraryChange: (id: string) => void;
}

const COUNT_LABELS: Array<[string, string]> = [
  ["archived_new", "新归档"],
  ["short_circuited_existing", "本库复用"],
  ["short_circuited_copied", "跨库复用"],
  ["need_approval", "待审批"],
  ["failed", "失败"],
  ["remaining", "剩余"],
];

const STATUS_TEXT: Record<string, string> = {
  archived_new: "归档",
  short_circuited_existing: "复用",
  short_circuited_copied: "跨库",
  need_approval: "审批",
  failed: "失败",
  queued_offline: "离线",
  not_found: "未找到",
  review: "待核实",
};

/** 统计点的语义：只有"进去了 / 卡住了 / 没了"三种需要一眼分辨。 */
const COUNT_TONE: Record<string, string> = {
  archived_new: "ok",
  short_circuited_existing: "ok",
  short_circuited_copied: "ok",
  need_approval: "warn",
  failed: "err",
};

/* V4.2-W31B：错误码 → 一句人话。

   原来 Stage-2 表格只有 DOI / 状态 / 阶段 / 标题四列，标题格写的是
   `{item.title || item.detail}`——只要有标题，失败原因就完全看不见。用户看到
   一整屏「失败」却无从判断"是对方不让下，还是我这边网络坏了"。

   这里只做**翻译**，不做判断：码不在表里就原样显示，后端新增错误码时界面不会
   变成空白，而是退回裸码（仍然比什么都不显示强）。 */
const ERROR_LABEL: Record<string, string> = {
  FORBIDDEN: "拒绝访问 (403)",
  CAPTCHA_REQUIRED: "需人工验证码",
  HTML_NOT_PDF: "返回网页非 PDF",
  NO_OA_CANDIDATE: "无开放获取源",
  NO_CANDIDATE: "无可用下载源",
  NOT_FOUND: "未收录 (404)",
  RATE_LIMITED: "接口限流 (429)",
  TRANSPORT_ERROR: "网络传输错误",
  TIMEOUT: "请求超时",
  INVALID_PDF: "PDF 校验失败",
  NEED_REVIEW: "已下载待核实",
  /** V4.4-W37B：知网只给 CAJ——不是网络失败，是"这篇得人工下"。 */
  CAJ_ONLY: "仅 CAJ（需人工）",
  /** V4.3-W38A：这个源在冷却期，本次一个请求都没发（不是失败）。 */
  COOLDOWN_SKIPPED: "源冷却跳过",
};

/** V4.3-W39A：下载通道 → 一句人话（`external:<id>` 由调用点单独拼）。 */
const CHANNEL_LABEL: Record<string, string> = {
  builtin_segmented: "内置分片",
  builtin_single: "内置单流",
};

const EXTERNAL_CHANNEL_PREFIX = "external:";

/**
 * V4.4-W48B：字节 → MiB，保留 1 位小数。
 *
 * 配额默认 1024 MiB、缓存常常是几百 MiB 的零头：只给整数的话，"已用 0 / 配额 1024"
 * 会让用户以为按钮没生效，给一位小数才看得出清理确实腾出了空间。
 */
function toMib(bytes: number): string {
  const value = Number.isFinite(bytes) ? Math.max(0, bytes) : 0;
  return (value / 1048576).toFixed(1);
}

/**
 * V4.3.1-W43B：`snapshot()["current_step"]` → 一句人话。
 *
 * 原来只有"RUNNING / PAUSED_NEED_HUMAN"两个状态，用户看到的永远是"在跑"，却不知道
 * 卡在定位详情页、等渲染、还是等 PDF 落盘。服务端把步骤拆成了 11 个值，界面照着显示
 * 就行；不在表里的值原样回退裸串（新增步骤时界面不会变空白）。
 */
const CNKI_STEP_LABEL: Record<string, string> = {
  idle: "空闲",
  locating: "正在定位详情页",
  waiting_render: "等待页面渲染",
  clicking_pdf: "点击下载 PDF",
  waiting_download: "等待 PDF 落盘",
  archiving: "正在校验归档",
  waiting_interval: "礼貌等待下一篇",
  paused: "已暂停",
  paused_need_human: "等待人工处理验证码/登录",
  stopped: "已停止",
  done: "已结束",
};

/** `items[].status_key` → 徽章文案。 */
const CNKI_ITEM_LABEL: Record<string, string> = {
  pending: "待处理",
  running: "处理中",
  archived: "已归档",
  failed: "失败",
  skipped: "已跳过",
  paused: "已暂停，可继续",
  paused_need_human: "需人工处理",
  stopped: "已停止",
};

/**
 * 一条尝试的下载通道。
 *
 * 顺序是刻意的：`channel` 字段最准；否则从 `detail` 里捞——服务端把
 * `channel=…` 写进 `source_attempts.candidate_json` 的 detail，而状态快照默认
 * 不回传它，所以这里对"没有就是没有"必须容错，绝不能因为读不到就编一个。
 */
function attemptChannel(attempt: PipelineAttempt, itemDetail?: string | null): string {
  const direct = String(attempt.channel ?? "").trim();
  if (direct) return direct;
  for (const raw of [attempt.detail ?? "", itemDetail ?? ""]) {
    const match = /channel=([^\s]+)/.exec(String(raw));
    if (match) return match[1];
  }
  return "";
}

/** 一次尝试算成功还是失败：`error_type` 为空即视为成功。 */
function attemptTone(errorType: string | null | undefined): string {
  return errorType ? "warn" : "ok";
}

const PRESETS: GridPreset[] = [
  {
    id: "balanced",
    label: "均衡",
    hint: "上控 · 中 Stage-2 · 下 Stage-3",
    /* V4.1-W29：Stage-2 是自适应高度单元，默认 h 只影响编辑态的跨度预览，
       真正的高度由内容决定。h: 1 让编辑态也不至于把它画成三层楼。 */
    sizes: { control: { w: 12, h: 1 }, stage2: { w: 12, h: 1 }, stage3: { w: 12, h: 4 } },
  },
  {
    id: "split",
    label: "宽屏分栏",
    hint: "顶控 + 左 Stage-2 5 · 右 Stage-3 7",
    sizes: { control: { w: 12, h: 1 }, stage2: { w: 5, h: 1 }, stage3: { w: 7, h: 6 } },
  },
  {
    id: "stage3",
    label: "补齐优先",
    hint: "顶栏精简，Stage-3 占主视野",
    sizes: { control: { w: 12, h: 1 }, stage2: { w: 12, h: 1 }, stage3: { w: 12, h: 6 } },
  },
];

/* V4.3-W33B：待下载队列抽成 `React.memo` 子组件 + 虚拟滚动。
 *
 * 两个原因必须拆出去：
 *  1. Stage-2 的 WebSocket 每秒推一次进度，`AcquirePage` 整棵重渲染。队列有
 *     1,500 条时，那 1,500 行就是每秒一次的全量 diff——而它们一个字节都没变。
 *     `memo` 之后队列只在 `queue` 引用真的变了才重渲染。
 *  2. 即使重渲染，也不该真的画 1,500 行。`VirtualRows` 让真实 DOM 恒定在
 *     二三十行，滚动与列宽对齐全部沿用原生 `<table>`。 */
/**
 * V4.4-W35B：标识列。
 *
 * 三个来源都是同一个问题——`doi` 位上可能是真 DOI，也可能是 `cnki:…` / `fp:…`
 * 这类平台键：真 DOI 原样显示，平台键显示紧凑徽章、完整键进 tooltip，没有就
 * 老老实实给一个 `—`（不再出现"有行、有题名、标识列却是空的"）。
 */
interface IdentifierCellProps {
  /** Stage-2 / Stage-3 的 `doi` 位，或队列预览行的 `record.doi`。 */
  value?: string | null;
  /** 队列预览行：给整条记录时优先走 `recordIdentifierBadge`（含平台标识与学位）。 */
  record?: BibRecordDict;
  t: (key: string, vars?: Record<string, string | number>) => string;
}

function IdentifierCell({ value, record, t }: IdentifierCellProps) {
  const text = String(value ?? "").trim();
  const badge = record ? recordIdentifierBadge(record, t) : identifierBadge(text, t);
  const degree = record ? recordDegreeLabel(record, t) : null;
  return (
    <>
      {text ? text : badge ? (
        <span className="badge id-badge" title={badge.title}>{badge.label}</span>
      ) : "—"}
      {degree ? (
        <span className="badge degree-badge" title={record?.institution ?? ""}>{degree}</span>
      ) : null}
    </>
  );
}

interface QueuePreviewProps {
  queue: BibRecordDict[];
  doisCount: number;
  onCopyDois: () => void;
  onRemoveQueued: (index: number) => void;
  onClearQueue: () => void;
}

const QueuePreviewCard = memo(function QueuePreviewCard({
  queue,
  doisCount,
  onCopyDois,
  onRemoveQueued,
  onClearQueue,
}: QueuePreviewProps) {
  const t = useT();
  const wrapRef = useRef<HTMLDivElement>(null);
  /** 带上原始下标：移除按钮要按**队列**下标删，不是按可见行删。 */
  const rows = useMemo(
    () => queue.map((record, index) => ({ record, index })),
    [queue],
  );
  return (
    <div className="queue-preview" data-testid="download-queue">
      <div className="queue-head">
        <span className="card-title">{t("待下载队列（{n} 条）", { n: queue.length })}</span>
        <span className="queue-hint">
          {t("已就绪，点击上方「开始下载」启动 Stage-2 自动下载")}
        </span>
        <span className="spacer" />
        <button
          className="btn"
          disabled={!doisCount}
          title={t("复制 DOI 列表")}
          onClick={onCopyDois}
        >
          <Copy size={13} /> {t("复制 DOI")}
        </button>
        <button className="btn" onClick={onClearQueue}>
          {t("清空队列")}
        </button>
      </div>
      <div className="table-wrap" ref={wrapRef}>
        <table className="table">
          <thead>
            <tr>
              <th>DOI</th>
              <th>{t("标题")}</th>
              <th className="c-year">{t("年份")}</th>
              <th className="c-act" aria-label={t("移除")} />
            </tr>
          </thead>
          <tbody>
            <VirtualRows
              items={rows}
              scrollContainerRef={wrapRef}
              colSpan={4}
              rowHeight={36}
              renderRow={({ record, index }) => (
                <tr key={`${record.doi ?? record.work_key ?? "row"}-${index}`}>
                  <td className="mono ellip" title={record.doi ?? record.work_key ?? ""}>
                    <IdentifierCell value={record.doi} record={record} t={t} />
                  </td>
                  <td className="ellip c-title" title={record.title ?? record.raw_citation ?? ""}>
                    {record.title || record.raw_citation || "—"}
                  </td>
                  <td className="c-year mono">{record.year ?? "—"}</td>
                  <td className="c-act">
                    <button
                      className="queue-remove"
                      title={t("从队列移除")}
                      aria-label={t("移除 {target}", { target: record.doi ?? t("该条") })}
                      onClick={() => onRemoveQueued(index)}
                    >
                      ×
                    </button>
                  </td>
                </tr>
              )}
            />
          </tbody>
        </table>
      </div>
    </div>
  );
});

/* V4.3-W34：会话队列预览。
 *
 * 与 `QueuePreviewCard` **并存而不是替换**——手动队列的每一个字面契约
 * （`onClick={() => onRemoveQueued(index)}`、`t("待下载队列（{n} 条）", { n: queue.length })`、
 * `() => queue.map((record, index) => ({ record, index }))`）都被旧测试按字符串钉死，
 * 改它等于改历史。这一张只多做两件事：
 *  1. 移除按 `row_id` 而不是下标——前端数组只是预览，服务端选择集才是真相；
 *  2. 预览没拉全时给出「已预览 {shown} / 共 {total} 条 · 加载更多预览」。 */
interface SessionQueuePreviewProps {
  handoff: SessionQueueHandoff;
  onCopyDois: () => void;
  onRemoveRow: (rowId: string) => void;
  onClearQueue: () => void;
  onLoadMore: () => void;
  loadingMore: boolean;
  /** 服务端还有没有可预览的行：拉到底之后按钮就该老实停住，而不是点了没反应。 */
  canLoadMore: boolean;
}

const SessionQueuePreviewCard = memo(function SessionQueuePreviewCard({
  handoff,
  onCopyDois,
  onRemoveRow,
  onClearQueue,
  onLoadMore,
  loadingMore,
  canLoadMore,
}: SessionQueuePreviewProps) {
  const t = useT();
  const wrapRef = useRef<HTMLDivElement>(null);
  const rows = handoff.previewRows;
  const shown = rows.length;
  const hasMore = handoff.totalCount > shown;
  return (
    <div className="queue-preview" data-testid="download-queue">
      <div className="queue-head">
        <span className="card-title">{t("待下载队列（{n} 条）", { n: handoff.totalCount })}</span>
        <span className="queue-hint">
          {t("已就绪，点击上方「开始下载」启动 Stage-2 自动下载")}
        </span>
        <span className="spacer" />
        <button
          className="btn"
          disabled={!handoff.totalCount}
          title={t("复制 DOI 列表")}
          onClick={onCopyDois}
        >
          <Copy size={13} /> {t("复制 DOI")}
        </button>
        <button className="btn" onClick={onClearQueue}>
          {t("清空队列")}
        </button>
      </div>
      <div className="table-wrap" ref={wrapRef}>
        <table className="table">
          <thead>
            <tr>
              <th>DOI</th>
              <th>{t("标题")}</th>
              <th className="c-year">{t("年份")}</th>
              <th className="c-act" aria-label={t("移除")} />
            </tr>
          </thead>
          <tbody>
            <VirtualRows
              items={rows}
              scrollContainerRef={wrapRef}
              colSpan={4}
              rowHeight={36}
              renderRow={(record) => (
                <tr key={String(record.row_id ?? record.doi ?? record.work_key ?? "row")}>
                  <td className="mono ellip" title={record.doi ?? record.work_key ?? ""}>
                    <IdentifierCell value={record.doi} record={record} t={t} />
                  </td>
                  <td className="ellip c-title" title={record.title ?? record.raw_citation ?? ""}>
                    {record.title || record.raw_citation || "—"}
                  </td>
                  <td className="c-year mono">{record.year ?? "—"}</td>
                  <td className="c-act">
                    <button
                      className="queue-remove"
                      title={t("从队列移除")}
                      aria-label={t("移除 {target}", { target: record.doi ?? t("该条") })}
                      onClick={() => onRemoveRow(String(record.row_id ?? ""))}
                    >
                      ×
                    </button>
                  </td>
                </tr>
              )}
            />
          </tbody>
        </table>
      </div>
      {hasMore ? (
        <div className="cmd-bar">
          <span className="hint-inline">
            {t("已预览 {shown} / 共 {total} 条", { shown, total: handoff.totalCount })}
          </span>
          <span className="spacer" />
          <button
            className="btn tiny"
            disabled={loadingMore || !canLoadMore}
            onClick={onLoadMore}
          >
            {loadingMore ? t("处理中…") : t("加载更多预览")}
          </button>
        </div>
      ) : null}
    </div>
  );
});

export default function AcquirePage(props: Props) {
  const t = useT();
  const { queue, sessionQueue, queuedCount, onConsumed, onRemoveQueued, onRemoveSessionRow,
    onAppendSessionPreview, onClearQueue, onSendPrompt, onNotice, onOverviewRefresh,
    libraryCount, onOpenLibrary, onOpenHelp, targetLibraryId, onTargetLibraryChange } = props;
  const libraryId = targetLibraryId;
  const setLibraryId = onTargetLibraryChange;

  /** 预设只存中文键，渲染时过 t()。 */
  const presets = PRESETS.map((preset) => ({
    ...preset,
    label: t(preset.label),
    hint: preset.hint ? t(preset.hint) : undefined,
  }));

  /* V4.0-W27：布局入口从"独占一行的 均衡 ▾"搬进「更多工具 ▾」。
     V4.0.1（Wave 28）：再搬一次——四页统一由顶栏的「⊞ 布局」提供。 */
  const gridRef = useRef<GridHandle>(null);
  const [gridPreset, setGridPreset] = useState("balanced");
  useLayoutSlot({
    page: "download",
    presets,
    presetId: gridPreset,
    choose: (id) => {
      const preset = presets.find((item) => item.id === id);
      if (preset) gridRef.current?.choosePreset(preset.id);
    },
    // V4.3.2-W47B：把编辑态入口交回顶栏——`hideBar` 之后它是唯一入口。
    edit: () => gridRef.current?.startEdit(),
  });

  /** 队列里的裸 DOI，去重后按行复制：给别的工具或人工核对用。
   *  V4.4-W35B：只收真 DOI——`cnki:…` / `fp:…` 复制到别处查不到东西。 */
  const queueDois = useMemo(() => {
    const seen = new Set<string>();
    for (const record of queue) {
      const doi = isRealDoi(record.doi) ? String(record.doi ?? "").trim() : "";
      if (doi) seen.add(doi);
    }
    return Array.from(seen);
  }, [queue]);

  const copyQueueDois = async () => {
    try {
      /* V4.3-W34：会话队列的 DOI 由服务端在库里筛、在库里去重排序后整列返回——
       * 前端只有一张虚拟列表、没有全量记录，靠内存数组复制会漏掉没预览到的行。 */
      let dois: string[];
      if (sessionQueue) {
        const payload = await api.exportSessionDois(
          sessionQueue.session_id,
          sessionQueue.selection,
        );
        dois = payload.dois ?? [];
      } else {
        dois = queueDois;
      }
      if (!dois.length) return;
      await navigator.clipboard.writeText(dois.join("\n"));
      playSound("tap");
      onNotice(t("已复制 {n} 条 DOI", { n: dois.length }));
    } catch {
      playSound("warn");
      onNotice(t("无法写入剪贴板，请手动选中复制"));
    }
  };
  const [libraries, setLibraries] = useState<LibraryEntry[]>([]);
  /** V4.3.1-W43B：未选目标库时的引导闸门。记住用户刚才点的是哪个动作，选完直接续跑。 */
  const [libraryGate, setLibraryGate] = useState<"" | "start" | "import">("");
  const [snapshot, setSnapshot] = useState<PipelineSnapshot | null>(null);
  const [stage3, setStage3] = useState<Stage3Payload | null>(null);
  const [exported, setExported] = useState<Stage3ExportPayload | null>(null);
  const [imported, setImported] = useState<Stage3ImportPayload | null>(null);
  const [allowSinglePage, setAllowSinglePage] = useState(false);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  /* V4.3-W34：会话队列的「加载更多预览」。
   *
   * 游标按**服务端已消费行数**推进，而不是按 `previewRows.length`：追加回来的行
   * 还要过一遍选择集过滤（`exclude_row_ids` 的行不能进预览），过滤后数组长度会
   * 小于服务端这一页的行数，拿它当 offset 会原地打转、永远拉不到下一段。 */
  const [previewBusy, setPreviewBusy] = useState(false);
  const [previewMore, setPreviewMore] = useState(true);
  const previewCursor = useRef<{ sessionId: string; offset: number }>({
    sessionId: "",
    offset: 0,
  });
  const [oneStep, setOneStep] = useState(0);
  const [publisherFilter, setPublisherFilter] = useState("");
  /* V3.6-W25: 待补齐清单是要能「收尾」的。选中的是 `job_item_id`（稳定行 id），
     不是数组下标——移除一行之后下标全会错位。
     V4.3.1-W43B：选择本身交给全域统一的 `useMultiSelect`（Shift 区间 + 刷选），
     见 `selectableIds` 下方。 */
  const [dismissBusy, setDismissBusy] = useState(false);
  /* 「清空未完成」的两步确认状态只活在这个组件里：不用 `window.confirm`，因为
     它在打包后的 WebView 里会阻塞渲染线程，弹窗背后的页面看起来像死机。 */
  const [confirmClear, setConfirmClear] = useState(false);
  /* V4.2-W31B：Stage-2 逐源诊断的展开态。键是 `doi#index` 而不是 doi 本身——
     同一个 DOI 可能在一次作业里出现两次（下标不同），只按 doi 记会一起展开。 */
  const [openDiag, setOpenDiag] = useState<Set<string>>(new Set());
  /* V4.3-W40B：跨重启断点。它是**服务端文件**上的状态，不是本次会话的内存，
     所以只在挂载与"这一轮不再跑了"时拉一次——每次进度推送都拉等于白烧一个往返。 */
  const [checkpoint, setCheckpoint] = useState<PipelineCheckpoint | null>(null);
  const [checkpointBusy, setCheckpointBusy] = useState("");
  /**
   * V4.4-W48B：`temp/` 缓存用量。**只在 `E_TEMP_BUDGET` 暂停/断点时才拉一次**——
   * 平时这个数字没人关心，而每条进度帧都问一遍等于白烧一个往返。
   */
  const [tempStatus, setTempStatus] = useState<PipelineTempStatusPayload | null>(null);
  const [cleaningTemp, setCleaningTemp] = useState(false);
  /** V4.3.1-W43B：迁错库的事后补救——按本批 `job_id` 生成迁移计划。 */
  const [migrateJobId, setMigrateJobId] = useState<number | null>(null);
  const { menu, openMenu, closeMenu } = useContextMenu();

  const running = snapshot?.state === "RUNNING" || snapshot?.state === "STOPPING";

  /* V4.4-W48B：`E_TEMP_BUDGET` 有两个来源——本次运行暂停（`snapshot.pause_reason`）
     与跨重启断点（`checkpoint.reason`）。两者都意味着"temp/ 缓存把配额吃满了"，
     所以要拉一次用量，好让横幅说清楚指的是哪个目录、还能腾多少。 */
  const tempBudgetPaused =
    (snapshot?.state === "PAUSED" && snapshot.pause_reason === "E_TEMP_BUDGET")
    || checkpoint?.reason === "E_TEMP_BUDGET";

  useEffect(() => {
    if (!tempBudgetPaused) return;
    let alive = true;
    void (async () => {
      try {
        const payload = await api.pipelineTempStatus();
        if (alive) setTempStatus(payload);
      } catch {
        /* 读不到就不显示数字：横幅本身已经把原因说清楚了 */
      }
    })();
    return () => {
      alive = false;
    };
  }, [tempBudgetPaused]);

  const loadLibraries = useCallback(async () => {
    try {
      const payload = await api.get<{ ok: boolean; libraries: LibraryEntry[]; busy?: boolean }>(
        "/api/libraries",
      );
      setLibraries(payload.libraries);
      /* V4.3.1-W43B：这里**不再**自动选中第一个库。目标库是"这次要下到哪儿"的
         决定，默认替用户选一个就等于替他决定了——而选错的后果是整批文献落到别的库。 */
    } catch {
      /* a Stage-2 run owns the DB; the websocket still shows progress */
    }
  }, []);

  const loadStatus = useCallback(async () => {
    try {
      setSnapshot(await api.get<PipelineSnapshot>("/api/pipeline/status"));
    } catch {
      /* ignore: the socket carries the authoritative stream */
    }
  }, []);

  const loadStage3 = useCallback(async () => {
    try {
      setStage3(await api.get<Stage3Payload>("/api/stage3/unresolved?job_id=latest"));
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t("读取未完成清单失败"));
    }
  }, []);

  /* V4.3-W40B：断点摘要。没有断点是正常状态（`has_checkpoint: false`），不是错误。 */
  const loadCheckpoint = useCallback(async () => {
    try {
      const payload = await getPipelineCheckpoint();
      setCheckpoint(payload.has_checkpoint ? payload.checkpoint : null);
    } catch {
      /* 读不到就当没有：横幅消失比显示一条假信息安全 */
    }
  }, []);

  useEffect(() => {
    void loadLibraries();
    void loadStatus();
    void loadStage3();
    void loadCheckpoint();
  }, [loadLibraries, loadStatus, loadStage3, loadCheckpoint]);

  useEffect(() => {
    let alive = true;
    let socket: WebSocket | null = null;
    let timer: number | undefined;

    const connect = () => {
      if (!alive) return;
      socket = new WebSocket(wsUrl("/ws/pipeline"));
      socket.onmessage = (event) => {
        try {
          const message = JSON.parse(String(event.data)) as {
            type: string;
            snapshot?: PipelineSnapshot;
            progress?: PipelineSnapshot["progress"];
            counts?: Record<string, number>;
            state?: string;
            job_id?: number | null;
            /** V4.4-W48B：实时帧的人话详情（预取阶段就靠它）。 */
            detail?: string;
          };
          if (message.type === "snapshot" && message.snapshot) {
            setSnapshot(message.snapshot);
          } else if (message.type === "progress") {
            setSnapshot((current) =>
              current
                ? {
                    ...current,
                    state: (message.state as PipelineSnapshot["state"]) ?? current.state,
                    job_id: message.job_id ?? current.job_id,
                    progress: message.progress ?? current.progress,
                    counts: message.counts ?? current.counts,
                    /* 预取进度只走帧里的 `detail`；丢了它，界面就只会显示
                       "正在自动下载（0/500）"，看起来像卡死在首条。 */
                    stage: message.progress?.stage ?? current.stage,
                    detail: message.detail ?? current.detail,
                  }
                : current,
            );
          } else if ((message.type === "done" || message.type === "error") && message.snapshot) {
            setSnapshot(message.snapshot);
            void loadStage3();
            void loadLibraries();
            /* 这一轮结束了：断点要么被服务端清掉，要么正好是"还剩多少"的新答案。 */
            void loadCheckpoint();
            onOverviewRefresh();
          }
        } catch {
          /* ignore malformed frames */
        }
      };
      socket.onclose = () => {
        if (alive) timer = window.setTimeout(connect, 400);
      };
    };

    connect();
    return () => {
      alive = false;
      if (timer) clearTimeout(timer);
      socket?.close();
    };
  }, [loadLibraries, loadStage3, loadCheckpoint, onOverviewRefresh]);

  /* 状态一离开"在跑"，断点就是界面该说的话：暂停（配额用尽）、出错、跑完，
     三种都要立刻知道"还剩多少条"。 */
  useEffect(() => {
    if (running) return;
    void loadCheckpoint();
  }, [running, snapshot?.state, loadCheckpoint]);

  /**
   * V4.3.1-W43B：这一批跑完就把目标库清空。
   *
   * 下一批通常是另一件事——沿用上一批的库正是"下错库"最常见的路径。清空之后
   * 下拉框显示占位文案，用户必须自己再选一次，代价是一次点击。
   */
  useEffect(() => {
    if (snapshot?.state !== "DONE") return;
    onTargetLibraryChange("");
    setLibraryGate("");
  }, [snapshot?.state, onTargetLibraryChange]);

  /* V4.3-W34：按需把预览往后翻一页。
   *
   * 口径与 `export-dois` 一致——「已确认且有 DOI」，因为 Stage-2 只对这一类有意义。
   * 追加回来的行交给 App 统一持有：去重与选择集过滤都在那一层做，这里不碰数组。 */
  const loadMorePreview = useCallback(async () => {
    if (!sessionQueue || previewBusy) return;
    if (previewCursor.current.sessionId !== sessionQueue.session_id) {
      previewCursor.current = {
        sessionId: sessionQueue.session_id,
        offset: sessionQueue.previewRows.length,
      };
      setPreviewMore(true);
    }
    const cursor = previewCursor.current;
    setPreviewBusy(true);
    try {
      const page = await api.discoverSessionRows(sessionQueue.session_id, {
        status: "confirmed",
        /* V4.4-W35B：口径换成 `only_queueable`——原来的 only_with_doi: true, 会把
           无 DOI 的中文文献整条挡在预览之外，而它们现在**是**能进队列的
           （后端按 `is_queueable` 精确判定）。 */
        only_queueable: true,
        offset: cursor.offset,
        limit: 1000,
      });
      cursor.offset += page.rows.length;
      setPreviewMore(cursor.offset < page.total);
      onAppendSessionPreview(page.rows);
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("读取预览失败"));
    } finally {
      setPreviewBusy(false);
    }
  }, [sessionQueue, previewBusy, onAppendSessionPreview, t]);

  /** 换了一批会话就把"还能不能翻页"复位，否则上一批拉到底的状态会误禁用这一批。 */
  useEffect(() => {
    setPreviewMore(true);
  }, [sessionQueue?.session_id]);

  /**
   * `override` 是给「引导闸门」用的：用户刚在闸门里点了某个库，此刻 state 还没
   * 重新渲染，直接读 `libraryId` 拿到的还是空串——那就又会被拦一次。
   */
  const start = useCallback(async (override?: string) => {
    if (!queuedCount) {
      setError(t("队列为空：先到「发现与导入」勾选已确认条目"));
      return;
    }
    const target = override ?? libraryId;
    if (!target) {
      /* 不直接报错完事：打开引导闸门，选好库之后一键续跑。 */
      setLibraryGate("start");
      setError("");
      return;
    }
    setLibraryGate("");
    setBusy("start");
    setError("");
    try {
      if (sessionQueue) {
        /* V4.3-W34：零 413 的主通道。请求体只有 `session_id + selection`（几百字节
         * 到几 KB），完整记录由 Stage-2 按选择集从 `sessions.sqlite3` 里取——
         * 1,590 条也好、10,000 条也好，都不会撞上请求体大小上限。 */
        await api.post("/api/pipeline/start", {
          library_id: target,
          session_id: sessionQueue.session_id,
          selection: sessionQueue.selection,
          allow_network: true,
        });
      } else {
        await api.post("/api/pipeline/start", {
          library_id: target,
          records: queue,
          allow_network: true,
        });
      }
      playSound("tap");
      onConsumed();
      await loadStatus();
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("启动失败"));
    } finally {
      setBusy("");
    }
  }, [queue, sessionQueue, queuedCount, libraryId, onConsumed, loadStatus, t]);

  const stop = useCallback(async () => {
    setBusy("stop");
    playSound("tap");
    try {
      await api.post("/api/pipeline/stop");
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("暂停失败"));
    } finally {
      setBusy("");
    }
  }, []);

  const refreshAll = useCallback(async () => {
    setBusy("refresh");
    try {
      await Promise.all([loadLibraries(), loadStatus(), loadStage3(), loadCheckpoint()]);
      onOverviewRefresh();
    } finally {
      setBusy("");
    }
  }, [loadLibraries, loadStatus, loadStage3, loadCheckpoint, onOverviewRefresh]);

  /* V4.3-W40B：断点续跑的两个动作。续跑只重排**剩余**条目——已经跑完的结果
     一个字节都不会重跑；放弃也只删断点文件，不删任何记录。 */
  const resumeCheckpoint = useCallback(async () => {
    setCheckpointBusy("resume");
    setError("");
    try {
      await resumePipelineCheckpoint();
      playSound("tap");
      setCheckpoint(null);
      await loadStatus();
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("续跑失败"));
    } finally {
      setCheckpointBusy("");
    }
  }, [loadStatus]);

  const dropCheckpoint = useCallback(async () => {
    setCheckpointBusy("clear");
    setError("");
    try {
      await clearPipelineCheckpoint();
      playSound("tap");
      setCheckpoint(null);
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("放弃断点失败"));
    } finally {
      setCheckpointBusy("");
    }
  }, []);

  /**
   * V4.4-W48B：一键清理 `temp/` 里的**空闲**下载缓存。
   *
   * 这一步只动临时目录：待核实文件与文献库里的 PDF 都不碰（服务端 `purge_idle()`
   * 本身也不碰 `review_hold`）。清理完立刻重读用量——用户要的是"腾出了多少"，
   * 而不是按钮转一圈之后横幅上还是旧数字。
   */
  const cleanTemp = useCallback(async () => {
    setCleaningTemp(true);
    try {
      const payload = await api.cleanPipelineTemp();
      try {
        setTempStatus(await api.pipelineTempStatus());
      } catch {
        /* 重读失败就退回清理响应里的数字，总比留着旧值强 */
        setTempStatus((current) => ({
          ok: true,
          usage_bytes: payload.usage_bytes,
          quota_bytes: payload.quota_bytes,
          file_count: current?.file_count ?? 0,
          active_count: current?.active_count ?? 0,
          review_hold_bytes: payload.review_hold_bytes,
          review_hold_count: payload.review_hold_count,
          root: current?.root ?? "",
        }));
      }
      playSound("success");
      if (payload.removed_count > 0) {
        onNotice(
          t("已清理 {n} 个临时缓存文件，释放 {mb} MiB（待核实文件与文献库未动）", {
            n: payload.removed_count,
            mb: toMib(payload.freed_bytes),
          }),
        );
      } else {
        onNotice(t("当前没有可清理的空闲临时缓存"));
      }
    } catch (caught) {
      playSound("warn");
      onNotice(
        t("清理临时缓存失败：{reason}", {
          reason: caught instanceof Error ? caught.message : String(caught),
        }),
      );
    } finally {
      setCleaningTemp(false);
    }
  }, [onNotice, t]);

  const launchChrome = useCallback(async (): Promise<boolean> => {
    setBusy("chrome");
    setError("");
    try {
      const payload = await api.post<{
        ok: boolean;
        already_running: boolean;
        port: number;
        mode?: string;
        browser_family?: string;
        waited_ms?: number;
      }>("/api/stage3/launch-chrome", {});
      const family = payload.browser_family === "edge" ? "Edge" : "Chrome";
      onNotice(
        payload.already_running
          ? t("{family} :{port} 在线", { family, port: payload.port })
          : t("{family} :{port} 已就绪", { family, port: payload.port }),
      );
      await loadStage3();
      return true;
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : t("启动 Chrome 失败");
      setError(message);
      onNotice(t("启动浏览器失败：{msg}", { msg: message }));
      return false;
    } finally {
      setBusy("");
    }
  }, [loadStage3, onNotice]);

  const exportManifest = useCallback(async (): Promise<Stage3ExportPayload | null> => {
    setBusy("export");
    try {
      const payload = await api.post<Stage3ExportPayload>("/api/stage3/export", {});
      setExported(payload);
      await loadStage3();
      return payload;
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t("导出失败"));
      return null;
    } finally {
      setBusy("");
    }
  }, [loadStage3]);

  const oneClick = useCallback(async () => {
    setBusy("oneclick");
    setError("");
    setOneStep(1);
    try {
      // No Chrome, no point writing a prompt that tells it to drive a port
      // nothing is listening on — stop here and say why.
      if (!(await launchChrome())) return;
      setOneStep(2);
      const payload = await exportManifest();
      if (!payload) return;
      setOneStep(3);
      setBusy("oneclick");
      onNotice(t("等待终端就绪…"));
      await onSendPrompt(payload.prompt);
      playSound("success");
      onNotice(t("提示词已送入终端 · {n} 条", { n: payload.unresolved_count }));
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : t("一键补齐失败");
      playSound("warn");
      setError(message);
      onNotice(t("一键补齐失败：{msg}", { msg: message }));
    } finally {
      setBusy("");
      setOneStep(0);
    }
  }, [launchChrome, exportManifest, onSendPrompt, onNotice]);

  const copyPrompt = useCallback(async () => {
    if (!exported?.prompt) return;
    const ok = await copyText(exported.prompt);
    if (ok) onNotice(t("提示词已复制"));
    else setError(t("剪贴板不可用"));
  }, [exported, onNotice]);

  /** 人工在 Chrome 里过完验证码/登录后，只要一句话就能让模型接着跑。
      这里不点 Chrome、不碰验证码——自动化到"再发一句提示词"为止。 */
  const runImport = useCallback(async (override?: string) => {
    const target = override ?? libraryId;
    if (!target) {
      setLibraryGate("import");
      setError("");
      return;
    }
    setLibraryGate("");
    setBusy("import");
    setError("");
    try {
      const payload = await api.post<Stage3ImportPayload>("/api/stage3/import", {
        library_id: target,
        move_processed: true,
        allow_single_page: allowSinglePage,
      });
      setImported(payload);
      const failures = failureRows(payload);
      playSound(failures.length ? "warn" : "success");
      onNotice(
        failures.length
          ? t("归档 {imported} 篇，{failed} 篇未通过（{codes}）", {
              imported: payload.imported, failed: failures.length, codes: failureCodes(failures, t),
            })
          : t("归档 {imported} 篇，全部通过", { imported: payload.imported }),
      );
      await Promise.all([loadStage3(), loadStatus()]);
      onOverviewRefresh();
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : t("批量归档失败");
      playSound("warn");
      setError(message);
      onNotice(t("批量校验归档失败：{msg}", { msg: message }));
    } finally {
      setBusy("");
    }
  }, [libraryId, allowSinglePage, loadStage3, loadStatus, onOverviewRefresh, onNotice]);

  const focusChrome = useCallback(async () => {
    setBusy("focus");
    setError("");
    try {
      const payload = await api.post<{ ok: boolean; pid?: number; title?: string }>(
        "/api/stage3/focus-chrome",
        {},
      );
      onNotice(payload.title ? t("已置顶 · {title}", { title: payload.title }) : t("已置顶 Campus Chrome"));
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t("置顶失败"));
    } finally {
      setBusy("");
    }
  }, [onNotice]);

  const clearAttention = useCallback(async () => {
    try {
      await api.post("/api/stage3/attention/clear", {});
      await loadStage3();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t("清除提醒失败"));
    }
  }, [loadStage3]);

  /** 人工在 Chrome 里过完验证码/登录后，只要一句话就能让模型接着跑。
      这里不点 Chrome、不碰验证码——自动化到"再发一句提示词"为止。 */
  const resumePass2 = useCallback(async (publishers = "") => {
    setBusy("resume");
    setError("");
    try {
      const payload = await api.post<Stage3ResumePayload>("/api/stage3/resume", {
        publishers,
      });
      await onSendPrompt(payload.prompt);
      onNotice(t("已发送第二轮补齐提示词"));
      await clearAttention();
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : t("继续补齐失败");
      setError(message);
      onNotice(t("继续补齐失败：{msg}", { msg: message }));
    } finally {
      setBusy("");
    }
  }, [onSendPrompt, onNotice, clearAttention]);

  /* -------------------------------------------------------- V4.4-W37B ----
   * Stage-3 知网确定性批量下 PDF（CDP）。与「一键校园网补齐」**互补**：知网走
   * 单标签页串行 + 随机间隔的确定性通道，外文出版商与异常兜底仍然交给侧栏 Agent。 */
  const [cnki, setCnki] = useState<CnkiStage3Status | null>(null);
  const [cnkiBusy, setCnkiBusy] = useState(false);
  /** 逐条结果/诊断明细的展开态：有失败时自动展开——用户此刻最想知道的就是"为什么没下下来"。 */
  const [cnkiDiagOpen, setCnkiDiagOpen] = useState(false);

  const startStage3Cnki = useCallback(async () => {
    if (cnkiBusy) return;
    setCnkiBusy(true);
    setError("");
    try {
      setCnki(await api.startStage3Cnki({
        job_id: stage3?.job_id ?? undefined,
        library_id: stage3?.library_id ?? undefined,
      }));
      playSound("tap");
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("启动知网批量下载失败"));
    } finally {
      setCnkiBusy(false);
    }
  }, [cnkiBusy, stage3?.job_id, stage3?.library_id, t]);

  /** V4.3.1-W42A：用户主动暂停（落 `PAUSED`），与"等你去过验证码"分开。 */
  const pauseStage3Cnki = useCallback(async () => {
    if (cnkiBusy) return;
    setCnkiBusy(true);
    try {
      setCnki(await api.pauseStage3Cnki());
      playSound("tap");
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("暂停知网批量下载失败"));
    } finally {
      setCnkiBusy(false);
    }
  }, [cnkiBusy, t]);

  const resumeStage3Cnki = useCallback(async () => {
    if (cnkiBusy) return;
    setCnkiBusy(true);
    try {
      setCnki(await api.resumeStage3Cnki());
      playSound("tap");
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("继续知网批量下载失败"));
    } finally {
      setCnkiBusy(false);
    }
  }, [cnkiBusy, t]);

  const stopStage3Cnki = useCallback(async () => {
    if (cnkiBusy) return;
    setCnkiBusy(true);
    try {
      setCnki(await api.stopStage3Cnki());
      playSound("tap");
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("停止知网批量下载失败"));
    } finally {
      setCnkiBusy(false);
    }
  }, [cnkiBusy, t]);

  const cnkiState = cnki?.state ?? "IDLE";

  /**
   * V4.3.1-W43B：**挂载即同步**。
   *
   * 之前只有用户在这台机器上手动点过「知网批量下 PDF（CDP）」，页面才知道任务存在；
   * 切到别的页再回来（组件卸载重挂）控制入口就消失了，而后台任务还在跑。
   * 所以挂载时无条件问一次状态——有没有任务都问，没任务时它就是 `IDLE`。
   */
  useEffect(() => {
    let alive = true;
    void (async () => {
      try {
        const next = await api.getStage3CnkiStatus();
        if (alive) setCnki(next);
      } catch {
        /* 读不到就当没有任务：控制面板不出现，比显示一个假进度安全 */
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  /** 有失败就自动展开逐条明细：用户此刻只想知道"为什么没下下来"。 */
  useEffect(() => {
    if ((cnki?.failed ?? 0) > 0) setCnkiDiagOpen(true);
  }, [cnki?.failed]);

  /** 运行/暂停态每 1.5 秒问一次：暂停要等用户在 Chrome 里做完验证。 */
  useEffect(() => {
    if (cnkiState !== "RUNNING" && cnkiState !== "PAUSED_NEED_HUMAN"
      && cnkiState !== "PAUSED") return;
    let alive = true;
    const timer = window.setInterval(() => {
      void (async () => {
        try {
          const next = await api.getStage3CnkiStatus();
          if (alive) setCnki(next);
        } catch {
          /* 轮询失败不打扰用户 */
        }
      })();
    }, 1500);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [cnkiState]);

  /** 跑完就重读未完成清单：已归档的立刻消失，CAJ_ONLY 立刻更新。 */
  useEffect(() => {
    if (cnkiState !== "DONE" && cnkiState !== "STOPPED") return;
    void loadStage3();
  }, [cnkiState, loadStage3]);

  const percent = snapshot?.progress.percent ?? 0;
  const counts = snapshot?.counts ?? {};
  const items = useMemo(() => (snapshot?.items ?? []).slice(-80).reverse(), [snapshot]);
  const stage3Items = stage3?.items ?? [];
  /** V4.4-W37B：待补齐清单里的知网候选——有它们（或任务正在跑）才给知网按钮。 */
  const cnkiCandidates = useMemo(
    () => stage3Items.filter((item) => isCnkiCandidateItem(item)),
    [stage3Items],
  );
  const publisherGroups = stage3?.publisher_groups ?? [];
  const attention = stage3?.attention ?? null;
  /* V4.3.1-W43B：知网控制面板的派生量。
     按钮可用性**严格**跟随后端的 `can_pause` / `can_resume` / `can_stop`——前端不自己
     推断状态机，否则"服务端说不能停、界面还能点"这种矛盾迟早出现。 */
  const cnkiCount = cnkiCandidates.length;
  const cnkiItems = cnki?.items ?? [];
  const cnkiTotal = cnki?.total ?? 0;
  const cnkiDone = cnki?.completed ?? 0;
  const cnkiPercent = cnkiTotal > 0
    ? Math.min(100, Math.round((cnkiDone / cnkiTotal) * 100))
    : 0;
  const cnkiStep = cnki?.current_step ?? "";
  const cnkiStepText = cnkiStep ? t(CNKI_STEP_LABEL[cnkiStep] ?? cnkiStep) : "";
  const cnkiCanPause = cnki?.can_pause === true;
  const cnkiCanResume = cnki?.can_resume === true;
  const cnkiCanStop = cnki?.can_stop === true;
  const cnkiRunning = cnkiState === "RUNNING";
  const cnkiFailedItems = cnkiItems.filter(
    (item) => item.status_key === "failed" || item.status_key === "paused_need_human",
  );
  /* V4.1-W29：主 CTA 的归属只看一个数——staging 里有没有已经落盘的 PDF。
     有就该归档，没有就该去补齐。放在这里而不是 JSX 里，是为了让它和上面几个
     派生值同处一屏，读者一眼看得见"这个按钮为什么是实心的"。 */
  const stagingPdfCount = stage3?.staging_pdf_count ?? 0;
  /* V4.2-W31B：整批败因分布。按数量降序——用户要的是"这批主要栽在哪"，不是
     字典序。空对象（后端恒定给 `{}`）时不渲染这一行。 */
  const failureBreakdown = useMemo(
    () =>
      Object.entries(snapshot?.failure_breakdown ?? {}).sort((a, b) => b[1] - a[1]),
    [snapshot],
  );
  const toggleDiag = useCallback((key: string) => {
    playSound("expand");
    setOpenDiag((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);
  /* 出版商过滤条：超过 5 个就把尾部的收进「更多来源 ▾」。平铺 12 个药丸会把
     Stage-3 的动作行挤成两行，而其中 8 个出版商用户一个季度也点不到一次。 */
  const PUBLISHER_INLINE = 4;
  const inlinePublishers = publisherGroups.slice(0, PUBLISHER_INLINE);
  const overflowPublishers = publisherGroups.slice(PUBLISHER_INLINE);
  const overflowActive = overflowPublishers.some(
    (group) => group.publisher_hint === publisherFilter,
  );
  const visibleItems = useMemo(
    () =>
      publisherFilter
        ? stage3Items.filter((item) => (item.publisher_hint ?? "unknown") === publisherFilter)
        : stage3Items,
    [stage3Items, publisherFilter],
  );

  /* ------------------------------------------------ V3.6-W25 放弃未完成 ---- */
  /* 口径只有一个：勾选/表头全选都作用在**当前筛选**上。表格为性能只渲染前 60
     行，所以表头复选框的 tooltip 会明确说出"当前筛选共 N 条"，避免"我明明只看到
     60 行却选了 300 条"这种意外。 */
  const selectableIds = useMemo(
    () =>
      visibleItems
        .map((item) => item.job_item_id)
        .filter((id): id is number => typeof id === "number" && Number.isFinite(id)),
    [visibleItems],
  );
  /* V4.3.1-W43B（Q5）：Stage-3 待补齐清单的多选统一走 `useMultiSelect`。
     Hook 用字符串 id（跨页通用），这里再转回数字——`job_item_id` 必须是数字才能
     发给 `dismiss`。 */
  const selectableKeys = useMemo(() => selectableIds.map((id) => String(id)), [selectableIds]);
  const stage3Select = useMultiSelect({ visibleIds: selectableKeys });
  const dismissSelected = useMemo(
    () => new Set(Array.from(stage3Select.selected, (key) => Number(key))),
    [stage3Select.selected],
  );
  const setDismissSelected = useCallback(
    (updater: Set<number> | ((current: Set<number>) => Set<number>)) => {
      const current = new Set(Array.from(stage3Select.selected, (key) => Number(key)));
      const next = typeof updater === "function" ? updater(current) : updater;
      stage3Select.setSelected(new Set(Array.from(next, (id) => String(id))));
    },
    [stage3Select],
  );
  const selectedVisible = useMemo(
    () => selectableIds.filter((id) => dismissSelected.has(id)),
    [selectableIds, dismissSelected],
  );
  const allVisibleSelected =
    selectableIds.length > 0 && selectedVisible.length === selectableIds.length;

  // 刷新/归档之后，已经不在这份清单里的 id 必须从选择里消失：留着一个不存在的
  // id，下一次点「移除已选」会得到一个"选中 3 条、只移除 1 条"的假数字。
  useEffect(() => {
    setDismissSelected((current) => {
      if (!current.size) return current;
      const live = new Set(selectableIds);
      const next = new Set(Array.from(current).filter((id) => live.has(id)));
      return next.size === current.size ? current : next;
    });
  }, [selectableIds]);

  const toggleDismissOne = useCallback((id: number, event?: { shiftKey: boolean }) => {
    setConfirmClear(false);
    stage3Select.handleItemClick(String(id), { shiftKey: Boolean(event?.shiftKey) });
  }, [stage3Select]);

  const toggleDismissAll = useCallback(() => {
    setConfirmClear(false);
    setDismissSelected((current) => {
      const next = new Set(current);
      if (selectableIds.every((id) => current.has(id))) {
        selectableIds.forEach((id) => next.delete(id));
      } else {
        selectableIds.forEach((id) => next.add(id));
      }
      return next;
    });
  }, [selectableIds]);

  /**
   * 放弃未完成条目。
   *
   * 只写 `job_items.state = 'SKIPPED'`——服务端不碰 `works`、不碰 `work_files`、
   * 不碰硬盘。列表与 `N 未完成` 徽章直接用响应里的新计数，所以界面上不会出现
   * "行没了但数字还没变"的中间态。
   */
  const dismissRows = useCallback(
    async (body: { job_item_ids?: number[]; dois?: string[]; dismiss_all?: boolean }) => {
      if (dismissBusy) return;
      setDismissBusy(true);
      setError("");
      try {
        const payload: Stage3DismissPayload = await api.dismissUnresolved({
          job_id: stage3?.job_id ?? "latest",
          ...body,
        });
        setStage3((current) =>
          current
            ? {
                ...current,
                job_id: payload.job_id ?? current.job_id,
                items: payload.items ?? current.items,
                unresolved_count: payload.unresolved_count,
                skipped_rows: payload.skipped_rows,
                total_items: payload.total_items ?? current.total_items,
                publisher_groups: payload.publisher_groups ?? current.publisher_groups,
              }
            : current,
        );
        // 被移除的行不可能还"选中"：不清空的话下一个动作会对着幽灵 id 发请求。
        const removed = new Set(payload.dismissed_ids ?? body.job_item_ids ?? []);
        setDismissSelected((current) =>
          new Set(Array.from(current).filter((id) => !removed.has(id))),
        );
        setConfirmClear(false);
        playSound("tap");
        onNotice(
          payload.dismissed
            ? t("已移除 {n} 条未完成 · 剩余 {m} 条", {
                n: payload.dismissed,
                m: payload.unresolved_count,
              })
            : t("没有可移除的条目（已归档或已移除的不受影响）"),
        );
      } catch (caught) {
        const message = caught instanceof Error ? caught.message : t("移除失败");
        playSound("warn");
        setError(message);
        onNotice(t("移除未完成条目失败：{msg}", { msg: message }));
      } finally {
        setDismissBusy(false);
      }
    },
    [dismissBusy, stage3?.job_id, onNotice, t],
  );

  /** V4.2-W32B：复制单行 DOI。空 DOI 直接 disabled，这里只做兜底。 */
  const copyRowDoi = useCallback(
    async (doi: string | null | undefined) => {
      const value = String(doi ?? "").trim();
      if (!value) return;
      /* V4.4-W35B：`cnki:…` / `fp:…` 不是 DOI——复制出去只会让人拿去查不到东西。 */
      if (!isRealDoi(value)) {
        playSound("warn");
        onNotice(t("这一条没有 DOI（中文文献常用 CNKI / 万方标识）"));
        return;
      }
      const ok = await copyText(value);
      playSound(ok ? "tap" : "warn");
      onNotice(ok ? t("已复制 {n} 条 DOI", { n: 1 }) : t("复制失败：剪贴板不可用"));
    },
    [onNotice, t],
  );

  /**
   * V4.2-W32B：复制已勾选条目的 DOI。
   *
   * 口径与「移除已选」一致：作用在**当前筛选**里被勾选的行，按 `visibleItems` 的
   * 顺序收集（不按勾选先后——用户要的是一份稳定的清单，不是一份点击顺序记录），
   * 去重、丢空值、一行一个。
   */
  const copySelectedDois = useCallback(async () => {
    const seen = new Set<string>();
    visibleItems.forEach((item) => {
      if (typeof item.job_item_id !== "number" || !dismissSelected.has(item.job_item_id)) {
        return;
      }
      const doi = isRealDoi(item.doi) ? String(item.doi ?? "").trim() : "";
      if (doi) seen.add(doi);
    });
    const dois = Array.from(seen);
    if (!dois.length) {
      playSound("warn");
      onNotice(t("选中的文献都没有 DOI（中文文献常用 CSTR / CNKI 标识）"));
      return;
    }
    const ok = await copyText(dois.join("\n"));
    playSound(ok ? "tap" : "warn");
    onNotice(
      ok ? t("已复制 {n} 条 DOI", { n: dois.length }) : t("复制失败：剪贴板不可用"),
    );
  }, [dismissSelected, onNotice, t, visibleItems]);

  /**
   * 行内右键菜单。
   *
   * V4.2-W32B：结构与 `LibraryPage.tsx` 的多选右键完全统一——**批量动作 → 分隔线 →
   * 单行动作**。作用域不能含糊：勾了 ≥2 条时批量动作出现在顶部，单行动作一律跟在
   * `separatorBefore` 之后，于是"我点的是这一条还是那一批"永远看得出。
   * 右键未勾选行时不给「移除已选」——那会替用户把一个没点过的行算进批次。
   */
  const unresolvedMenu = useCallback(
    (id: number | undefined, doi?: string | null): MenuItem[] => {
      const batch: MenuItem[] = [];
      const rowChecked = typeof id === "number" && dismissSelected.has(id);
      if (selectedVisible.length >= 2) {
        batch.push({
          id: "copy-selected-dois",
          label: t("复制已选 DOI ({n})", { n: selectedVisible.length }),
          icon: <Copy size={13} />,
          onSelect: () => void copySelectedDois(),
        });
        if (rowChecked) {
          batch.push({
            id: "dismiss-selected",
            label: t("移除已选 ({n})", { n: selectedVisible.length }),
            icon: <ListX size={13} />,
            onSelect: () => void dismissRows({ job_item_ids: selectedVisible }),
          });
        }
      }
      const single: MenuItem[] = [
        {
          id: "copy-doi",
          label: t("复制 DOI"),
          icon: <Copy size={13} />,
          disabled: !String(doi ?? "").trim() || !isRealDoi(doi),
          separatorBefore: batch.length > 0,
          onSelect: () => void copyRowDoi(doi),
        },
      ];
      if (typeof id === "number") {
        single.push({
          id: "dismiss",
          label: t("从待补齐列表移除"),
          icon: <ListX size={13} />,
          onSelect: () => void dismissRows({ job_item_ids: [id] }),
        });
      }
      return [...batch, ...single];
    },
    [copyRowDoi, copySelectedDois, dismissRows, dismissSelected, selectedVisible, t],
  );

  const activityLabel =
    busy === "chrome"
      ? t("{step}启动 Chrome :{port} 并等待就绪…", {
              step: oneStep ? `${oneStep}/3 ` : "", port: stage3?.chrome_port ?? 9333,
            })
      : busy === "export"
        ? t("{step}导出未完成清单…", { step: oneStep ? `${oneStep}/3 ` : "" })
        : busy === "oneclick"
          ? t("3/3 等待 CodeBuddy 就绪并送入提示词…")
          : busy === "import"
            ? t("正在校验并归档 staging_browser 中的 PDF…")
            : busy === "resume"
              ? t("正在生成第二轮补齐提示词并送入终端…")
              : "";
  /**
   * V4.4-W48B：OpenAlex 预取窗口要**说人话**。
   *
   * 续跑大批量时后端先滑窗预取元数据，这一段时间 `progress.index` 停在断点处不动——
   * 界面如果还写"正在自动下载（0/500）"，用户只会以为卡死了。帧里的 `detail`
   * （"正在预取 OpenAlex 元数据（120/100）…"）优先；没有就退回一句固定文案。
   */
  const prefetching =
    snapshot?.state === "RUNNING"
    && (snapshot.stage === "PREFETCH"
      || snapshot.progress?.stage === "PREFETCH"
      || String(snapshot.detail ?? "").includes("预取"));
  const pipelineLabel =
    snapshot?.state === "STOPPING"
      ? t("正在停止 Stage-2…")
      : running
        ? prefetching
          ? snapshot?.detail || t("正在预取 OpenAlex 元数据…")
          : t("Stage-2 正在自动下载（{i}/{n}）…", {
              i: snapshot?.progress.index ?? 0, n: snapshot?.progress.total ?? 0,
            })
        : "";

  /* V4.4-W48B：配额用尽时的"指的是哪里 + 能干什么"区块。
     横幅与断点卡片共用同一块，免得两处文案各说各话。 */
  const tempBannerShown =
    snapshot?.state === "PAUSED" && snapshot.pause_reason === "E_TEMP_BUDGET";
  const tempBudgetBlock = (
    <div className="field-row">
      <span className="hint-inline">
        {tempStatus
          ? t("temp/ 临时缓存已用 {used} / 配额 {quota} MiB", {
              used: toMib(tempStatus.usage_bytes),
              quota: toMib(tempStatus.quota_bytes),
            })
          : t("正在读取 temp/ 临时缓存用量…")}
      </span>
      <button
        className="btn tiny"
        disabled={cleaningTemp || running}
        title={t("只清理 temp/ 临时下载缓存，绝不动待核实文件与文献库")}
        onClick={() => void cleanTemp()}
      >
        <Eraser size={13} /> {t("清理临时缓存")}
      </button>
      <span className="hint-inline">
        {t("可点击清理临时缓存，或在「设置 → 下载加速」调大配额；待核实文件与文献库均不受影响")}
      </span>
    </div>
  );

  return (
    <div className="page">
      {/* Single-Header Law：标题只在顶栏出现一次。这一页原来那句「下载与补齐」
          ＋ 三个徽章（队列条数 / 状态 / 作业号）全在页面里，等于把顶栏抄了一遍；
          现在它们各自回到该在的地方：条数进命令条，状态与作业号进进度卡。 */}
      <ModuleGrid
        ref={gridRef}
        page="download"
        hideBar
        presets={presets}
        onPresetChange={setGridPreset}
        modules={[
          {
            id: "control",
            title: t("目标库与控制"),
            minW: 4,
            minH: 1,
            node: (
      <div className="card">
        {libraryCount === 0 ? (
          <div className="onboard-strip">
            <Sparkles size={13} />
            <span>{t("还没有文献库：先建一个目标库，下载才能归档进去")}</span>
            <span className="spacer" />
            <button className="btn tiny" onClick={onOpenLibrary}>
              {t("先去文献库")}
            </button>
            <button className="btn tiny subtle" onClick={() => onOpenHelp("quick-start")}>
              {t("查看快速上手")}
            </button>
          </div>
        ) : null}
        <div className="cmd-bar">
          <select
            className={`input select${libraryId ? "" : " is-empty"}`}
            value={libraryId}
            onChange={(event) => {
              setLibraryId(event.target.value);
              if (event.target.value) setLibraryGate("");
            }}
            title={t("目标库")}
          >
            {/* V4.3.1-W43B：占位项永远存在——目标库默认是空的，绝不默默选中第一个。 */}
            <option value="">{t("请选择目标文献库…")}</option>
            {libraries.map((library) => (
              <option key={library.id} value={library.id}>
                {library.name}
              </option>
            ))}
          </select>
          <span className={`badge${sessionQueue ? " accent" : queue.length ? " accent" : ""}`}>
            {queuedCount ? t("{n} 条待下载", { n: queuedCount }) : t("无待下载")}
          </span>
          <span className="spacer" />
          {error ? <span className="cmd-meta is-warn ellip" title={error}>{error}</span> : null}
          <button
            className="btn primary"
            disabled={running || busy === "start" || !queuedCount}
            onClick={() => void start()}
          >
            <Play size={13} /> {t("开始下载")}
          </button>
          <button className="btn" disabled={!running} onClick={() => void stop()}>
            <Square size={13} /> {t("暂停")}
          </button>
          <button
            className="cmd-trigger"
            disabled={busy === "refresh"}
            title={t("刷新")}
            onClick={() => void refreshAll()}
          >
            <RefreshCw size={13} /> {t("刷新")}
          </button>
        </div>

        {/* V4.3.1-W43B：未选目标库时的引导闸门。
            提交被拦下之后不丢上下文：选好库直接续跑刚才那个动作。 */}
        {libraryGate ? (
          <div className="library-gate" role="alert">
            <span className="badge warn">{t("先选目标文献库")}</span>
            <span>
              {libraryGate === "start"
                ? t("这批文献要下到哪个库？选好之后直接开始下载。")
                : t("这批 PDF 要归档到哪个库？选好之后直接批量校验归档。")}
            </span>
            <span className="spacer" />
            {libraries.map((library) => (
              <button
                key={library.id}
                className="btn tiny"
                onClick={() => {
                  setLibraryId(library.id);
                  setLibraryGate("");
                  if (libraryGate === "start") void start(library.id);
                  else void runImport(library.id);
                }}
              >
                {library.name}
              </button>
            ))}
            <button className="btn tiny subtle" onClick={() => setLibraryGate("")}>
              {t("取消")}
            </button>
          </div>
        ) : null}
      </div>
            ),
          },
          {
            id: "stage2",
            title: t("自动下载进度"),
            minW: 4,
            minH: 1,
            /* V4.1-W29：空闲态的 Stage-2 只有一行进度条 + 一行统计，展开成
               240px 的空盒子纯属浪费。自适应高度让它按内容长：有队列表就长高，
               空闲就贴着 36px，Stage-3 直接跟上来。 */
            autoHeight: true,
            node: (
      <div className="card">
        <div className="card-head">
          <span className="card-title">Stage-2</span>
          {snapshot ? (
            <span className="stat-inline">
              {snapshot.state}
              {snapshot.job_id ? ` · #${snapshot.job_id}` : ""}
            </span>
          ) : null}
          {snapshot?.progress.doi ? (
            <span className="badge mono ellip" title={snapshot.progress.doi}>
              {shortDoi(snapshot.progress.doi)}
            </span>
          ) : null}
          <span className="badge">
            {snapshot?.progress.index ?? 0}/{snapshot?.progress.total ?? 0}
          </span>
          <span className="spacer" />
          <span className="muted mono">{percent}%</span>
        </div>

        {sessionQueue ? (
          <SessionQueuePreviewCard
            handoff={sessionQueue}
            onCopyDois={() => void copyQueueDois()}
            onRemoveRow={onRemoveSessionRow}
            onClearQueue={onClearQueue}
            onLoadMore={() => void loadMorePreview()}
            loadingMore={previewBusy}
            canLoadMore={previewMore}
          />
        ) : queue.length ? (
          <QueuePreviewCard
            queue={queue}
            doisCount={queueDois.length}
            onCopyDois={() => void copyQueueDois()}
            onRemoveQueued={onRemoveQueued}
            onClearQueue={onClearQueue}
          />
        ) : null}

        <div className="progress">
          <div className="progress-fill" style={{ width: `${Math.min(100, percent)}%` }} />
        </div>
        {pipelineLabel ? <ActivityBar label={pipelineLabel} /> : null}

        {/* V4.3-W40B：暂停/出错**不是**"什么都没有"。横幅只负责解释为什么停，
            下面的统计与明细一个字都不少——已跑出的条目是用户唯一能复盘的证据。 */}
        {snapshot?.state === "PAUSED" ? (
          <div className="stage2-banner is-warn">
            <span className="badge warn">{t("已暂停")}</span>
            <span>
              {snapshot.pause_reason === "E_TEMP_BUDGET"
                ? t("临时目录配额用尽：释放空间后可从断点继续")
                : t("Stage-2 已暂停：{reason}", { reason: snapshot.pause_reason || "—" })}
            </span>
          </div>
        ) : null}
        {/* V4.4-W48B：配额用尽时把"是哪个目录、已用多少、怎么腾"摆出来。
            放在横幅正下方而不是塞进横幅里：横幅是一条不换行的 flex 行。 */}
        {tempBannerShown ? tempBudgetBlock : null}
        {snapshot?.state === "ERROR" ? (
          <div className="stage2-banner is-err">
            <span className="badge warn">{t("出错")}</span>
            <span>{t("Stage-2 出错：{code}", { code: snapshot.error?.code || "—" })}</span>
            {snapshot.error?.detail ? (
              <span className="mono ellip" title={snapshot.error.detail}>
                {snapshot.error.detail}
              </span>
            ) : null}
          </div>
        ) : null}

        {/* 跨重启断点：只在"没在跑"时出现。续跑只跑剩余条目，放弃只删断点文件。 */}
        {checkpoint && !running ? (
          <div className="checkpoint-card">
            <div className="card-head">
              <span className="card-title">{t("上次还有未跑完的条目")}</span>
              <span className="spacer" />
              <span className="badge mono" title={t("断点所属的目标库")}>
                {checkpoint.library || "—"}
              </span>
            </div>
            <p className="field-hint">
              {t("已完成 {done} / 共 {total} 条 · 剩余 {left} 条", {
                done: checkpoint.completed,
                total: checkpoint.total,
                left: checkpoint.remaining,
              })}
              {checkpoint.reason ? ` · ${checkpoint.reason}` : ""}
            </p>
            <div className="field-row">
              <button
                className="btn primary"
                disabled={checkpointBusy !== ""}
                onClick={() => void resumeCheckpoint()}
              >
                {t("继续剩余 {n} 条", { n: checkpoint.remaining })}
              </button>
              <button
                className="btn"
                disabled={checkpointBusy !== ""}
                onClick={() => void dropCheckpoint()}
              >
                {t("放弃断点")}
              </button>
              <span className="hint-inline">
                {t("续跑只跑剩余条目；放弃只删断点，不删任何记录")}
              </span>
            </div>
            {/* V4.4-W48B：断点原因同样是配额用尽时，续跑之前先让人把空间腾出来。
                横幅已经说过一遍就不重复。 */}
            {checkpoint.reason === "E_TEMP_BUDGET" && !tempBannerShown ? tempBudgetBlock : null}
          </div>
        ) : null}

        {/* 一句话统计：七个彩色大方块换成一行安静的数字 + 语义点。
            原来那七块各占 64px 宽、各有底色，读者的第一眼落在"颜色"而不是
            "还剩几篇"。数字加粗、标签弱化，失败与待审批才配一个点。 */}
        <div className="cmd-bar counts-inline">
          {COUNT_LABELS.map(([key, label]) => (
            <span key={key} className="stat-inline is-dotted">
              <span className={`dot ${COUNT_TONE[key] ?? ""}`} aria-hidden />
              <b>{counts[key] ?? 0}</b> {t(label)}
            </span>
          ))}
        </div>

        {Object.keys(snapshot?.source_hits ?? {}).length ? (
          <div className="chips">
            {Object.entries(snapshot?.source_hits ?? {}).map(([name, hit]) => (
              <span key={name} className="chip static">
                {name}
                <span className="chip-n">{hit}</span>
              </span>
            ))}
          </div>
        ) : null}

        {/* V4.2-W31B：整批败因分布。source_hits 说的是"哪个源成了"，这一行说的是
            "整批主要栽在哪种失败上"——两者互补，缺一个用户就得逐行点开看。 */}
        {failureBreakdown.length ? (
          <div className="chips failure-chips">
            {failureBreakdown.map(([code, count]) => (
              <span
                key={code}
                className="chip static is-failure"
                title={code}
              >
                {t(ERROR_LABEL[code] ?? code)}
                <span className="chip-n">{count}</span>
              </span>
            ))}
          </div>
        ) : null}

        {/* V4.3.1-W43B：这一批有归档产出时，给"迁错库了"一个正式出口。
            仍然走 ADR-0003：先看只读计划，再由用户审批执行。 */}
        {!running && (snapshot?.job_id ?? null) !== null && (counts.archived_new ?? 0) > 0 ? (
          <div className="field-row">
            <button
              className="btn tiny"
              onClick={() => setMigrateJobId(snapshot?.job_id ?? null)}
            >
              {t("迁错库了？迁移本批文献")}
            </button>
            <span className="hint-inline">
              {t("本批已归档 {n} 篇：先看迁移预览，确认后再执行", { n: counts.archived_new ?? 0 })}
            </span>
          </div>
        ) : null}

        {items.length ? (
          <div className="table-wrap stage2-results">
            <table className="table">
              <thead>
                <tr>
                  <th>DOI</th>
                  <th className="c-status">{t("状态")}</th>
                  <th className="c-status">{t("阶段")}</th>
                  <th className="c-reason">{t("原因")}</th>
                  <th>{t("标题")}</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item, index) => {
                  const key = `${item.doi ?? "row"}#${index}`;
                  const attempts = item.attempts ?? [];
                  const expandable = attempts.length > 0 || Boolean(item.detail);
                  const open = openDiag.has(key);
                  const reason = item.error_code
                    ? t(ERROR_LABEL[item.error_code] ?? item.error_code)
                    : "";
                  return (
                    <Fragment key={key}>
                      <tr
                        className={expandable ? `is-expandable${open ? " is-open" : ""}` : undefined}
                        onClick={expandable ? () => toggleDiag(key) : undefined}
                      >
                        <td className="mono ellip c-doi" title={item.doi ?? item.work_key ?? ""}>
                          {expandable ? (
                            <ChevronRight size={12} className="diag-caret" aria-hidden />
                          ) : null}
                          <IdentifierCell value={item.doi} t={t} />
                        </td>
                        <td className="c-status">
                          <span className={item.status === "failed" ? "badge warn" : "badge"}>
                            {t(STATUS_TEXT[item.status ?? ""] ?? "") || item.status || "—"}
                          </span>
                        </td>
                        <td className="c-status mono">{item.stage ?? "—"}</td>
                        <td className="c-reason ellip" title={item.error_code ?? ""}>
                          {reason ? <span className="badge warn">{reason}</span> : "—"}
                        </td>
                        <td
                          className="ellip c-title"
                          title={[item.detail, item.error_code].filter(Boolean).join(" · ")}
                        >
                          {item.title || item.detail || "—"}
                        </td>
                      </tr>
                      {open ? (
                        /* V4.2-W32B：这个类名**不能**叫 `diag-row`。`pages.css`（在
                           app.css 里排在 pipeline.css 之后）早已为设置页的环境自检
                           定义了 `.diag-row { display: flex }`——`<tr>` 一旦变成 flex
                           容器，里面的 `<td colSpan={5}>` 就被 block 化并塞进第 1 列：
                           ① `controls.css` 的 `.table tbody td { height: 36px }` 从
                           "最小高度"变成硬高度，11 条逐源尝试直接溢出并重绘盖在下面
                           几行上；② DOI 列被整条路径撑宽，标题列被挤到只剩一个字。 */
                        <tr className="stage2-diag-row">
                          <td colSpan={5}>
                            {item.detail ? <p className="diag-detail">{item.detail}</p> : null}
                            {attempts.length ? (
                              <ul className="diag-attempts">
                                {attempts.map((attempt, position) => {
                                  const channel = attemptChannel(attempt, item.detail);
                                  const cooldown = attempt.error_type === "COOLDOWN_SKIPPED"
                                    ? String(attempt.detail ?? "").trim()
                                    : "";
                                  return (
                                    <li key={`${attempt.source}-${position}`}>
                                      <span className="diag-source mono">{attempt.source}</span>
                                      <span className={`badge ${attemptTone(attempt.error_type)}`}>
                                        {attempt.error_type
                                          ? t(ERROR_LABEL[attempt.error_type] ?? attempt.error_type)
                                          : t("成功")}
                                        {attempt.http_status ? ` · ${attempt.http_status}` : ""}
                                      </span>
                                      {/* V4.3-W40B：这份 PDF 是谁搬进来的。 */}
                                      {channel ? (
                                        <span className="badge" title={channel}>
                                          {channel.startsWith(EXTERNAL_CHANNEL_PREFIX)
                                            ? `${t("外部下载器")} · ${
                                              channel.slice(EXTERNAL_CHANNEL_PREFIX.length)
                                            }`
                                            : t(CHANNEL_LABEL[channel] ?? channel)}
                                        </span>
                                      ) : null}
                                      {/* 冷却跳过不是失败：把"还剩多少秒"原样摆出来。 */}
                                      {cooldown ? (
                                        <span className="diag-cooldown">{cooldown}</span>
                                      ) : null}
                                      {attempt.url ? (
                                        <span className="diag-url mono ellip" title={attempt.url}>
                                          {attempt.url}
                                        </span>
                                      ) : null}
                                    </li>
                                  );
                                })}
                              </ul>
                            ) : null}
                          </td>
                        </tr>
                      ) : null}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="empty-note">
            {running ? t("正在处理首条…") : snapshot?.state === "IDLE" ? t("尚未开始") : t("无条目")}
          </p>
        )}
      </div>
            ),
          },
          {
            id: "stage3",
            title: t("校园网补齐"),
            minW: 4,
            minH: 2,
            node: (
      <div className="card">
        <div className="card-head">
          <span className="card-title">{t("Stage-3 浏览器补齐（校园网 / 知网）")}</span>
          <span className="stat-inline is-dotted is-warn">
            <span className="dot warn" aria-hidden />
            <b>{stage3?.unresolved_count ?? 0}</b> {t("未完成")}
          </span>
          {stage3?.skipped_rows ? (
            <span
              className="stat-inline"
              title={t("这些条目已按你的要求放弃：只标记作业条目，未删除任何文献或硬盘文件")}
            >
              <b>{stage3.skipped_rows}</b> {t("已放弃")}
            </span>
          ) : null}
          <span className="stat-inline">
            <b>{stage3?.staging_pdf_count ?? 0}</b> {t("暂存")}
          </span>
          <span className="stat-inline is-dotted" title={stage3?.chrome_running ? t("Chrome 已就绪") : t("Chrome 还没启动")}>
            <span className={`dot ${stage3?.chrome_running ? "ok" : "warn"}`} aria-hidden />
            Chrome :{stage3?.chrome_port ?? 9333}
          </span>
          <span className="spacer" />
          {exported?.prompt ? (
            <button className="icon-btn" title={t("复制提示词")} onClick={() => void copyPrompt()}>
              <ClipboardCopy size={14} />
            </button>
          ) : null}
        </div>

        {attention?.active ? (
          <div className="attention-bar" role="status">
            <ShieldAlert size={14} className="attention-icon" />
            <span className="attention-text">
              <b>{attention.publisher}</b>
              <span className="attention-meta">
                {t("{n} 篇 · {reason}", { n: attention.count, reason: attention.reason })}
              </span>
              {attention.message ? (
                <span className="attention-msg ellip" title={attention.message}>
                  {attention.message}
                </span>
              ) : null}
            </span>
            <span className="spacer" />
            <button className="btn" onClick={() => void focusChrome()}>
              <Pin size={12} /> {t("置顶 Chrome")}
            </button>
            <button
              className="btn primary"
              disabled={busy === "resume"}
              title={t("我已在该 Chrome 里人工完成验证码/登录，让模型接着补齐剩下的条目")}
              onClick={() => void resumePass2()}
            >
              <ShieldCheck size={12} /> {t("已验证，继续补齐")}
            </button>
            <button className="btn" onClick={() => void clearAttention()}>
              {t("已处理")}
            </button>
          </div>
        ) : null}

        {/* Stage-3 的主工作区：三个动作留在明面（补一轮 / 批量归档 / 移除已选），
            其余六个低频开关收进「更多工具 ▾」。原来这一行有 9 个按钮 + 一个
            复选框，窄屏下换三行——而真正每天点的只有中间那两个。

            V4.1-W29：**一个区块只能有一个主按钮**。原来「一键校园网补齐」和
            「批量校验归档」都是 `.btn.primary`，并排两个填充色块等于告诉用户
            "这两个一样重要"，于是两个都不重要。谁是主 CTA 由暂存区决定：已经
            有 PDF 落进 staging 时，下一步显然是归档；还没有时，下一步是去补齐。 */}
        {/* V4.4-W37B：知网确定性批量下 PDF（CDP）。只有存在知网候选或任务在跑时
            才出现；与「一键校园网补齐」互补——一条走确定性通道，一条走侧栏 Agent。
            这里**不**用 `.btn.primary`：Single-Primary-CTA 规定这一块同一时刻只能有
            一个实心主按钮，归属仍由 staging 里的 PDF 数决定。

            V4.3.1-W43B：按钮本身已经提升到下面的主操作栏（带角标、永远可见），
            这里只留**运行态控制面板**——进度、当前步骤、暂停/继续/停止与逐条诊断。 */}
        {cnkiCandidates.length > 0 || cnkiState !== "IDLE" ? (
          <div className="cnki-panel">
            <div className="cmd-bar cnki-bar">
              <span className="badge accent">{t("知网批量下 PDF（CDP）")}</span>
              <span className="hint-inline">
                {t("已归档 {ok} · 仅 CAJ {caj} · 待核实 {review} · 失败 {bad} / 共 {total}", {
                  ok: cnki?.archived ?? 0,
                  caj: cnki?.caj_only ?? 0,
                  review: cnki?.need_review ?? 0,
                  bad: cnki?.failed ?? 0,
                  total: cnkiTotal,
                })}
              </span>
              <span className="spacer" />
              <span className="muted mono">{cnkiDone}/{cnkiTotal} · {cnkiPercent}%</span>
            </div>
            <div
              className="cnki-progress"
              role="progressbar"
              aria-valuenow={cnkiDone}
              aria-valuemin={0}
              aria-valuemax={cnkiTotal}
            >
              <span
                className="cnki-progress-fill"
                style={{ width: `${cnkiPercent}%` }}
              />
            </div>
            <div className="cmd-bar cnki-bar">
              {cnkiStepText ? (
                <span className="hint-inline">{cnkiStepText}</span>
              ) : null}
              {cnki?.current_item?.title ? (
                <span className="hint-inline ellip" title={cnki.current_item.title}>
                  {cnki.current_item.title}
                </span>
              ) : null}
              <span className="spacer" />
              <button
                className="btn tiny"
                disabled={cnkiBusy || !cnkiCanPause}
                onClick={() => void pauseStage3Cnki()}
              >
                <Pause size={12} /> {t("暂停")}
              </button>
              <button
                className="btn tiny"
                disabled={cnkiBusy || !cnkiCanResume}
                onClick={() => void resumeStage3Cnki()}
              >
                <Play size={12} /> {t("继续")}
              </button>
              <button
                className="btn tiny subtle"
                disabled={cnkiBusy || !cnkiCanStop}
                onClick={() => void stopStage3Cnki()}
              >
                <Square size={12} /> {t("停止")}
              </button>
            </div>
            {cnkiState === "PAUSED_NEED_HUMAN" ? (
              <div className="cnki-pause">
                <strong>
                  {t("需要人工处理：{reason}", {
                    reason: t(CNKI_PAUSE_LABEL[cnki?.pause_reason ?? ""] ?? "登录"),
                  })}
                </strong>
                <span className="hint-inline">
                  {cnki?.pause_detail || t("请在 Chrome 完成验证后点击继续")}
                </span>
                <button className="btn tiny" onClick={() => void focusChrome()}>
                  <Pin size={12} /> {t("切回 Chrome")}
                </button>
                <button
                  className="btn tiny"
                  disabled={cnkiBusy || !cnkiCanResume}
                  onClick={() => void resumeStage3Cnki()}
                >
                  <Play size={12} /> {t("继续")}
                </button>
              </div>
            ) : null}
            {cnkiState === "PAUSED" ? (
              <div className="cnki-pause">
                <strong>{t("已暂停，可继续")}</strong>
                <span className="hint-inline">
                  {t("是你自己按的暂停：点「继续」从当前这一条接着跑")}
                </span>
              </div>
            ) : null}
            {cnki?.error ? (
              <span className="hint-inline is-warn" title={cnki.error.detail}>
                {cnki.error.code}
              </span>
            ) : null}
            {/* 逐条结果/诊断：默认折叠，有失败时自动展开。 */}
            {cnkiItems.length ? (
              <div className="cnki-diag">
                <button
                  className="btn tiny subtle"
                  onClick={() => {
                    playSound("expand");
                    setCnkiDiagOpen((open) => !open);
                  }}
                >
                  {cnkiDiagOpen
                    ? t("收起逐条结果")
                    : t("展开逐条结果（{n} 条）", { n: cnkiItems.length })}
                  {cnkiFailedItems.length
                    ? ` · ${t("其中 {n} 条需要看原因", { n: cnkiFailedItems.length })}`
                    : ""}
                </button>
                {cnkiDiagOpen ? (
                  <ul className="cnki-diag-list">
                    {cnkiItems.map((item, index) => (
                      <li key={`${item.item_id ?? item.job_item_id ?? index}`}>
                        <span
                          className={`badge${item.status_key === "archived" ? " ok"
                            : item.status_key === "failed" ? " warn" : ""}`}
                        >
                          {t(CNKI_ITEM_LABEL[item.status_key ?? ""] ?? item.status)}
                        </span>
                        <span className="cnki-diag-title ellip" title={item.title}>
                          {item.title || "—"}
                        </span>
                        {item.error_code ? (
                          <span className="mono cnki-diag-code" title={item.error_code}>
                            {item.error_code}
                          </span>
                        ) : null}
                        {item.detail ? (
                          <span className="hint-inline">{item.detail}</span>
                        ) : null}
                        {item.pdf_path ? (
                          <span className="mono ellip" title={item.pdf_path}>
                            {item.pdf_path}
                          </span>
                        ) : null}
                      </li>
                    ))}
                  </ul>
                ) : null}
              </div>
            ) : null}
          </div>
        ) : null}

        <div className="cmd-bar stage3-actions">
          <button
            className={`btn${stagingPdfCount === 0 ? " primary" : ""}`}
            disabled={busy === "oneclick"}
            title={t("启动 Chrome、导出未完成清单并送入侧栏 Agent，一次做完三步")}
            onClick={() => void oneClick()}
          >
            <Download size={13} /> {t("一键校园网补齐")}
          </button>
          <button
            className={`btn${stagingPdfCount > 0 ? " primary" : ""}`}
            disabled={busy === "import"}
            onClick={() => void runImport()}
          >
            <Hammer size={13} /> {t("批量校验归档")}
          </button>
          {/* V4.3.1-W43B（Q6）：知网入口**提升**到主操作栏，紧邻另外两个动作。
              有候选时带角标并高亮；没有候选也留在明面上（置灰 + 提示），用户不必
              再去猜"知网那条链藏在哪"。仍不用写死的 `.btn.primary`：这一块的实心
              主按钮归属由 staging 里的 PDF 数决定。 */}
          <button
            className={`btn${cnkiCount > 0 ? " is-cnki-ready" : ""}`}
            disabled={cnkiBusy || cnkiCount === 0 || cnkiRunning}
            title={
              cnkiCount > 0
                ? t("单标签页串行、随机间隔地逐条下载并归档；遇到登录/验证码会停下来等你")
                : t("待补齐清单里没有知网候选；等知网条目进了待补齐清单，这个按钮就会亮起来")
            }
            onClick={() => void startStage3Cnki()}
          >
            <Download size={13} /> {t("知网批量下 PDF（CDP）")}
            {cnkiCount > 0 ? <span className="chip-n">{cnkiCount}</span> : null}
          </button>
          {selectedVisible.length > 0 ? (
            <button
              className="btn subtle"
              disabled={dismissBusy}
              title={t("把勾选的条目从待补齐清单移除（不删除文献、不删除文件）")}
              onClick={() => void dismissRows({ job_item_ids: selectedVisible })}
            >
              <ListX size={13} /> {t("移除已选 ({n})", { n: selectedVisible.length })}
            </button>
          ) : null}
          <span className="spacer" />
          {/* V3.6-W25：放弃是"收尾"，不是"删除"。整批放弃影响面大，所以它留在
              弹层里，并且仍然要两步确认（确认态就长在面板里，不弹 window.confirm）。 */}
          <PopoverMenu
            label={t("更多工具")}
            className="cmd-trigger"
            trigger={<><Wrench size={13} /> {t("更多工具")}</>}
            align="end"
            width={268}
          >
            <button
              className="popover-item"
              disabled={busy === "chrome"}
              onClick={() => {
                playSound("tap");
                void launchChrome();
              }}
            >
              <span className="popover-icon"><Chrome size={13} /></span>
              <span className="popover-label">{t("启动 Chrome")}</span>
            </button>
            <button
              className="popover-item"
              disabled={busy === "focus" || !stage3?.chrome_running}
              title={
                stage3?.chrome_running
                  ? t("把 Campus Chrome 窗口拉到最前")
                  : t("Chrome 还没启动")
              }
              onClick={() => {
                playSound("tap");
                void focusChrome();
              }}
            >
              <span className="popover-icon"><Pin size={13} /></span>
              <span className="popover-label">{t("置顶 Chrome")}</span>
            </button>
            <button
              className="popover-item"
              disabled={busy === "export"}
              onClick={() => {
                playSound("tap");
                void exportManifest();
              }}
            >
              <span className="popover-icon"><FileDown size={13} /></span>
              <span className="popover-label">{t("导出清单")}</span>
            </button>
            {(stage3?.unresolved_count ?? 0) > 0 && stage3?.chrome_running ? (
              <button
                className="popover-item"
                disabled={busy === "resume"}
                title={t("按清单再补一轮：已落盘的跳过，只重试仍需人工的出版商")}
                onClick={() => {
                  playSound("tap");
                  void resumePass2();
                }}
              >
                <span className="popover-icon"><RefreshCw size={13} /></span>
                <span className="popover-label">{t("继续补齐")}</span>
              </button>
            ) : null}
            <div className="popover-sep" />
            <label className="popover-row" title={t("允许单页 PDF 归档")}>
              <input
                type="checkbox"
                checked={allowSinglePage}
                onChange={(event) => {
                  playSound("toggle");
                  setAllowSinglePage(event.target.checked);
                }}
              />
              <span className="popover-row-label">{t("允许单页")}</span>
            </label>
            {stage3Items.length ? (
              <>
                <div className="popover-sep" />
                {confirmClear ? (
                  <>
                    <p className="popover-note">
                      {t("确认放弃全部 {n} 条未完成？", { n: stage3Items.length })}
                    </p>
                    <button
                      className="popover-item is-danger"
                      disabled={dismissBusy}
                      onClick={() => {
                        playSound("warn");
                        void dismissRows({ dismiss_all: true });
                      }}
                    >
                      <span className="popover-icon"><ListX size={13} /></span>
                      <span className="popover-label">
                        {dismissBusy ? t("处理中…") : t("确认清空")}
                      </span>
                    </button>
                    <button
                      className="popover-item"
                      onClick={() => {
                        playSound("tap");
                        setConfirmClear(false);
                      }}
                    >
                      <span className="popover-label">{t("取消")}</span>
                    </button>
                  </>
                ) : (
                  <button
                    className="popover-item"
                    disabled={dismissBusy}
                    title={t("把本作业所有未完成条目一次性标记为放弃（不删除文献与文件）")}
                    onClick={() => {
                      playSound("tap");
                      setConfirmClear(true);
                    }}
                  >
                    <span className="popover-icon"><ListX size={13} /></span>
                    <span className="popover-label">{t("清空未完成")}</span>
                  </button>
                )}
              </>
            ) : null}
          </PopoverMenu>
        </div>
        {activityLabel ? <ActivityBar label={activityLabel} stepKey={activityLabel} /> : null}

        {imported ? (
          <div className="chips">
            <span className="badge ok">{imported.imported} {t("归档")}</span>
            {Object.entries(imported.counts).map(([status, number]) => (
              <span key={status} className="chip static">
                {status}
                <span className="chip-n">{number}</span>
              </span>
            ))}
            <span className="badge">{imported.scanned} {t("扫描")}</span>
          </div>
        ) : null}

        {imported && failureRows(imported).length ? (
          <div className="import-failures">
            <div className="card-head">
              <span className="card-title">
                {t("{n} 篇未通过归档", { n: failureRows(imported).length })}
              </span>
              <span className="spacer" />
              <span className="hint-inline">
                {t("文件仍留在 staging，修好书目或确认可单页后可重试")}
              </span>
            </div>
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th>{t("文件")}</th>
                    <th>DOI</th>
                    <th className="c-status">{t("状态")}</th>
                    <th className="c-status">{t("错误码")}</th>
                    <th>{t("说明")}</th>
                  </tr>
                </thead>
                <tbody>
                  {failureRows(imported).map((item, index) => (
                    <tr key={`${item.file ?? "row"}-${index}`}>
                      <td className="mono ellip" title={item.file ?? ""}>
                        {item.file ?? "—"}
                      </td>
                      <td className="mono ellip" title={item.doi ?? ""}>
                        {item.doi || "—"}
                      </td>
                      <td className="c-status">
                        <span className="badge warn">{item.status}</span>
                      </td>
                      <td className="c-status mono ellip" title={item.error_code ?? ""}>
                        {item.error_code || "—"}
                      </td>
                      <td className="ellip" title={item.detail ?? ""}>
                        {item.detail || "—"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        ) : null}

        {publisherGroups.length ? (
          <div className="publisher-bar">
            <button
              className={`pub-tab${publisherFilter ? "" : " is-active"}`}
              onClick={() => setPublisherFilter("")}
            >
              {t("全部")}
              <span className="pub-n">{stage3Items.length}</span>
            </button>
            {inlinePublishers.map((group) => (
              <button
                key={group.publisher_hint}
                className={`pub-tab${publisherFilter === group.publisher_hint ? " is-active" : ""}${
                  group.tier === "low_friction" ? " is-low" : ""
                }`}
                title={group.tier === "low_friction" ? t("一般无需人工验证") : t("常需要登录或验证")}
                onClick={() => setPublisherFilter(group.publisher_hint)}
              >
                {group.publisher_hint}
                <span className="pub-n">{group.count}</span>
              </button>
            ))}
            {overflowPublishers.length ? (
              <PopoverMenu
                label={t("更多来源")}
                className="cmd-trigger pub-more"
                active={overflowActive}
                trigger={
                  <>
                    {t("更多来源")}
                    <span className="pub-n">{overflowPublishers.length}</span>
                  </>
                }
                align="start"
                width={232}
                items={overflowPublishers.map((group) => ({
                  id: group.publisher_hint,
                  label: group.publisher_hint,
                  icon: (
                    <span
                      className={`dot ${group.tier === "low_friction" ? "ok" : "warn"}`}
                      aria-hidden
                    />
                  ),
                  hint: String(group.count),
                  checked: publisherFilter === group.publisher_hint,
                  onSelect: () => setPublisherFilter(group.publisher_hint),
                }))}
              />
            ) : null}
          </div>
        ) : null}

        {visibleItems.length ? (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th className="c-check">
                    <input
                      type="checkbox"
                      className="row-check"
                      checked={allVisibleSelected}
                      ref={(node) => {
                        // 半选不是装饰：它区分"我勾了当前筛选全部"与"我只勾了几行"。
                        if (node) node.indeterminate = selectedVisible.length > 0 && !allVisibleSelected;
                      }}
                      title={t("全选当前筛选的 {n} 条", { n: selectableIds.length })}
                      aria-label={t("全选当前筛选的 {n} 条", { n: selectableIds.length })}
                      onChange={toggleDismissAll}
                    />
                  </th>
                  <th>DOI</th>
                  <th className="c-status">{t("来源")}</th>
                  <th className="c-status">{t("错误")}</th>
                  <th>{t("标题")}</th>
                  <th>{t("建议文件名")}</th>
                  <th className="c-act" aria-label={t("移除")} />
                </tr>
              </thead>
              <tbody>
                {visibleItems.slice(0, 60).map((item, index) => {
                  const rowId = item.job_item_id;
                  const checked = typeof rowId === "number" && dismissSelected.has(rowId);
                  return (
                    <tr
                      key={`${item.job_item_id}-${index}`}
                      className={checked ? "is-selected" : undefined}
                      onPointerEnter={() => {
                        if (typeof rowId === "number") {
                          stage3Select.handleItemPointerEnter(String(rowId));
                        }
                      }}
                      onContextMenu={(event) =>
                        openMenu(
                          event,
                          unresolvedMenu(rowId, item.doi),
                          item.title ?? item.doi ?? undefined,
                        )
                      }
                    >
                      <td className="c-check">
                        <input
                          type="checkbox"
                          className="row-check"
                          checked={checked}
                          disabled={typeof rowId !== "number"}
                          title={t("选中这一条")}
                          aria-label={t("选中 {target}", {
                            target: item.doi ?? item.title ?? t("该条"),
                          })}
                          /* V4.3.1-W43B：鼠标交给 pointer 事件（刷选从这里起手），
                             `onChange` 只接键盘——否则点一下会翻转两次。 */
                          onPointerDown={(event) => {
                            if (typeof rowId === "number") {
                              setConfirmClear(false);
                              stage3Select.handleCheckPointerDown(String(rowId), event);
                            }
                          }}
                          onChange={(event) => {
                            if (typeof rowId !== "number") return;
                            if (event.nativeEvent instanceof MouseEvent
                              && event.nativeEvent.detail > 0) return;
                            toggleDismissOne(rowId, {
                              shiftKey: (event.nativeEvent as MouseEvent).shiftKey === true,
                            });
                          }}
                        />
                      </td>
                      <td className="mono ellip" title={item.doi ?? item.work_key ?? ""}>
                        <IdentifierCell value={item.doi} t={t} />
                      </td>
                      <td className="c-status">
                        <span className="badge">{item.publisher_hint ?? "unknown"}</span>
                      </td>
                      <td className="c-status mono ellip" title={item.error_code ?? ""}>
                        {item.error_code === "CAJ_ONLY" ? (
                          <span
                            className="badge warn caj-only"
                            title={t("知网只提供 CAJ 格式：需要人工下载后回到页面归档")}
                          >
                            {t("仅 CAJ（需人工）")}
                          </span>
                        ) : (item.error_code ?? "—")}
                      </td>
                      <td className="ellip c-title" title={item.title ?? ""}>{item.title || "—"}</td>
                      <td className="mono ellip" title={item.suggested_filename ?? ""}>
                        {item.suggested_filename ?? "—"}
                      </td>
                      <td className="c-act">
                        <button
                          className="btn tiny subtle"
                          disabled={typeof rowId !== "number" || dismissBusy}
                          title={t("从待补齐列表移除这一条（不删除文献与文件）")}
                          onClick={() => {
                            if (typeof rowId === "number") void dismissRows({ job_item_ids: [rowId] });
                          }}
                        >
                          {t("移除")}
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : (
          <EmptyState
            icon={<ShieldCheck size={18} />}
            title={publisherFilter ? t("该出版商下没有未完成条目") : t("暂无未完成条目")}
            hint={
              publisherFilter
                ? t("换一个出版商，或点「全部」看整个作业")
                : t("Stage-2 跑完后，需要人工处理的条目会出现在这里")
            }
            action={
              publisherFilter ? (
                <button className="btn" onClick={() => setPublisherFilter("")}>
                  {t("全部")}
                </button>
              ) : undefined
            }
          />
        )}
      </div>
            ),
          },
        ]}
      />
      {/* V4.3.1-W43B：迁错库的事后补救（按本批 job_id 生成只读计划，再审批执行）。 */}
      {migrateJobId !== null ? (
        <MigrateLibraryModal
          libraries={libraries}
          jobId={migrateJobId}
          onClose={() => setMigrateJobId(null)}
          onNotice={onNotice}
          onDone={() => {
            setMigrateJobId(null);
            void loadLibraries();
            void loadStage3();
            onOverviewRefresh();
          }}
        />
      ) : null}
      {/* 右键菜单走 portal，放在页面根节点上：卡片被拖成任意尺寸都不会裁掉它。 */}
      <ContextMenu menu={menu} onClose={closeMenu} />
    </div>
  );
}

function shortDoi(doi: string): string {
  return doi.length > 34 ? `${doi.slice(0, 32)}…` : doi;
}

/** 批量归档里除 SUCCESS / ALREADY_ARCHIVED 之外的都算「没进去」，必须让用户看见。 */
const IMPORT_FAILURE_STATUSES = new Set([
  "ERROR",
  "NEED_REVIEW",
  "INVALID_PDF",
  "SINGLE_PAGE_PREVIEW",
  "AMBIGUOUS",
  "UNMATCHED",
  "NEED_APPROVAL",
]);

function failureRows(payload: Stage3ImportPayload) {
  return (payload.items ?? []).filter((item) => IMPORT_FAILURE_STATUSES.has(item.status));
}

type T = (key: string, vars?: Record<string, string | number>) => string;

function failureCodes(
  rows: Array<{ error_code?: string | null; status: string }>,
  t: T,
): string {
  const codes = Array.from(
    new Set(rows.map((row) => row.error_code || row.status).filter(Boolean)),
  );
  return codes.slice(0, 3).join(t("、")) + (codes.length > 3 ? t(" 等") : "");
}
