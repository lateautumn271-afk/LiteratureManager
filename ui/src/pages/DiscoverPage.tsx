import { Fragment, memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Bot,
  CheckCheck,
  ChevronDown,
  ClipboardPaste,
  CircleHelp,
  Copy,
  Download,
  ExternalLink,
  FileText,
  Filter,
  FolderOpen,
  Pause,
  Play,
  RefreshCw,
  Search,
  SearchCheck,
  Settings2,
  ShieldCheck,
  Square,
  Undo2,
  Upload,
  X,
} from "lucide-react";
import { ApiError, api, streamTask } from "../api";
import ActivityBar from "../components/ActivityBar";
import CollapsibleBar from "../components/CollapsibleBar";
import EmptyState from "../components/EmptyState";
import { useLayoutSlot } from "../components/LayoutRegistry";
import ModuleGrid, { type GridHandle, type GridPreset } from "../components/ModuleGrid";
import PopoverMenu, { type PopoverEntry } from "../components/PopoverMenu";
import { formatDuration } from "../components/TaskProgressBar";
import VirtualRows from "../components/VirtualRows";
import useMultiSelect from "../hooks/useMultiSelect";
import { playSound } from "../sound";
import type {
  AdjudicationResultPayload,
  BibRecordDict,
  CnkiCaptureResult,
  CnkiEnrichStatus,
  DiscoverPayload,
  DiscoverSessionRowsQuery,
  DiscoverTaskSnapshot,
  DiscoveryCandidatesPayload,
  DiscoverySessionSummary,
  GrobidStatus,
  LibraryEntry,
  LookupPayload,
  SessionSelection,
  SessionQueueHandoff,
  SettingsSection,
  ZoteroCollection,
  ZoteroImportMissingPayload,
  ZoteroMissingItem,
  ZoteroMissingPayload,
} from "../types";
import { useT } from "../i18n";
import {
  CNKI_PAUSE_LABEL,
  hasBibliographicCore,
  hasCjk,
  isQueueableRecord,
  recordDegreeLabel,
  recordIdentifierBadge,
} from "../lib/workKey";

interface Props {
  onQueue: (records: BibRecordDict[]) => void;
  /**
   * V4.3-W34：会话态的「送入下载队列」。
   *
   * 与 `onQueue` 互斥：会话态只交一个 `session_id + selection`（几百字节），
   * 完整数据留在 `sessions.sqlite3` 里由 Stage-2 按需取——5,000 条也不会 413。
   */
  onQueueSession?: (handoff: SessionQueueHandoff) => void;
  onOpenHelp: (anchor: string) => void;
  /** 「配置启动途径」直接跳设置页的常规 tab（GROBID 卡就在那儿）。 */
  onOpenSettings: (section: SettingsSection) => void;
  /** Zotero 回流导入后直接跳到下载页：任务已经在库里，不需要再入队一遍。 */
  onOpenQueue: () => void;
  /**
   * V3.5-W24：把一段提示词送进侧栏 Agent。
   *
   * 裁决不是进程内 LLM：脚本只写批次文件，真正的判断发生在用户看得见的侧栏里，
   * 结论再由服务端复核。终端起不来时调用方会抛错，页面据此给出「手动粘贴」的提示。
   */
  onSendToTerminal: (prompt: string) => Promise<void>;
  /**
   * V3.6-W25：文献库交过来的一批本地 PDF 路径。
   *
   * `id` 是防重放令牌——同一个载荷只会被消费一次，消费完立刻回调清空。这样
   * 用户再次切回发现页时，看到的是自己上一次的暂存状态，而不是一份被"重放"的旧
   * 选择。
   */
  handoff?: { id: number; paths: string[] } | null;
  onHandoffConsumed?: () => void;
  /**
   * V4.3.1-W43B：下载目标文献库（由 App 统一持有，默认空串）。
   *
   * 「送入下载队列」之前必须选好——队列只是"要下哪些"，目标库才是"下到哪儿"。
   * 没选就不许提交，界面上直接给出选库入口。
   */
  targetLibraryId?: string;
  onTargetLibraryChange?: (id: string) => void;
}

type Status = "confirmed" | "review" | "not_found";

const STATUS_LABEL: Record<Status, string> = {
  confirmed: "已确认",
  review: "待核实",
  not_found: "未找到",
};

const STATUS_CLASS: Record<Status, string> = {
  confirmed: "badge ok",
  review: "badge warn",
  not_found: "badge",
};

/** 芯片顺序固定：DIRECT（引文自带）→ A（自动）→ B（人工/模型）→ C（未定）。 */
const TIER_ORDER: ReadonlyArray<string> = ["DIRECT", "A", "B", "C"];

/** 与后端 `MAX_BATCH_FILES` 同一个上限：超出的部分在前端就挡掉，不发请求。
 *  V4.3-W34：后端 Wave 33A 已把上限提到 2000，前端跟着提——旧的前端 50 篇墙
 *  比后端更早把用户挡住，用户看到的是"最多 50 个文件"而不是后端真正的能力。 */
const MAX_STAGE_FILES = 2000;

/**
 * V4.4-W35B：前端认的文件后缀，**与后端 `DISCOVER_SUFFIXES` 逐项一致**。
 *
 * `.ris` / `.enw` 是中文题录（CNKI / 万方 / 维普导出）的常见格式，Wave 35A 后端
 * 已经能解析；前端此前只放行 `.pdf/.txt/.json`，用户选不到、拖进来也被静默忽略。
 */
const DISCOVER_SUFFIXES = [".pdf", ".txt", ".json", ".ris", ".enw"] as const;
const DISCOVER_ACCEPT = DISCOVER_SUFFIXES.join(",");

function hasDiscoverSuffix(name: string): boolean {
  const lower = String(name ?? "").trim().toLowerCase();
  return DISCOVER_SUFFIXES.some((suffix) => lower.endsWith(suffix));
}

/** 任务落地状态：SSE 收到其中之一就立刻收尾并断开流。 */
const TERMINAL_STATES = new Set(["done", "cancelled", "error"]);

/** 展开的核验抽屉占的额外高度（px）：虚拟滚动按它做高度补偿。
 *  取值只影响滚动条长度与滚到展开行时的定位精度，不影响布局本身。 */
const REVIEW_ROW_HEIGHT = 320;

/** V4.3-W34：会话分页的每页条数。服务端上限是 1000，500 是首屏与响应体之间的折中。 */
const SESSION_PAGE_SIZE = 500;

/** V4.3-W34：「Agent 已拒」在服务端要查两个 verdict，各取一页（服务端上限）。 */
const SESSION_REJECTED_PAGE = 1000;

const PRESETS: GridPreset[] = [
  {
    id: "balanced",
    label: "均衡",
    hint: "上下排布，结果撑满下方",
    sizes: {
      input: { w: 12, h: 2 },
      zotero: { w: 12, h: 2 },
      cnki: { w: 12, h: 2 },
      results: { w: 12, h: 4 },
    },
  },
  {
    id: "split",
    label: "宽屏分栏",
    hint: "左输入 5 · 右结果 7",
    /* V4.3.2-W47B：旧的 `input(5) zotero(7) cnki(7) results(7)` 没有 order，按声明
       顺序排下来 cnki(7) 折到第二行左侧、results(7) 折到第三行左侧，右边空出 5 列。
       现在显式排成两整行：上排 zotero(6)+cnki(6)=12，下排 input(5)+results(7)=12。
       `sanitizeLayout` 命中内置预设时会取这份最新定义，已选过 split 的用户重启即生效。 */
    order: ["zotero", "cnki", "input", "results"],
    sizes: {
      zotero: { w: 6, h: 2 },
      cnki: { w: 6, h: 2 },
      input: { w: 5, h: 6 },
      results: { w: 7, h: 6 },
    },
  },
  {
    id: "list",
    label: "列表优先",
    hint: "精简输入，超大结果表",
    sizes: {
      input: { w: 12, h: 2 },
      zotero: { w: 12, h: 2 },
      cnki: { w: 12, h: 2 },
      results: { w: 12, h: 6 },
    },
  },
];

/** "Copy as path" wraps the value in quotes; nobody wants those in the request. */
function cleanPath(raw: string): string {
  let text = String(raw ?? "").replace(/[\u200b\ufeff]/g, "").trim();
  for (let round = 0; round < 3; round += 1) {
    const edge = text[0];
    if (text.length >= 2 && edge === text[text.length - 1] && (edge === '"' || edge === "'")) {
      text = text.slice(1, -1).trim();
    } else {
      break;
    }
  }
  return text;
}

function looksLikePath(text: string): boolean {
  const value = cleanPath(text);
  return /^[A-Za-z]:[\\/]/.test(value) || value.startsWith("\\\\") || value.startsWith("/");
}

/** 「https://doi.org/10.x/y」「doi:10.x/y」→「10.x/y」；核对面板的输入框只收裸 DOI。 */
function stripDoiPrefix(raw: string): string {
  return String(raw ?? "")
    .trim()
    .replace(/^https?:\/\/(?:dx\.)?doi\.org\//i, "")
    .replace(/^doi:\s*/i, "")
    .trim();
}

/** 与后端 `dofe.is_doi` 同形状：看不懂的就别送去联网查询。 */
const DOI_SHAPE = /^10\.\d{4,9}\/\S{1,255}$/;

function isDoiLike(raw: string): boolean {
  return DOI_SHAPE.test(stripDoiPrefix(raw));
}

/** 默认勾选＝后端已经确认过**且能进队列**的条目；待核实的必须人工过手。
 *  V4.4-W35B：口径从「已确认且带 DOI」放宽到 `isQueueableRecord`——无 DOI 的
 *  中文文献只要题名 + 作者 + 年份齐全（或带平台标识），默认就勾上。 */
function defaultSelection(rows: BibRecordDict[]): Set<number> {
  const picked = new Set<number>();
  rows.forEach((record, index) => {
    if (isQueueableRecord(record)) picked.add(index);
  });
  return picked;
}

/**
 * V4.0-W26：这一行**还没有**任何正式裁决结论。
 *
 * 修复的线上故障：一批 378 条待核实引文，第一批裁决 100 条（8 确认 / 92 拒绝）
 * 之后，前端仍然只按 `confirmation_status !== "confirmed"` 数待裁决，于是那 92 条
 * 被拒条目留在池子里，第二次点击又原样重发同一批，游标永远停在 370。判定必须
 * 同时看 `adjudication_verdict`——`rejected` / `blocked` 也是结论。
 */
function isUnadjudicated(record: BibRecordDict): boolean {
  return record.confirmation_status !== "confirmed" && !record.adjudication_verdict;
}

/** 已经有结论、但结论不是"确认"的行（被拒 / 被拦）：可以随时回看理由。 */
function isAdjudicatedRejected(record: BibRecordDict): boolean {
  return record.adjudication_verdict === "rejected" || record.adjudication_verdict === "blocked";
}

/** 路径的显示名：`…\Papers\ref.pdf` → `ref.pdf`（两种分隔符都认）。 */
function baseName(path: string): string {
  const normalized = cleanPath(path).replace(/[\\/]+$/, "");
  const cut = Math.max(normalized.lastIndexOf("/"), normalized.lastIndexOf("\\"));
  return cut === -1 ? normalized : normalized.slice(cut + 1) || normalized;
}

/** 同一个文件被拖两次不该变成两份上传：按名字+大小+修改时间认身份。 */
function fileKey(file: File): string {
  return `${file.name}::${file.size}::${file.lastModified}`;
}

/**
 * 入队时剥掉批量专用字段。
 *
 * Stage-2 只认 `BibRecord` 的字段，`row_id` / `sources` / `candidates` 是发现页
 * 自己的账本；留在请求体里虽然会被后端过滤掉，但没有理由让它上路。
 *
 * V4.0-W26：`adjudication_verdict` 与 `adjudication_reason` 同样剥掉——它们是
 * 这一页的**游标与说明**，不是书目字段，更不该跟着条目进下载队列。
 */
function toQueueRecord(record: BibRecordDict): BibRecordDict {
  const { row_id: _rowId, sources: _sources, source_count: _count,
    candidates: _candidates, script_note: _note,
    adjudication_verdict: _verdict, adjudication_reason: _reason, ...rest } = record;
  return rest;
}

/**
 * V4.3-W34：会话队列的**预览**行——保留 `row_id`。
 *
 * 会话态下 `previewRows` 永远不会进请求体（Stage-2 走 `session_id + selection`），
 * 所以「剥掉 `row_id`」这条本地态的规矩在这里不适用；相反，下载页要靠 `row_id`
 * 才能把一行从 `selection` 里移出去。游标字段照样剥掉。
 */
function toPreviewRecord(record: BibRecordDict): BibRecordDict {
  return { ...toQueueRecord(record), row_id: record.row_id };
}

/* V4.3-W33B：结果行抽成 `React.memo` + 表格虚拟滚动。
 *
 * 3,000 条结果 × 9 列 = 27,000 个 `<td>`。勾一个复选框，`selected` 变了，
 * 整张表重渲染一遍——而 2,999 行的输出与上一次逐字节相同。`memo` 之后只有
 * 真正变了的那一行重渲染；`VirtualRows` 再把真实 DOM 压到二三十行。
 *
 * 回调通过 `actions` 传进来，且 `actions` 的引用是稳定的（父组件用 ref 转发
 * 最新闭包）——否则每次渲染都是新函数，`memo` 等于没写。 */
interface RowActions {
  toggle: (index: number) => void;
  /** V4.3.1-W43B（Q5）：刷选起手——复选框上按下左键。 */
  checkPointerDown: (index: number, event: { button: number; shiftKey: boolean }) => void;
  /** 刷选途经：指针进入另一行。 */
  itemPointerEnter: (index: number) => void;
  /** 行内非按钮区域的 Shift+点击：按锚点区间连选。 */
  rowShiftClick: (index: number, event: { shiftKey: boolean }) => void;
  undoRow: (index: number) => void;
  confirmRow: (index: number) => void;
  toggleReview: (index: number) => void;
  markVerified: (index: number) => void;
  lookupRow: (index: number) => Promise<void>;
  copyDoi: (doi: string) => Promise<void>;
  setDraftDoi: (value: string) => void;
  closeReview: () => void;
}

interface RowReviewState {
  draftDoi: string;
  lookupBusy: boolean;
  lookup: LookupPayload | null;
  note: string;
}

interface ResultRowProps {
  record: BibRecordDict;
  index: number;
  isOpen: boolean;
  canPick: boolean;
  checked: boolean;
  showSourceColumn: boolean;
  /** 只有展开的那一行才传：其余行拿到 `null`，`memo` 才能挡住重渲染。 */
  review: RowReviewState | null;
  actions: RowActions;
  t: (key: string, vars?: Record<string, string | number>) => string;
}

const ResultRow = memo(function ResultRow({
  record,
  index,
  isOpen,
  canPick,
  checked,
  showSourceColumn,
  review,
  actions,
  t,
}: ResultRowProps) {
  const statusKey = record.confirmation_status as Status;
  const hasDoi = Boolean(record.doi) && isDoiLike(record.doi ?? "");
  /** V4.4-W35B：无 DOI 的中文文献不必硬凑一个不存在的 DOI——题名 + 作者 + 年份
   *  齐全就可以人工确认；有 DOI 的仍然走原来的 DOI 形状校验。 */
  const canConfirm = hasDoi || (!record.doi && hasBibliographicCore(record));
  const identifier = recordIdentifierBadge(record, t);
  const degreeLabel = recordDegreeLabel(record, t);
  const draftDoi = review?.draftDoi ?? "";
  const lookup = review?.lookup ?? null;
  return (
    <Fragment>
      <tr
        className={`${canPick ? "" : "is-muted"}${isOpen ? " is-open" : ""}`}
        onPointerEnter={() => {
          if (canPick) actions.itemPointerEnter(index);
        }}
        onClick={(event) => {
          /* V4.3.1-W43B（Q5）：行内**非按钮**区域按住 Shift 点击＝按锚点区间连选。
             点在按钮 / 输入框 / 链接上不算——那些是"确认""撤销""复制 DOI"，
             顺手把一串行勾上不是用户想要的。 */
          if (!canPick || !event.shiftKey) return;
          const target = event.target as HTMLElement | null;
          if (target?.closest("button, a, input, select, textarea, label")) return;
          actions.rowShiftClick(index, { shiftKey: true });
        }}
      >
        <td className="c-check">
          <input
            type="checkbox"
            checked={canPick && checked}
            disabled={!canPick}
            title={canPick ? "" : t("未确认或缺少可识别书目信息，不可入队")}
            /* V4.3.1-W43B：鼠标交给 pointer 事件（刷选从这里起手），`onChange`
               只接键盘——否则点一下会翻转两次。 */
            onPointerDown={(event) => {
              if (canPick) actions.checkPointerDown(index, event);
            }}
            onChange={(event) => {
              if (!canPick) return;
              if (event.nativeEvent instanceof MouseEvent && event.nativeEvent.detail > 0) return;
              actions.rowShiftClick(index, {
                shiftKey: (event.nativeEvent as MouseEvent).shiftKey === true,
              });
            }}
          />
        </td>
        <td className="c-num">{index + 1}</td>
        <td className="c-tier">
          <span className="badge tier">{record.tier ?? "C"}</span>
        </td>
        <td className="c-status">
          <span className={STATUS_CLASS[statusKey] ?? "badge"}>
            {t(STATUS_LABEL[statusKey] ?? statusKey)}
          </span>
        </td>
        <td className="mono ellip" title={identifier?.title ?? record.doi ?? ""}>
          {record.doi ? record.doi : identifier ? (
            <span className="badge id-badge" title={identifier.title}>{identifier.label}</span>
          ) : "—"}
          {degreeLabel ? (
            <span className="badge degree-badge" title={record.institution ?? ""}>
              {degreeLabel}
            </span>
          ) : null}
        </td>
        <td className="ellip c-title" title={record.title ?? ""}>
          {record.title || record.raw_citation || "—"}
          {isAdjudicatedRejected(record) ? (
            <span className="badge reject-tag" title={record.adjudication_reason}>
              {record.adjudication_verdict === "blocked" ? t("已拦截") : t("已拒")}
            </span>
          ) : null}
        </td>
        {showSourceColumn ? (
          <td className="c-source">
            {(record.sources?.length ?? 0) > 0 ? (
              <span
                className="badge source-badge"
                title={(record.sources ?? []).join("\n")}
              >
                {(record.sources?.length ?? 0) >= 2
                  ? `×${record.sources?.length}`
                  : baseName(record.sources?.[0] ?? "")}
              </span>
            ) : null}
          </td>
        ) : null}
        <td className="c-year">{record.year ?? ""}</td>
        <td className="c-ops">
          <div className="row-ops">
            {record.decided_by === "human" ? (
              <>
                <span className="badge ok" title={t("由人工核实确认")}>
                  {t("已确认")} · {t("人工")}
                </span>
                <button
                  className="icon-btn mini"
                  title={t("撤销人工确认，回到解析结果")}
                  onClick={() => actions.undoRow(index)}
                >
                  <Undo2 size={12} />
                </button>
              </>
            ) : record.decided_by === "llm" ? (
              <>
                <span
                  className="badge ok"
                  title={record.adjudication_reason
                    || t("由侧栏 Agent 裁决确认（已过服务端硬门）")}
                >
                  {t("已确认")} · Agent
                </span>
                <button
                  className="icon-btn mini"
                  title={t("撤销 Agent 确认，回到解析结果")}
                  onClick={() => actions.undoRow(index)}
                >
                  <Undo2 size={12} />
                </button>
              </>
            ) : record.confirmation_status === "review" ? (
              <button
                className="btn tiny"
                disabled={!canConfirm}
                title={canConfirm
                  ? (hasDoi
                    ? t("人工确认这条 DOI（档位记为 B）")
                    : t("人工确认这条无 DOI 的中文文献（凭题名 + 作者 + 年份）"))
                  : t("先补一个合法 DOI，或补齐题名 + 作者 + 年份才能确认")}
                onClick={() => actions.confirmRow(index)}
              >
                <ShieldCheck size={12} /> {t("确认")}
              </button>
            ) : null}
            <button
              className={`btn tiny subtle${isOpen ? " is-on" : ""}`}
              title={t("展开原始引文、改 DOI、联网核对")}
              onClick={() => actions.toggleReview(index)}
            >
              <SearchCheck size={12} /> {t("核对")}
            </button>
          </div>
        </td>
      </tr>
      {isOpen ? (
        <tr className="review-row">
          <td colSpan={showSourceColumn ? 9 : 8}>
            <div className="review-panel">
              <div className="review-block">
                <span className="review-label">{t("原始引文")}</span>
                <p className="review-raw">
                  {record.raw_citation || t("（该条目没有留下原始引文）")}
                </p>
              </div>
              {record.adjudication_reason ? (
                <div className="review-block">
                  <span className="review-label">{t("Agent 裁决理由")}</span>
                  <p className="review-meta">{record.adjudication_reason}</p>
                </div>
              ) : null}
              {/* V4.4-W35B：中文题录的扩展字段——来源链接、学位单位、期号、平台键。
                  只在这一行展开时出现，平时一行都不占。 */}
              {record.source_url || record.institution || record.issue || record.work_key ? (
                <div className="review-block">
                  <span className="review-label">{t("中文题录扩展")}</span>
                  <p className="review-meta">
                    {[
                      record.institution,
                      record.issue ? `${t("期号")} ${record.issue}` : "",
                      record.work_key,
                    ].filter(Boolean).join(" · ")}
                    {record.source_url ? (
                      <>
                        <br />
                        <a href={record.source_url} target="_blank" rel="noreferrer noopener">
                          {record.source_url}
                        </a>
                      </>
                    ) : null}
                  </p>
                </div>
              ) : null}
              <div className="review-block">
                <span className="review-label">DOI</span>
                <div className="toolbar">
                  <label className="search is-grow">
                    <Search size={13} />
                    <input
                      className="input bare mono"
                      placeholder="10.xxxx/xxxxx"
                      value={draftDoi}
                      spellCheck={false}
                      onChange={(event) => actions.setDraftDoi(event.target.value)}
                      onKeyDown={(event) => {
                        if (event.key === "Enter") {
                          event.preventDefault();
                          void actions.lookupRow(index);
                        }
                      }}
                    />
                  </label>
                  <button
                    className="btn tiny"
                    disabled={review?.lookupBusy ?? false}
                    onClick={() => void actions.lookupRow(index)}
                  >
                    <RefreshCw size={12} /> {t("联网拉取书目")}
                  </button>
                  <button
                    className="btn tiny subtle"
                    disabled={!stripDoiPrefix(draftDoi)}
                    onClick={() => void actions.copyDoi(stripDoiPrefix(draftDoi))}
                  >
                    <Copy size={12} /> {t("复制 DOI")}
                  </button>
                  <button
                    className="btn tiny subtle"
                    disabled={!isDoiLike(draftDoi)}
                    onClick={() => window.open(
                      `https://doi.org/${stripDoiPrefix(draftDoi)}`,
                      "_blank",
                      "noopener",
                    )}
                  >
                    <ExternalLink size={12} /> doi.org
                  </button>
                </div>
              </div>
              {lookup?.found ? (
                <div className="review-block">
                  <span className="review-label">{t("注册接口")}</span>
                  <p className="review-meta">
                    <strong>{lookup.metadata.title || t("（无标题）")}</strong>
                    <br />
                    {[
                      lookup.metadata.authors.join(", "),
                      lookup.metadata.journal,
                      lookup.metadata.year,
                      lookup.metadata.volume
                        ? `vol. ${lookup.metadata.volume}`
                        : "",
                      lookup.metadata.pages,
                      lookup.metadata.kind,
                    ].filter(Boolean).join(" · ") || t("（无作者/期刊信息）")}
                  </p>
                </div>
              ) : null}
              {lookup && !lookup.found ? (
                <div className="review-block">
                  <span className="review-label">{t("注册接口")}</span>
                  <p className="review-meta">
                    {lookup.doi} {t("查不到，请核对 DOI 或原始引文后再确认")}
                  </p>
                </div>
              ) : null}
              <div className="toolbar">
                {review?.note ? <span className="hint-inline">{review.note}</span> : null}
                <span className="spacer" />
                <button
                  className="btn tiny subtle"
                  onClick={() => actions.closeReview()}
                >
                  {t("收起")}
                </button>
                <button
                  className="btn tiny primary"
                  onClick={() => actions.markVerified(index)}
                >
                  <ShieldCheck size={12} /> {t("标记为已核实并勾选")}
                </button>
              </div>
            </div>
          </td>
        </tr>
      ) : null}
    </Fragment>
  );
});

export default function DiscoverPage({
  onQueue,
  onQueueSession,
  onOpenHelp,
  onOpenSettings,
  onOpenQueue,
  onSendToTerminal,
  handoff = null,
  onHandoffConsumed,
  targetLibraryId = "",
  onTargetLibraryChange,
}: Props) {
  const t = useT();
  const [text, setText] = useState("");
  /* V3.5-W23：一次可以选多份文件、多个路径，或者一个文件夹（三选一）。
     混着选没有语义——后端每个任务只认一种输入，界面也就不假装能混。 */
  const [files, setFiles] = useState<File[]>([]);
  const [paths, setPaths] = useState<string[]>([]);
  const [folder, setFolder] = useState("");
  const [recursive, setRecursive] = useState(false);
  const [pathDraft, setPathDraft] = useState("");
  const [capNotice, setCapNotice] = useState("");
  const [useGrobid, setUseGrobid] = useState(true);
  const [offline, setOffline] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<DiscoverPayload | null>(null);
  /* V4.3.1-W43B：未选目标库时的引导闸门。库列表复用下面 Zotero 那块已经拉好的
     `libraries`（同一份 `/api/libraries`），这里不再多发一个请求。 */
  const [libraryGate, setLibraryGate] = useState(false);

  /* 长任务：task_id 非空 = 正在跑；快照来自 SSE，暂停/继续/中止都靠它渲染。 */
  const [taskId, setTaskId] = useState("");
  const [task, setTask] = useState<DiscoverTaskSnapshot | null>(null);
  const [aborting, setAborting] = useState(false);
  const [runNotice, setRunNotice] = useState("");
  const [runTone, setRunTone] = useState<"ok" | "warn">("ok");
  const [failures, setFailures] = useState<{ name: string; error: string }[]>([]);

  /* V3.1 Wave 8：GROBID 的实时状态。开着开关却连不上服务，是这一页最常见的
     "为什么解析不出 PDF 字段"——所以状态要直接摆在开关旁边。 */
  const [grobidStatus, setGrobidStatus] = useState<GrobidStatus | null>(null);
  const [grobidStarting, setGrobidStarting] = useState(false);
  const autoStartRef = useRef(false);

  /* 结果行是可编辑的（人工确认 / 撤销 / 补 DOI），但原始快照要留着才撤销得回来。 */
  const [records, setRecords] = useState<BibRecordDict[]>([]);
  const [pristine, setPristine] = useState<BibRecordDict[]>([]);
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [tier, setTier] = useState("all");
  const [status, setStatus] = useState<"all" | Status>("all");
  const [query, setQuery] = useState("");
  /** 批量结果的「来源文件」筛选：`all` 或某个文件名。 */
  const [sourceFilter, setSourceFilter] = useState("all");
  /* ---------------------------------------------------------- V4.3-W34 ----
   * 持久化发现会话。`sessionId !== null` 即"会话态"：结果行按页从
   * `GET /api/discover/sessions/{id}/rows` 取，统计以服务端 `counts` 为准，
   * 选择集按 `row_id` 走——这样 10,000 行也不需要全塞进浏览器。
   *
   * 无 `sessionId` 时全部退回本地态（单条粘贴 / 旧入口），行为与 Wave 33B 一致。
   */
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [session, setSession] = useState<DiscoverySessionSummary | null>(null);
  const [sessionBusy, setSessionBusy] = useState(false);
  /** 当前筛选条件下已加载的行数 / 服务端总数：驱动「加载更多（已显示 X / 共 Y 条）」。 */
  const [sessionLoaded, setSessionLoaded] = useState(0);
  const [sessionTotal, setSessionTotal] = useState(0);
  /** 会话态的统计一律以服务端为准：人工确认写回后 `counts` 跟着变。 */
  const [serverCounts, setServerCounts] = useState<DiscoverPayload["counts"] | null>(null);
  const [serverTierCounts, setServerTierCounts] = useState<Record<string, number> | null>(null);
  /** `all_confirmed` 模式下服务端真正会导出的条数（已确认**且**有 DOI）。 */
  const [exportableTotal, setExportableTotal] = useState(0);
  /**
   * 会话态的选择集：只有两种形态，没有第三种。
   *
   * * `allConfirmedSelected = true` → `all_confirmed`，被排除的行进 `excludedRowIds`；
   * * `false` → `include_row_ids`，点名的行进 `includedRowIds`。
   *
   * 默认是前者：它与旧的 `defaultSelection`（已确认且带 DOI 的默认勾上）同义，
   * 而且**不需要知道每一行的 row_id**——没加载到内存里的行也在选择集里。
   */
  const [allConfirmedSelected, setAllConfirmedSelected] = useState(false);
  const [excludedRowIds, setExcludedRowIds] = useState<Set<string>>(new Set());
  const [includedRowIds, setIncludedRowIds] = useState<Set<string>>(new Set());
  /** 分页游标放 ref：`loadSessionPage` 不能依赖 `records`，否则会自激。 */
  const sessionOffsetRef = useRef(0);
  const restoreTriedRef = useRef(false);
  /** 搜索框的防抖值：每敲一个字母就查一次服务端是纯粹的浪费。 */
  const [debouncedQuery, setDebouncedQuery] = useState("");

  const [dropping, setDropping] = useState(false);
  /**
   * V4.0-W26：「Agent 已拒 (N)」筛选。
   *
   * 被拒/被拦的行不再回到待裁决池，但它们**没有消失**——理由要能随时回看。这个
   * 开关是唯一的入口，所以它出现在「筛选 ▾」里而不是常驻（低频，且会改变口径）。
   */
  const [showRejected, setShowRejected] = useState(false);
  /**
   * 解析结果落地后，输入卡自动收成 36px 摘要条。
   *
   * 这是"结果表拿 65% 视口"的关键：552 条结果时，输入区再占 300px 就是纯浪费。
   * 用户点「展开输入」可以随时改文件重跑，`clearAll` 会复位。
   */
  const [inputCollapsed, setInputCollapsed] = useState(false);
  /** 当前布局预设（网格条被藏起来后，由命令条里的图标负责切换）。 */
  const [gridPreset, setGridPreset] = useState("balanced");
  const gridRef = useRef<GridHandle>(null);

  /* ---------------------------------------------- V3.5-W24 / V4.0-W26 ----
   * 侧栏 Agent 裁决的全部状态。声明放在这里（而不是裁决代码块旁边）是因为
   * `applyTerminal` 需要调用 `resetAdjudicationState()`，而它定义得更早——
   * `useCallback` 的依赖数组在渲染期求值，后声明的 `const` 会撞上 TDZ。
   */
  const [autoAdjudicate, setAutoAdjudicate] = useState(false);
  const [adjudicateBusy, setAdjudicateBusy] = useState(false);
  const [adjudicateNotice, setAdjudicateNotice] = useState("");
  const [adjudicateBatch, setAdjudicateBatch] = useState("");
  const [adjudication, setAdjudication] = useState<AdjudicationResultPayload | null>(null);
  const [adjudicateApplied, setAdjudicateApplied] = useState(false);
  const autoAdjudicatedRef = useRef<DiscoverPayload | null>(null);

  /** 一批新结果落地 / 清空时归零：批次、结果、提示语、自动裁决闸门全部复位。 */
  const resetAdjudicationState = useCallback(() => {
    setAdjudicateBatch("");
    setAdjudication(null);
    setAdjudicateApplied(false);
    setAdjudicateNotice("");
    autoAdjudicatedRef.current = null;
  }, []);

  /**
   * V4.0-W26：清掉**非 confirmed** 行上的裁决标记。
   *
   * 只给"我想把被拒的再送一遍"这种显式选择用。confirmed 的行不动：它们的
   * `adjudication_verdict === "confirmed"` 与 `confirmation_status` 是同一件事，
   * 清掉就等于把已确认的条目重新变成待核实。
   */
  const resetAdjudicationMarks = useCallback(() => {
    let cleared = 0;
    setRecords((current) => current.map((record) => {
      if (record.confirmation_status === "confirmed" || !record.adjudication_verdict) {
        return record;
      }
      cleared += 1;
      const { adjudication_verdict: _verdict, adjudication_reason: _reason, ...rest } = record;
      return rest;
    }));
    setShowRejected(false);
    resetAdjudicationState();
    setNote(t("已重置 {n} 条裁决标记", { n: cleared }));
    playSound("tap");
  }, [resetAdjudicationState, t]);

  /* 核对面板：一次只展开一条，草稿 DOI 与查询结果跟着它走。 */
  const [openIndex, setOpenIndex] = useState<number | null>(null);
  const [draftDoi, setDraftDoi] = useState("");
  const [lookupBusy, setLookupBusy] = useState(false);
  const [lookup, setLookup] = useState<LookupPayload | null>(null);
  const [note, setNote] = useState("");

  /* -------------------------------------------------------- V4.4-W37B ----
   * 知网 Chrome :9333 确定性 CDP。能力 A 读用户**已经打开**的那一页；能力 B
   * 按需补查元数据。两者都不检索——检索是人做的，机器只负责抄。 */
  const [cnkiPages, setCnkiPages] = useState(1);
  const [cnkiBusy, setCnkiBusy] = useState(false);
  const [cnkiNotice, setCnkiNotice] = useState("");
  /** 409 `E_CNKI_NEED_HUMAN`：不是失败，是"该你上一步了"。 */
  const [cnkiNeedHuman, setCnkiNeedHuman] = useState<{ reason: string; detail: string } | null>(null);
  const [enrich, setEnrich] = useState<CnkiEnrichStatus | null>(null);
  const [enrichBusy, setEnrichBusy] = useState(false);

  const inputRef = useRef<HTMLInputElement | null>(null);

  const probeGrobid = useCallback(async (): Promise<GrobidStatus | null> => {
    try {
      const next = await api.get<GrobidStatus>("/api/grobid/status");
      setGrobidStatus(next);
      return next;
    } catch {
      return null;
    }
  }, []);

  /* 开关一打开就探一次；关掉时不打扰（用户明确说了这一轮不用 GROBID）。 */
  useEffect(() => {
    if (useGrobid) void probeGrobid();
  }, [useGrobid, probeGrobid]);

  /* 服务真的起来了就把两个"进行中"标记复位，下次掉线还能再拉一次。 */
  useEffect(() => {
    if (grobidStatus?.available) {
      autoStartRef.current = false;
      setGrobidStarting(false);
    }
  }, [grobidStatus?.available]);

  /* 启动最多等 60 秒：轮询不能无限跑下去，否则一个永远起不来的脚本会让页面
     每秒发一次请求。 */
  useEffect(() => {
    if (!grobidStarting) return;
    const timer = window.setTimeout(() => setGrobidStarting(false), 60_000);
    return () => window.clearTimeout(timer);
  }, [grobidStarting]);

  useEffect(() => {
    if (!grobidStarting && !grobidStatus?.starting) return;
    if (grobidStatus?.available) return;
    const timer = window.setInterval(() => void probeGrobid(), 2000);
    return () => window.clearInterval(timer);
  }, [grobidStarting, grobidStatus?.starting, grobidStatus?.available, probeGrobid]);

  /* 自动启动：只在"本来可用 → 现在不可用"的这一次里触发一次（ref 闸门），
     否则每次状态刷新都会再 POST 一遍。
     必须配了启动脚本才动手：没有脚本时静默什么也不做，界面上给按钮。 */
  useEffect(() => {
    if (!useGrobid || offline) return;
    const status = grobidStatus;
    if (!status || status.available) return;
    if (!status.auto_start || !status.launch_configured) return;
    if (autoStartRef.current) return;
    autoStartRef.current = true;
    setGrobidStarting(true);
    void api
      .post<GrobidStatus>("/api/grobid/start", {})
      .then((next) => setGrobidStatus(next))
      .catch(() => {
        autoStartRef.current = false;
        setGrobidStarting(false);
      });
  }, [useGrobid, offline, grobidStatus]);

  const startGrobidManually = async () => {
    setGrobidStarting(true);
    try {
      const next = await api.post<GrobidStatus>("/api/grobid/start", {});
      setGrobidStatus(next);
    } catch (exc) {
      setGrobidStarting(false);
      setError(exc instanceof Error ? exc.message : String(exc));
    }
  };

  /* 预设只存中文键，渲染前过一遍 t()：语言一换布局菜单也跟着换。 */
  const presets = PRESETS.map((preset) => ({
    ...preset,
    label: t(preset.label),
    hint: preset.hint ? t(preset.hint) : undefined,
  }));

  const resetDerived = () => {
    setTier("all");
    setStatus("all");
    setQuery("");
    setSourceFilter("all");
    setShowRejected(false);
    setOpenIndex(null);
    setLookup(null);
    setNote("");
  };

  /* ---------------------------------------------------------- V4.3-W34 ----
   * 会话装载。全部放在 `applyTerminal` **之前**：任务落地时要立刻把 session_id
   * 交给这一层，而 `useCallback` 的依赖数组在渲染期求值，后声明的 `const` 会撞
   * TDZ——这一点与文件顶部那段裁决状态的注释是同一条规矩。
   */

  /** 会话摘要 → 一个够 `resultBody` 渲染的 `DiscoverPayload` 形状。 */
  const payloadOfSession = useCallback((summary: DiscoverySessionSummary): DiscoverPayload => ({
    ok: true,
    input_kind: summary.input_kind,
    source_name: summary.source_name,
    // 真实行在 `records` 里按页装载；这里的 `records` 只是一个占位。
    records: [],
    counts: summary.counts,
    tier_counts: summary.tier_counts,
    grobid_used: summary.grobid_used,
    llm_summary: {},
    warnings: summary.warnings ?? [],
    sources: summary.sources ?? [],
    file_count: summary.total_files,
    completed_files: summary.completed_files,
    failed_files: (summary.failed_files ?? []).map((item) => ({
      name: item.display_name || item.path,
      error: item.error ?? "",
    })),
    session_id: summary.session_id,
    records_truncated: true,
    total_records: summary.counts.total,
    session_status: summary.status,
    pending_files: summary.pending_files,
    resumable: summary.resumable,
  }), []);

  /** 搜索框 → 防抖值：300ms 之后才拿去查服务端。 */
  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedQuery(query.trim()), 300);
    return () => window.clearTimeout(timer);
  }, [query]);

  /**
   * 按当前筛选条件装载一页会话行。
   *
   * `append = false` 是"换筛选/刷新"，游标归零；`append = true` 是「加载更多」，
   * 游标接着上一次。两条路都以服务端的 `counts` / `tier_counts` 为准——前端不再
   * 从"已加载的那几百行"现算，否则「已确认 1,590」会和表里的 500 行对不上。
   */
  const loadSessionPage = useCallback(async (append: boolean) => {
    if (!sessionId) return;
    const offset = append ? sessionOffsetRef.current : 0;
    setSessionBusy(true);
    try {
      const base: DiscoverSessionRowsQuery = {
        status: status === "all" ? "" : status,
        tier: tier === "all" ? "" : tier,
        source: sourceFilter === "all" ? "" : sourceFilter,
        q: debouncedQuery,
        offset,
        limit: SESSION_PAGE_SIZE,
      };
      let pageRows: BibRecordDict[];
      let total: number;
      let counts: DiscoverPayload["counts"];
      let tierCounts: Record<string, number>;
      if (showRejected) {
        // 「Agent 已拒」是 rejected ∪ blocked 两个 verdict，而 rows 接口一次只收
        // 一个值。分两次查再按 `row_seq` 合回原顺序；这一档不做「加载更多」，
        // 两边各取服务端上限就是这一档的全部。
        const [rejected, blocked] = await Promise.all([
          api.discoverSessionRows(sessionId, {
            ...base, adjudication: "rejected", offset: 0, limit: SESSION_REJECTED_PAGE,
          }),
          api.discoverSessionRows(sessionId, {
            ...base, adjudication: "blocked", offset: 0, limit: SESSION_REJECTED_PAGE,
          }),
        ]);
        pageRows = [...rejected.rows, ...blocked.rows].sort(
          (left, right) => Number(left.row_seq ?? 0) - Number(right.row_seq ?? 0),
        );
        total = rejected.total + blocked.total;
        counts = rejected.counts;
        tierCounts = rejected.tier_counts;
      } else {
        const page = await api.discoverSessionRows(sessionId, base);
        pageRows = page.rows;
        total = page.total;
        counts = page.counts;
        tierCounts = page.tier_counts;
      }
      setServerCounts(counts);
      setServerTierCounts(tierCounts);
      setSessionTotal(total);
      setRecords((current) => (append ? [...current, ...pageRows] : pageRows));
      setPristine((current) => (append ? [...current, ...pageRows] : pageRows));
      sessionOffsetRef.current = offset + pageRows.length;
      setSessionLoaded(sessionOffsetRef.current);
      // 只有「换筛选」才需要重新数一遍导出条数；加载更多不改变它。
      if (!append && !showRejected) {
        const exportable = await api.discoverSessionRows(sessionId, {
          status: "confirmed", only_queueable: true, limit: 1,
        });
        setExportableTotal(exportable.total);
      }
    } catch (caught) {
      setNote(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("读取会话失败"));
    } finally {
      setSessionBusy(false);
    }
  }, [sessionId, status, tier, sourceFilter, debouncedQuery, showRejected, t]);

  /** 拉一次会话详情：`pending_files` / `failed_files` 只在这里有。 */
  const refreshSession = useCallback(async (id: string) => {
    try {
      const payload = await api.discoverSession(id);
      setSession(payload.session);
      setResult(payloadOfSession(payload.session));
      setFailures((payload.session.failed_files ?? []).map((item) => ({
        name: item.display_name || item.path,
        error: item.error ?? "",
      })));
    } catch {
      /* 会话详情拿不到不影响已经加载出来的行 */
    }
  }, [payloadOfSession]);

  /** 筛选条件一变就回服务端重新查——会话态不做"在已加载的 500 行里过滤"，
   *  那样筛出来的结果永远是残缺的。 */
  useEffect(() => {
    if (!sessionId) return;
    sessionOffsetRef.current = 0;
    void loadSessionPage(false);
  }, [sessionId, loadSessionPage]);

  /** 续跑：只跑剩下的 `pending` 文件，完成后由 `applyTerminal` 统一刷新。 */
  const resumeSession = useCallback(async () => {
    if (!sessionId || sessionBusy) return;
    setSessionBusy(true);
    try {
      const payload = await api.resumeSession(sessionId);
      setTask(payload.task);
      setTaskId(payload.task_id);
      setRunTone("ok");
      setRunNotice(t("继续解析剩余 {n} 个文件", { n: payload.resumed_files }));
      playSound("tap");
    } catch (caught) {
      setRunTone("warn");
      setRunNotice(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("续跑失败"));
      playSound("warn");
    } finally {
      setSessionBusy(false);
    }
  }, [sessionId, sessionBusy, t]);

  /** 把一行的人工改动写回 `sessions.sqlite3`，并用服务端重算的统计覆盖本地。 */
  const persistRow = useCallback(async (index: number, patch: Record<string, unknown>) => {
    if (!sessionId) return;
    const rowId = records[index]?.row_id;
    if (!rowId) return;
    try {
      const payload = await api.patchSessionRow(sessionId, rowId, patch);
      setServerCounts(payload.counts);
      setServerTierCounts(payload.tier_counts);
      // 用服务端归一化后的行覆盖本地：`BibRecord.from_dict` 会把非法字段丢掉，
      // 本地乐观值与库里真正存下的可能不一样。
      setRecords((current) => current.map((item, position) => (
        position === index ? payload.row : item
      )));
    } catch (caught) {
      setNote(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("写回会话失败"));
    }
  }, [sessionId, records, t]);

  /* -------------------------------------------------------- V4.4-W37B ----
   * 知网 CDP：能力 A（读当前标签页）与能力 B（按需补查元数据）。
   * 两条路都不检索、不绕过人机验证——遇到登录/验证码就停下来等用户。 */

  /** 能力 A：读当前知网标签页，并把它**接管**为当前会话（与文件解析同一条路）。 */
  const captureCnki = useCallback(async () => {
    if (cnkiBusy) return;
    setCnkiBusy(true);
    setCnkiNeedHuman(null);
    setCnkiNotice("");
    try {
      const payload: CnkiCaptureResult = await api.captureCnkiTab({ max_pages: cnkiPages });
      const summary = payload.session;
      setSession(summary);
      setResult(payloadOfSession(summary));
      setSessionId(payload.session_id);
      setAllConfirmedSelected(true);
      setExcludedRowIds(new Set());
      setIncludedRowIds(new Set());
      setFailures([]);
      setInputCollapsed(true);
      setRunTone("ok");
      setRunNotice(t("已从知网页面读取 {n} 条", { n: payload.captured_count }));
      setCnkiNotice(t("读取 {n} 页 · {title}", {
        n: payload.pages_captured,
        title: payload.page_title || payload.page_url,
      }));
      playSound("success");
    } catch (caught) {
      playSound("warn");
      if (caught instanceof ApiError && caught.status === 409) {
        setCnkiNeedHuman({ reason: caught.pauseReason || "login", detail: caught.message });
      } else {
        setCnkiNotice(caught instanceof ApiError
          ? `${caught.code} ${caught.message}`
          : t("读取知网页面失败"));
      }
    } finally {
      setCnkiBusy(false);
    }
  }, [cnkiBusy, cnkiPages, payloadOfSession, t]);

  /** 把校园网 Chrome 切回前台：验证/登录只能在用户自己的浏览器里做。 */
  const focusChrome = useCallback(async () => {
    try {
      await api.post("/api/stage3/focus-chrome", {});
      playSound("tap");
    } catch {
      playSound("warn");
    }
  }, []);

  const startCnkiEnrich = useCallback(async () => {
    if (!sessionId || enrichBusy) return;
    setEnrichBusy(true);
    try {
      setEnrich(await api.startCnkiEnrich(sessionId, {}));
      playSound("tap");
    } catch (caught) {
      playSound("warn");
      setNote(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("补查知网元数据失败"));
    } finally {
      setEnrichBusy(false);
    }
  }, [sessionId, enrichBusy, t]);

  const resumeCnkiEnrich = useCallback(async () => {
    if (!sessionId || enrichBusy) return;
    setEnrichBusy(true);
    try {
      setEnrich(await api.resumeCnkiEnrich(sessionId));
      playSound("tap");
    } catch (caught) {
      playSound("warn");
      setNote(caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("继续补查失败"));
    } finally {
      setEnrichBusy(false);
    }
  }, [sessionId, enrichBusy, t]);

  const stopCnkiEnrich = useCallback(async () => {
    if (!sessionId || enrichBusy) return;
    setEnrichBusy(true);
    try {
      setEnrich(await api.stopCnkiEnrich(sessionId));
      playSound("tap");
    } catch (caught) {
      playSound("warn");
      setNote(caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("停止补查失败"));
    } finally {
      setEnrichBusy(false);
    }
  }, [sessionId, enrichBusy, t]);

  const enrichState = enrich?.state ?? "IDLE";

  /** 运行中每 1.5 秒问一次；暂停态也问——用户做完验证后服务端不一定自己醒。 */
  useEffect(() => {
    if (!sessionId) return;
    if (enrichState !== "RUNNING" && enrichState !== "PAUSED_NEED_HUMAN") return;
    let alive = true;
    const timer = window.setInterval(() => {
      void (async () => {
        try {
          const next = await api.getCnkiEnrichStatus(sessionId);
          if (alive) setEnrich(next);
        } catch {
          /* 轮询失败不打扰用户：下一次再问 */
        }
      })();
    }, 1500);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [sessionId, enrichState]);

  /** 跑完就重读会话：补出来的题名/作者/年份必须立刻出现在表里。 */
  useEffect(() => {
    if (!sessionId) return;
    if (enrichState !== "DONE" && enrichState !== "STOPPED") return;
    sessionOffsetRef.current = 0;
    void loadSessionPage(false);
    void refreshSession(sessionId);
  }, [sessionId, enrichState]);

  /** 结果里有没有中文行——「补查知网元数据」只在有中文行时才出现。 */
  const hasChineseRows = useMemo(
    () => records.some((record) => hasCjk(record.title) || Boolean(record.external_ids?.cnki)),
    [records],
  );

  /**
   * V4.3-W34：刷新页面后自动恢复上次会话。
   *
   * 只在"这一页真的空着"时做：没有结果、没有正在跑的任务、也没有文献库交接正在
   * 接管。`found: false`（从来没跑过批量）是正常状态，静默什么也不做。
   * 结果在 `sessions.sqlite3` 里，浏览器内存丢了它也还在——用户解析了半小时的
   * 200 篇 PDF 不该因为一次 F5 就没了。
   */
  useEffect(() => {
    if (restoreTriedRef.current) return;
    if (sessionId || result || taskId || handoff) return;
    restoreTriedRef.current = true;
    let alive = true;
    void (async () => {
      try {
        const payload = await api.discoverSessionLatest();
        if (!alive || !payload.found || !payload.session) return;
        const summary = payload.session;
        if (!(summary.counts.total > 0 || summary.pending_files > 0)) return;
        setSession(summary);
        setResult(payloadOfSession(summary));
        setSessionId(summary.session_id);
        setAllConfirmedSelected(true);
        setExcludedRowIds(new Set());
        setIncludedRowIds(new Set());
        setFailures((summary.failed_files ?? []).map((item) => ({
          name: item.display_name || item.path,
          error: item.error ?? "",
        })));
        setInputCollapsed(true);
        setRunTone("ok");
        setRunNotice(t("已恢复上次会话：{n} 条", { n: summary.counts.total }));
      } catch {
        /* 没有会话是正常状态；拿不到也不该打扰用户 */
      }
    })();
    return () => {
      alive = false;
    };
  }, [sessionId, result, taskId, handoff, payloadOfSession, t]);

  /* --------------------------------------------------------- V3.5-W23 ----
   * 三种输入共用一个暂存区：选文件 / 选文件夹 / 贴多行路径都只是"换一种来源"。
   * 切换来源时清掉另外两种，因为一个发现任务只认一种输入；留着会让人以为
   * 会一起跑。
   */
  const stageFiles = useCallback((incoming: File[]) => {
    setError("");
    setPaths([]);
    setFolder("");
    setCapNotice("");
    if (!incoming.length) return;
    setFiles((current) => {
      const known = new Set(current.map(fileKey));
      const accepted: File[] = [];
      let dropped = 0;
      for (const item of incoming) {
        const key = fileKey(item);
        if (known.has(key)) continue;
        /* V4.4-W35B：后缀不在 `DISCOVER_SUFFIXES` 里的直接不进暂存区——拖进来
           一堆图片/压缩包时，让用户看到"什么都没发生"比看到后端报错更糟。 */
        if (!hasDiscoverSuffix(item.name)) continue;
        if (current.length + accepted.length >= MAX_STAGE_FILES) {
          dropped += 1;
          continue;
        }
        known.add(key);
        accepted.push(item);
      }
      if (dropped) {
        setCapNotice(t("最多 {n} 个文件，已忽略多出的 {m} 个", {
          n: MAX_STAGE_FILES,
          m: dropped,
        }));
      }
      return accepted.length ? [...current, ...accepted] : current;
    });
  }, [t]);

  const stagePaths = useCallback((incoming: string[]) => {
    const cleaned = incoming.map(cleanPath).filter(Boolean);
    if (!cleaned.length) return;
    setError("");
    setFiles([]);
    setFolder("");
    setCapNotice("");
    setPaths((current) => {
      const merged = [...current];
      let dropped = 0;
      for (const item of cleaned) {
        if (merged.includes(item)) continue;
        if (merged.length >= MAX_STAGE_FILES) {
          dropped += 1;
          continue;
        }
        merged.push(item);
      }
      if (dropped) {
        setCapNotice(t("最多 {n} 个文件，已忽略多出的 {m} 个", {
          n: MAX_STAGE_FILES,
          m: dropped,
        }));
      }
      return merged;
    });
  }, [t]);

  const stageFolder = useCallback((path: string) => {
    const value = cleanPath(path);
    if (!value) return;
    setError("");
    setFiles([]);
    setPaths([]);
    setFolder(value);
    setRecursive(false);
    setCapNotice("");
  }, []);

  /* V3.6-W25：文献库交过来的一批 PDF。
   *
   * 只做两件事：把它们放进暂存区（复用 `stagePaths`，所以去重、50 条上限、超限
   * 提示全都与手工粘贴一致），然后**立刻清掉交接令牌**。清令牌是重点——不清的话
   * 用户下次切回发现页会看到暂存区被"重放"成旧选择，而他本人什么都没做。
   */
  useEffect(() => {
    if (!handoff || !handoff.paths.length) return;
    stagePaths(handoff.paths);
    setRunTone("ok");
    setRunNotice(t("已接收文献库的 {n} 个 PDF，点「解析」开始", { n: handoff.paths.length }));
    onHandoffConsumed?.();
  }, [handoff, stagePaths, onHandoffConsumed, t]);

  const removeFile = (index: number) => {
    setFiles((current) => current.filter((_item, position) => position !== index));
    setCapNotice("");
  };

  const removePath = (index: number) => {
    setPaths((current) => current.filter((_item, position) => position !== index));
    setCapNotice("");
  };

  const pickFolder = useCallback(async () => {
    try {
      const payload = await api.pickFolder(folder || undefined);
      if (payload?.cancelled) return;
      if (payload?.path) stageFolder(payload.path);
    } catch (caught) {
      setError(caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("无法打开文件夹选择框"));
    }
  }, [folder, stageFolder, t]);

  const commitPathDraft = useCallback(() => {
    const lines = pathDraft.split(/[\r\n]+/).map(cleanPath).filter(Boolean);
    if (!lines.length) return;
    stagePaths(lines);
    setPathDraft("");
  }, [pathDraft, stagePaths]);

  /* 结果落地：一次把 result / records / pristine / selected 全部对齐。 */
  const applyTerminal = useCallback((snapshot: DiscoverTaskSnapshot) => {
    setTaskId("");
    setTask(snapshot);
    setBusy(false);
    setAborting(false);
    const payload = (snapshot.result ?? null) as DiscoverPayload | null;
    const metaSession = String((snapshot.meta ?? {})["session_id"] ?? "");
    const landedSession = String(payload?.session_id || metaSession || "");
    if (payload && Array.isArray(payload.records)) {
      setResult(payload);
      setRecords(payload.records);
      setPristine(payload.records);
      if (landedSession) {
        // V4.3-W34：会话态。`payload.records` 只是前 500 条内联垫场，真正完整的
        // 结果由 `loadSessionPage` 按页从会话库里取；选中态改成「全选全部已确认」
        // 的 row_id 集合，所以没加载到内存里的行也在选择集里。
        setSessionId(landedSession);
        sessionOffsetRef.current = 0;
        setAllConfirmedSelected(true);
        setExcludedRowIds(new Set());
        setIncludedRowIds(new Set());
        setSelected(new Set());
        void refreshSession(landedSession);
      } else {
        setSelected(defaultSelection(payload.records));
      }
      resetDerived();
      // V4.0-W26：结果一落地就把输入卡收成摘要条——新的一批记录本身不带
      // `adjudication_verdict`，所以裁决标记在这里**自动**归零，不需要额外清理。
      setInputCollapsed(payload.records.length > 0);
      resetAdjudicationState();
    }
    setFailures(payload?.failed_files ?? []);
    if (snapshot.state === "error") {
      setRunTone("warn");
      setRunNotice(snapshot.message || t("解析失败"));
      playSound("warn");
      return;
    }
    const stopped = snapshot.state === "cancelled" || Boolean(payload?.cancelled);
    if (stopped) {
      setRunTone("warn");
      setRunNotice(t("已中止 · 已保留已完成条目（{n} 条）", {
        n: payload?.total_records ?? payload?.records?.length ?? 0,
      }));
      playSound("warn");
      return;
    }
    setRunTone("ok");
    setRunNotice(t("解析完成：{n} 条", {
      n: payload?.total_records ?? payload?.records?.length ?? 0,
    }));
    playSound("success");
  }, [t, resetAdjudicationState, refreshSession]);

  /* SSE 断线的兜底：先补一次快照，还没落地就按 1 秒轮询，直到终态或卸载。 */
  const refetchTask = useCallback(async (id: string) => {
    try {
      const payload = await api.get<{ ok: boolean; task: DiscoverTaskSnapshot }>(
        `/api/tasks/${encodeURIComponent(id)}`,
      );
      if (!payload?.task) throw new Error("missing task");
      setTask(payload.task);
      if (TERMINAL_STATES.has(payload.task.state)) applyTerminal(payload.task);
      return payload.task.state;
    } catch {
      return "";
    }
  }, [applyTerminal]);

  /**
   * 跟随一个发现任务到终态。
   *
   * 必须真的断开：`streamTask` 返回的是 abort 函数，卸载或换任务时调用它，
   * 否则服务端会一直轮询到任务结束，页面切走也停不下来。
   */
  useEffect(() => {
    if (!taskId) return undefined;
    let closed = false;
    let detach: (() => void) | null = null;
    let timer: number | null = null;

    const stop = () => {
      closed = true;
      if (timer !== null) window.clearTimeout(timer);
      detach?.();
    };

    const poll = async () => {
      if (closed) return;
      const state = await refetchTask(taskId);
      if (closed || TERMINAL_STATES.has(state)) return;
      timer = window.setTimeout(() => void poll(), 1000);
    };

    detach = streamTask(taskId, {
      onEvent: (event, raw) => {
        if (closed) return;
        const snapshot = raw as DiscoverTaskSnapshot;
        if (!snapshot || typeof snapshot.state !== "string") return;
        setTask(snapshot);
        const terminal = TERMINAL_STATES.has(snapshot.state)
          || event === "done" || event === "cancelled" || event === "error";
        if (terminal) {
          stop();
          applyTerminal(snapshot);
        }
      },
      onClose: () => {
        if (!closed) void poll();
      },
      onError: () => {
        if (!closed) void poll();
      },
    });

    return stop;
  }, [taskId, applyTerminal, refetchTask]);

  const parse = useCallback(async () => {
    const stagedCount = files.length + paths.length;
    if (!stagedCount && !folder && !text.trim()) {
      setError(t("请粘贴路径、选择文件或输入内容"));
      return;
    }
    setBusy(true);
    setError("");
    setRunNotice("");
    setFailures([]);
    setAborting(false);
    setResult(null);
    setRecords([]);
    setPristine([]);
    setSelected(new Set());
    // V4.3-W34：新的一轮解析要丢掉上一轮的会话态——否则 `sessionId` 还指着旧会话，
    // `loadSessionPage` 会把旧会话的行重新拉回新结果里。
    setSessionId(null);
    setSession(null);
    setAllConfirmedSelected(false);
    setExcludedRowIds(new Set());
    setIncludedRowIds(new Set());
    setServerCounts(null);
    setServerTierCounts(null);
    setExportableTotal(0);
    sessionOffsetRef.current = 0;
    resetDerived();
    try {
      let payload;
      if (files.length) {
        const form = new FormData();
        for (const item of files) form.append("file", item);
        form.append("use_grobid", useGrobid ? "1" : "0");
        form.append("offline", offline ? "1" : "0");
        payload = await api.discoverStartUpload(form);
      } else if (folder) {
        payload = await api.discoverStart({
          folder_path: folder,
          recursive,
          use_grobid: useGrobid,
          offline,
        });
      } else if (paths.length) {
        payload = await api.discoverStart({
          file_paths: paths,
          use_grobid: useGrobid,
          offline,
        });
      } else {
        payload = await api.discoverStart({
          text,
          use_grobid: useGrobid,
          offline,
        });
      }
      setTask(payload.task);
      setTaskId(payload.task_id);
      // V4.3-W34：202 的响应体就带 `session_id`——任务还在跑，行已经可以按会话
      // 分页读了，不必等它落地。
      const started = String(payload.session_id ?? "");
      if (started) {
        setSessionId(started);
        sessionOffsetRef.current = 0;
        setAllConfirmedSelected(true);
        setExcludedRowIds(new Set());
        setIncludedRowIds(new Set());
      }
      // 新的一轮解析：输入卡必须是展开的（用户刚点的就是它），裁决状态归零。
      setInputCollapsed(false);
      resetAdjudicationState();
    } catch (caught) {
      setBusy(false);
      setError(caught instanceof Error ? caught.message : t("解析失败"));
      playSound("warn");
    }
  }, [files, paths, folder, recursive, text, useGrobid, offline, t, resetAdjudicationState]);

  const togglePause = useCallback(async () => {
    if (!taskId) return;
    try {
      if (task?.paused) await api.resumeTask(taskId);
      else await api.pauseTask(taskId);
    } catch (caught) {
      setError(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("无法切换暂停状态"));
    }
  }, [taskId, task?.paused, t]);

  const abortTask = useCallback(async () => {
    if (!taskId || aborting) return;
    setAborting(true);
    try {
      await api.cancelTask(taskId);
    } catch (caught) {
      setAborting(false);
      setError(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("中止解析失败"));
    }
  }, [taskId, aborting, t]);

  /** One icon, three inputs: local paths are staged, everything else (DOI list,
      citation, JSON batch) is appended to the text area. */
  const pasteClipboard = useCallback(async () => {
    let raw = "";
    try {
      raw = (await navigator.clipboard.readText()) ?? "";
    } catch {
      setError(t("无法读取剪贴板，请直接粘贴到下方输入框"));
      return;
    }
    const value = raw.trim();
    if (!value) {
      setError(t("剪贴板是空的"));
      return;
    }
    const lines = value.split(/[\r\n]+/).map(cleanPath).filter(Boolean);
    if (lines.length && lines.every(looksLikePath)) {
      stagePaths(lines);
      return;
    }
    setFiles([]);
    setPaths([]);
    setFolder("");
    setText((current) => (current.trim() ? `${current.trim()}\n${value}` : value));
    setError("");
  }, [stagePaths]);

  const clearAll = () => {
    setText("");
    setPathDraft("");
    setFiles([]);
    setPaths([]);
    setFolder("");
    setRecursive(false);
    setCapNotice("");
    setResult(null);
    setRecords([]);
    setPristine([]);
    setSelected(new Set());
    // V4.3-W34：「清空」只清前端的展示态。磁盘上 `sessions.sqlite3` 里的历史一个
    // 字节都不动——它是用户的解析成果，不该被一个 UI 按钮抹掉。
    setSessionId(null);
    setSession(null);
    setAllConfirmedSelected(false);
    setExcludedRowIds(new Set());
    setIncludedRowIds(new Set());
    setServerCounts(null);
    setServerTierCounts(null);
    setExportableTotal(0);
    setSessionLoaded(0);
    setSessionTotal(0);
    sessionOffsetRef.current = 0;
    setFailures([]);
    setRunNotice("");
    setError("");
    setInputCollapsed(false);
    resetDerived();
    resetAdjudicationState();
  };

  /* 统计一律从当前 records 现算：后端给的 counts/tier_counts 是解析那一刻的
     快照，人工确认后不跟着变，芯片上就会出现「已确认 7」但表里只有 6 行。
     V4.3-W34：会话态反过来——`records` 只是已加载的那一页，统计必须以服务端
     `counts` 为准，否则「已确认 1,590」会和表里那 500 行对不上。 */
  const counts = useMemo(() => {
    if (sessionId && serverCounts) return serverCounts;
    const out = { total: records.length, confirmed: 0, review: 0, not_found: 0 };
    for (const record of records) {
      if (record.confirmation_status === "review") out.review += 1;
      else if (record.confirmation_status === "not_found") out.not_found += 1;
      else out.confirmed += 1;
    }
    return out;
  }, [sessionId, serverCounts, records]);

  const tierCounts = useMemo(() => {
    if (sessionId && serverTierCounts) return serverTierCounts;
    const out: Record<string, number> = {};
    for (const record of records) {
      const key = record.tier ?? "C";
      out[key] = (out[key] ?? 0) + 1;
    }
    return out;
  }, [sessionId, serverTierCounts, records]);

  const tiers = useMemo(() => {
    const known = TIER_ORDER.filter((name) => tierCounts[name]);
    const extra = Object.keys(tierCounts).filter((name) => !TIER_ORDER.includes(name));
    return [...known, ...extra];
  }, [tierCounts]);

  /** 批量结果的来源清单：后端给的顺序就是合并顺序，不重排。 */
  const sourceNames = useMemo(
    () => session?.sources ?? result?.sources ?? [],
    [session, result],
  );

  /* 只有在"确实是批量"时才多画一列：单文件解析多一列空白纯属噪音。 */
  const showSourceColumn = useMemo(
    () => sourceNames.length > 1 || records.some((record) => (record.source_count ?? 0) >= 2),
    [sourceNames, records],
  );

  const rows = useMemo(() => {
    const out: Array<{ record: BibRecordDict; index: number }> = [];
    if (sessionId) {
      // 会话态：筛选已经由服务端做完（`loadSessionPage` 带着 status/tier/source/q
      // 去查的），这里原样输出——再过一遍本地过滤器只会把已经对的结果筛掉。
      records.forEach((record, index) => out.push({ record, index }));
      return out;
    }
    const needle = query.trim().toLowerCase();
    records.forEach((record, index) => {
      // V4.0-W26：「Agent 已拒」是一个**口径**，不是叠加的第三层芯片。开启时只
      // 看被拒/被拦的行，其余筛选条件照常生效（用户可以再按档位收窄）。
      if (showRejected && !isAdjudicatedRejected(record)) return;
      if (tier !== "all" && (record.tier ?? "C") !== tier) return;
      if (status !== "all" && record.confirmation_status !== status) return;
      if (sourceFilter !== "all" && !(record.sources ?? []).includes(sourceFilter)) return;
      if (needle) {
        const hay = `${record.doi ?? ""} ${record.title ?? ""} ${record.raw_citation ?? ""}`
          .toLowerCase();
        if (!hay.includes(needle)) return;
      }
      out.push({ record, index });
    });
    return out;
  }, [sessionId, records, tier, status, query, sourceFilter, showRejected]);

  /** V4.4-W35B：口径与后端 `is_queueable` 一致——带 DOI 的老文献一条不丢，
   *  无 DOI 但已确认的中文文献也能勾选、全选、送入下载队列。 */
  const selectable = (record: BibRecordDict) => isQueueableRecord(record);

  /**
   * V4.3-W34：一行到底勾没勾。
   *
   * 会话态按 `row_id` 判断（所以未加载的行也在选择集里），本地态按下标判断。
   * `allConfirmedSelected` 为真时，未被排除的已确认行全部算选中——这正是
   * `defaultSelection` 的语义，只是它不再需要把 10,000 行都读进内存。
   */
  const isSelected = useCallback((record: BibRecordDict, index: number): boolean => {
    const rowId = record.row_id;
    if (sessionId && rowId) {
      if (allConfirmedSelected) return !excludedRowIds.has(rowId);
      return includedRowIds.has(rowId);
    }
    return selected.has(index);
  }, [sessionId, allConfirmedSelected, excludedRowIds, includedRowIds, selected]);

  /** 当前选择集的服务端表达：`all_confirmed` / `exclude_row_ids` / `include_row_ids`。 */
  const currentSelection = useCallback((): SessionSelection => {
    if (allConfirmedSelected) {
      return excludedRowIds.size
        ? { mode: "exclude_row_ids", row_ids: Array.from(excludedRowIds) }
        : { mode: "all_confirmed" };
    }
    return { mode: "include_row_ids", row_ids: Array.from(includedRowIds) };
  }, [allConfirmedSelected, excludedRowIds, includedRowIds]);

  /** 送进 Stage-2 的条数：会话态用服务端口径，本地态就是勾了几个。 */
  const selectedCount = useMemo(() => {
    if (!sessionId) return selected.size;
    return allConfirmedSelected
      ? Math.max(0, exportableTotal - excludedRowIds.size)
      : includedRowIds.size;
  }, [sessionId, allConfirmedSelected, exportableTotal, excludedRowIds, includedRowIds, selected]);

  /** 把一行设成"勾上 / 不勾"——不配音，音效由调用方按一次手势决定。 */
  const setRowChecked = (index: number, want: boolean) => {
    const record = records[index];
    const rowId = sessionId ? record?.row_id : undefined;
    if (sessionId && rowId) {
      if (allConfirmedSelected) {
        setExcludedRowIds((current) => {
          const next = new Set(current);
          if (want) next.delete(rowId);
          else next.add(rowId);
          return next;
        });
      } else {
        setIncludedRowIds((current) => {
          const next = new Set(current);
          if (want) next.add(rowId);
          else next.delete(rowId);
          return next;
        });
      }
      return;
    }
    setSelected((current) => {
      if (want === current.has(index)) return current;
      const next = new Set(current);
      if (want) next.add(index);
      else next.delete(index);
      return next;
    });
  };

  const toggle = (index: number) => {
    playSound("toggle");
    setRowChecked(index, !isSelected(records[index], index));
  };

  /* V4.3.1-W43B（Q5）：结果行的多选统一走 `useMultiSelect`——**受控模式**。
   *
   * Hook 只负责锚点、区间连选与刷选收尾；状态仍由本页持有：本地态是
   * `Set<number>` 下标，会话态是 `excludedRowIds` / `includedRowIds` 两套
   * `row_id` 集合，三者都经 `isSelected()` 归一，Hook 不需要知道它们的存在。
   *
   * `visibleIds` 只收**可选**的行：不可入队的行（未确认 / 缺书目信息）复选框是
   * 灰的，区间连选与刷选都不该顺手把它们带上。 */
  const selectableRowKeys = useMemo(
    () => rows.filter((row) => selectable(row.record)).map((row) => String(row.index)),
    [rows],
  );
  const selectedRowKeys = useMemo(() => {
    const out = new Set<string>();
    rows.forEach(({ record, index }) => {
      if (selectable(record) && isSelected(record, index)) out.add(String(index));
    });
    return out;
  }, [rows, isSelected]);
  const applyRowSelection = (next: Set<string>) => {
    /* 逐行**幂等**落地，而不是只写"变了的行"：连续两个 pointer 事件可能落在
       同一次渲染之前，第二个 `next` 是基于旧状态算的——只补差集会把前一个
       事件刚做的改动冲掉。`setRowChecked` 自己会在状态已对时直接返回。 */
    let changed = false;
    rows.forEach(({ record, index }) => {
      if (!selectable(record)) return;
      const want = next.has(String(index));
      if (want !== isSelected(record, index)) changed = true;
      setRowChecked(index, want);
    });
    // 一次手势只响一次：刷选逐行经过时不能变成一串噪音。
    if (changed) playSound("toggle");
  };
  const rowSelect = useMultiSelect({
    visibleIds: selectableRowKeys,
    controlled: { selected: selectedRowKeys, onChange: applyRowSelection },
  });

  const selectAllConfirmed = () => {
    playSound("tap");
    if (sessionId) {
      // 会话态的「全选已确认」不依赖已加载的行：一条 `all_confirmed` 就够了。
      setAllConfirmedSelected(true);
      setExcludedRowIds(new Set());
      setIncludedRowIds(new Set());
      return;
    }
    setSelected(defaultSelection(records));
  };

  /** 人工判定：状态→confirmed、来源→human、档位→B，并顺手勾上（下一步就是入队）。
   *  V4.3-W34：会话态同步 PATCH 回 `sessions.sqlite3`——刷新页面或送 Stage-2 时
   *  人工确认绝不丢失。 */
  const confirmRow = (index: number) => {
    setRecords((current) => current.map((record, i) => (i === index
      ? { ...record, confirmation_status: "confirmed", decided_by: "human", tier: "B" }
      : record)));
    if (sessionId) {
      const rowId = records[index]?.row_id;
      if (rowId) {
        if (allConfirmedSelected) {
          setExcludedRowIds((current) => {
            const next = new Set(current);
            next.delete(rowId);
            return next;
          });
        } else {
          setIncludedRowIds((current) => new Set(current).add(rowId));
        }
      }
    } else {
      setSelected((current) => new Set(current).add(index));
    }
    void persistRow(index, {
      confirmation_status: "confirmed", decided_by: "human", tier: "B",
    });
    setNote(t("已标记为人工确认"));
  };

  /** 撤销＝回滚到解析那一刻的这条原始记录，不猜「上一版」。 */
  const undoRow = (index: number) => {
    const source = pristine[index];
    if (!source) return;
    setRecords((current) => current.map((record, i) => (i === index ? { ...source } : record)));
    if (sessionId) {
      const rowId = source.row_id;
      if (rowId) {
        if (allConfirmedSelected) {
          setExcludedRowIds((current) => {
            const next = new Set(current);
            if (selectable(source)) next.delete(rowId);
            else next.add(rowId);
            return next;
          });
        } else {
          setIncludedRowIds((current) => {
            const next = new Set(current);
            if (selectable(source)) next.add(rowId);
            else next.delete(rowId);
            return next;
          });
        }
      }
    } else {
      setSelected((current) => {
        const next = new Set(current);
        if (selectable(source)) next.add(index);
        else next.delete(index);
        return next;
      });
    }
    void persistRow(index, { ...source });
    setLookup(null);
    setDraftDoi(stripDoiPrefix(source.doi ?? ""));
    setNote(t("已撤销人工确认"));
  };

  const toggleReview = (index: number) => {
    if (openIndex === index) {
      setOpenIndex(null);
      setNote("");
      return;
    }
    setOpenIndex(index);
    setDraftDoi(stripDoiPrefix(records[index]?.doi ?? ""));
    setLookup(null);
    setNote("");
  };

  const copyDoi = async (doi: string) => {
    try {
      await navigator.clipboard.writeText(doi);
      setNote(t("已复制 DOI"));
    } catch {
      setNote(t("无法写入剪贴板，请手动选中复制"));
    }
  };

  /** 联网只查注册接口（Crossref→OpenAlex），查到什么就填什么，查不到留白。 */
  const lookupRow = async (index: number) => {
    const doi = stripDoiPrefix(draftDoi);
    if (!isDoiLike(doi)) {
      setNote(t("DOI 形状不合法：应以 10.xxxx/ 开头"));
      return;
    }
    setLookupBusy(true);
    setNote("");
    try {
      const payload = await api.post<LookupPayload>("/api/discover/lookup-doi", { doi });
      setLookup(payload);
      if (!payload.found) {
        setNote(t("注册接口没有返回书目，仍需人工核对"));
        return;
      }
      const meta = payload.metadata;
      const patched: BibRecordDict = { ...records[index], doi: payload.doi };
      if (meta.title) patched.title = meta.title;
      if (meta.first_author_family) patched.first_author_family = meta.first_author_family;
      if (meta.authors.length) patched.authors = meta.authors;
      if (typeof meta.year === "number") patched.year = meta.year;
      if (meta.journal) patched.journal = meta.journal;
      if (meta.volume) patched.volume = meta.volume;
      if (meta.pages) patched.pages = meta.pages;
      if (meta.kind) patched.kind = meta.kind;
      setRecords((current) => current.map((item, i) => (i === index ? patched : item)));
      // V4.3-W34：补出来的书目也要落库，否则刷新一次就白查了。
      void persistRow(index, {
        doi: payload.doi,
        title: patched.title,
        first_author_family: patched.first_author_family,
        authors: patched.authors,
        year: patched.year,
        journal: patched.journal,
        volume: patched.volume,
        pages: patched.pages,
        kind: patched.kind,
      });
      setNote(t("已按注册接口补全书目"));
    } catch (caught) {
      setLookup(null);
      setNote(caught instanceof ApiError
        ? t("查询失败：{msg}", { msg: caught.message })
        : t("查询失败：网络不可用"));
    } finally {
      setLookupBusy(false);
    }
  };

  /** 人工核实落定：合法 DOI 就顺手写回去，然后确认＋勾选。 */
  const markVerified = (index: number) => {
    const doi = stripDoiPrefix(draftDoi);
    setRecords((current) => current.map((record, i) => {
      if (i !== index) return record;
      return {
        ...record,
        ...(isDoiLike(doi) ? { doi } : {}),
        confirmation_status: "confirmed",
        decided_by: "human",
        tier: "B",
      };
    }));
    if (sessionId) {
      const rowId = records[index]?.row_id;
      if (rowId) {
        if (allConfirmedSelected) {
          setExcludedRowIds((current) => {
            const next = new Set(current);
            next.delete(rowId);
            return next;
          });
        } else {
          setIncludedRowIds((current) => new Set(current).add(rowId));
        }
      }
    } else {
      setSelected((current) => new Set(current).add(index));
    }
    void persistRow(index, {
      ...(isDoiLike(doi) ? { doi } : {}),
      confirmation_status: "confirmed",
      decided_by: "human",
      tier: "B",
    });
    setNote(t("已核实并勾选"));
  };

  /* ------------------------------------------- V4.3-W33B 虚拟滚动接线 ---- */

  const resultWrapRef = useRef<HTMLDivElement>(null);

  /** 行回调必须引用稳定，否则 `ResultRow` 的 `memo` 等于没写。
   *  做法：把最新闭包写进 ref，再给子组件一组只创建一次的转发函数。 */
  const rowActionsRef = useRef<RowActions | null>(null);
  rowActionsRef.current = {
    toggle,
    checkPointerDown: (index, event) =>
      rowSelect.handleCheckPointerDown(String(index), event),
    itemPointerEnter: (index) => rowSelect.handleItemPointerEnter(String(index)),
    rowShiftClick: (index, event) => rowSelect.handleItemClick(String(index), event),
    undoRow,
    confirmRow,
    toggleReview,
    markVerified,
    lookupRow,
    copyDoi,
    setDraftDoi,
    closeReview: () => setOpenIndex(null),
  };
  const rowActions = useMemo<RowActions>(() => ({
    toggle: (index) => rowActionsRef.current?.toggle(index),
    checkPointerDown: (index, event) => rowActionsRef.current?.checkPointerDown(index, event),
    itemPointerEnter: (index) => rowActionsRef.current?.itemPointerEnter(index),
    rowShiftClick: (index, event) => rowActionsRef.current?.rowShiftClick(index, event),
    undoRow: (index) => rowActionsRef.current?.undoRow(index),
    confirmRow: (index) => rowActionsRef.current?.confirmRow(index),
    toggleReview: (index) => rowActionsRef.current?.toggleReview(index),
    markVerified: (index) => rowActionsRef.current?.markVerified(index),
    lookupRow: async (index) => {
      await rowActionsRef.current?.lookupRow(index);
    },
    copyDoi: async (doi) => {
      await rowActionsRef.current?.copyDoi(doi);
    },
    setDraftDoi: (value) => rowActionsRef.current?.setDraftDoi(value),
    closeReview: () => rowActionsRef.current?.closeReview(),
  }), []);

  /** 只有展开的那一行拿到这个对象，其余行是 `null`——`memo` 的浅比较才能挡住。 */
  const reviewState = useMemo<RowReviewState>(
    () => ({ draftDoi, lookupBusy, lookup, note }),
    [draftDoi, lookupBusy, lookup, note],
  );

  /** 展开行在 `rows` 里的位置（不是记录下标）：虚拟滚动按位置算高度补偿。 */
  const openRowPosition = useMemo(
    () => (openIndex === null ? null : rows.findIndex((row) => row.index === openIndex)),
    [rows, openIndex],
  );

  /** 已勾选条目里的裸 DOI，去重后按行输出：丢进别的工具一次粘完。
   *  V4.3-W34：会话态下这只是**已加载那几页**的 DOI，真正的完整列表由
   *  `copyPickedDois` 走 `/export-dois` 在服务端算。 */
  const pickedDois = useMemo(() => {
    const out: string[] = [];
    records.forEach((record, index) => {
      if (!isSelected(record, index) || !selectable(record)) return;
      const doi = stripDoiPrefix(record.doi ?? "");
      if (doi && !out.includes(doi)) out.push(doi);
    });
    return out;
  }, [records, isSelected]);

  const copyPickedDois = async () => {
    try {
      let dois = pickedDois;
      if (sessionId) {
        // 会话态：即使只预览了前 500 行，复制出来的也必须是完整的 5,000 条——
        // 筛选与去重都在库里做，前端一个字节都不多拉。
        const payload = await api.exportSessionDois(sessionId, currentSelection());
        dois = payload.dois;
      }
      if (!dois.length) return;
      await navigator.clipboard.writeText(dois.join("\n"));
      setNote(t("已复制 {n} 条 DOI", { n: dois.length }));
    } catch {
      setNote(t("无法写入剪贴板，请手动选中复制"));
    }
  };

  const queue = useCallback((override?: string) => {
    const target = override ?? targetLibraryId;
    if (!target) {
      /* V4.3.1-W43B：没选目标库就不许提交——但也不把用户的选择丢掉：
         闸门里点一个库就直接续跑刚才这次入队。 */
      setLibraryGate(true);
      return;
    }
    setLibraryGate(false);
    if (sessionId) {
      // V4.3-W34：零 413 的主通道——只交一个 session_id + selection，
      // 请求体几百字节，5,000 条也不会超限。
      const selection = currentSelection();
      if (selection.mode !== "all_confirmed" && !(selection.row_ids ?? []).length) return;
      if (!selectedCount) return;
      const previewRows = records
        .filter((record, index) => isSelected(record, index) && selectable(record))
        .map(toPreviewRecord);
      onQueueSession?.({
        session_id: sessionId,
        selection,
        totalCount: selectedCount,
        previewRows,
        sourceName: session?.source_name,
      });
      return;
    }
    const picked = records
      .filter((record, index) => selected.has(index) && selectable(record))
      .map(toQueueRecord);
    if (!picked.length) return;
    onQueue(picked);
  }, [
    sessionId, currentSelection, selectedCount, records, isSelected,
    onQueueSession, session, selected, onQueue, targetLibraryId,
  ]);

  /* --------------------------------------------------------- V3.5-W24 ----
   * 侧栏 Agent 裁决：脚本只写一个批次文件，真正的判断发生在用户看得见的侧栏里，
   * 结论回来还要过服务端的 ADR-0002 硬门。这一页只做三件事：送提示词、轮询结果、
   * 把 confirmed 的行应用到列表（`pristine` 一个字节都不动，撤销随时能回滚）。
   *
   * 没有这一层时，"模型说这篇是它"就等于"入库"，那是 v7.2–v7.7 那条子进程链路的
   * 老毛病；现在 blocked / rejected 也是正式结论，页面上必须如实显示。
   *
   * 状态声明在文件靠上的位置（与 records 同组）：`applyTerminal` 需要在这里
   * 调用 `resetAdjudicationState()`，而它比本段更早定义。
   */

  /** V4.0-W26：只数**还没有结论**的行。被拒/被拦的行不再回到池子里。 */
  const pendingCount = useMemo(() => records.filter(isUnadjudicated).length, [records]);

  /** 被拒 + 被拦的总数：「筛选 ▾」里的入口与徽章都用它。 */
  const adjudicatedRejectedCount = useMemo(
    () => records.filter(isAdjudicatedRejected).length,
    [records],
  );

  /**
   * V4.3-W34：会话态下「还有没有待裁决的」以服务端统计为准。
   *
   * 已加载的那一页可能恰好全是已确认，按本地数算按钮就会被误禁用；反过来，服务端
   * 也不会告诉我们"有多少行还没结论"（`counts` 只分三种状态），所以这里用
   * `review + not_found` 当上界——真正准确的数由 `adjudicate/prepare` 的 `total` 给。
   */
  const adjudicatePool = sessionId
    ? counts.review + counts.not_found
    : pendingCount;

  const startAdjudication = useCallback(async () => {
    if (adjudicateBusy) return;
    let body: Parameters<typeof api.adjudicatePrepare>[0];
    if (sessionId) {
      // V4.3-W34：零 413——请求体只有一个 `session_id`（< 1 KiB）。待裁决行、锚点、
      // 来源名全由服务端从会话库里取，前端不再回传几百 KB 到几 MB 的 records。
      // 「有没有待裁决条目」也交给服务端回答：本地那几百行算出来的数不准。
      body = { session_id: sessionId };
    } else {
      if (!records.length) return;
      // `row_id` 是这一轮唯一的对账键。缺了就先补一个（后端对缺省值用同一个公式），
      // 否则 Agent 提交回来的结论无法安全落回某一行——宁可当场补齐，不做模糊匹配。
      const staged = records.map((record, index) => (
        record.row_id
          ? record
          : { ...record, row_id: `r${String(index + 1).padStart(4, "0")}` }
      ));
      if (staged.some((record, index) => record !== records[index])) setRecords(staged);
      // V4.0-W26：**只发还没有结论的行**。这是"同一批被拒条目被无限重发"的正面修复：
      // 游标必须真的前进（378 → 278 → 178 → 78 → 0），否则第二次点击就是在重放。
      const pending = staged.filter(isUnadjudicated);
      // 锚点仍然取**全部**已确认标题：它们提供"同一份参考目录里已确认的著作"上下文，
      // 与被裁决的行是不是同一批无关。
      const anchors = staged
        .filter((record) => record.confirmation_status === "confirmed" && record.title)
        .map((record) => String(record.title));
      const excludeRowIds = staged
        .filter((record) => Boolean(record.adjudication_verdict) && record.row_id)
        .map((record) => String(record.row_id));
      if (!pending.length) {
        setAdjudicateNotice(t("没有待裁决条目：全部都有结论了"));
        return;
      }
      body = {
        records: pending,
        source_name: result?.source_name ?? "",
        anchors,
        exclude_row_ids: excludeRowIds,
      };
    }

    setAdjudicateBusy(true);
    setAdjudicateNotice("");
    setAdjudication(null);
    setAdjudicateApplied(false);
    try {
      const payload = await api.adjudicatePrepare(body);
      if (!payload.total) {
        setAdjudicateNotice(t("没有待裁决条目：全部都有结论了"));
        return;
      }
      setAdjudicateBatch(payload.batch_id);
      setAdjudicateNotice(
        t("裁决批次已就绪：{n} 条（择一 {d} / 补 DOI {r}）", {
          n: payload.total,
          d: payload.decide_count,
          r: payload.recover_count,
        }),
      );
      try {
        await onSendToTerminal(payload.prompt);
      } catch {
        // 批次已经落盘了：终端起不来不影响 Agent 自己按技能去读。
        setAdjudicateNotice(t("批次已写好，但侧栏终端不可用：请手动把提示词粘贴进终端"));
      }
    } catch (caught) {
      setAdjudicateNotice(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("写裁决批次失败"));
      playSound("warn");
    } finally {
      setAdjudicateBusy(false);
    }
  }, [sessionId, records, result, onSendToTerminal, adjudicateBusy, t]);

  /* 2.5 秒一轮：Agent 提交是个外部事件，除了轮询没有别的信号。
     found 一次就停——结果不会原地改写，用户还没点「应用到列表」时更不该再拉。 */
  useEffect(() => {
    if (!adjudicateBatch) return undefined;
    let closed = false;
    let timer: number | null = null;
    const tick = async () => {
      if (closed) return;
      let landed = false;
      try {
        const payload = await api.adjudicateResult(adjudicateBatch);
        if (closed) return;
        if (payload.found && (payload.decisions?.length ?? 0) > 0) {
          setAdjudication(payload);
          setAdjudicateNotice("");
          landed = true;
        }
      } catch {
        // 轮询失败不打扰：Agent 可能正写到一半，下一轮再试。
      }
      if (closed || landed) return;
      timer = window.setTimeout(() => void tick(), 2500);
    };
    void tick();
    return () => {
      closed = true;
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [adjudicateBatch]);

  /* 打开「解析后自动唤起侧栏裁决」时，一次解析只自动发起一次（ref 闸门防重入）。 */
  useEffect(() => {
    if (!autoAdjudicate || !result) return;
    if (autoAdjudicatedRef.current === result) return;
    autoAdjudicatedRef.current = result;
    if (records.some(isUnadjudicated)) {
      void startAdjudication();
    }
  }, [autoAdjudicate, result, records, startAdjudication]);

  const applyAdjudication = useCallback(async () => {
    const decisions = adjudication?.decisions ?? [];
    if (!decisions.length) return;
    if (sessionId) {
      // V4.3-W34：会话态不在前端"应用到列表"——结论由服务端原子写回
      // `sessions.sqlite3`，然后刷新当前可见页与统计。这样刷新页面、或者送 Stage-2
      // 拿到的都是库里的那份，不依赖一次内存里的 apply。
      setAdjudicateBusy(true);
      try {
        const payload = await api.adjudicateApply(sessionId, adjudicateBatch || undefined);
        if (!payload.found) {
          setAdjudicateNotice(t("Agent 还没提交这一批裁决"));
          return;
        }
        setServerCounts(payload.counts);
        setServerTierCounts(payload.tier_counts);
        setAdjudicateApplied(true);
        setAdjudicateNotice(t("已应用 Agent 裁决：确认 {n} 条，其余保留原状态", {
          n: payload.confirmed ?? 0,
        }));
        playSound("success");
        setAdjudicateBatch("");
        sessionOffsetRef.current = 0;
        await loadSessionPage(false);
        await refreshSession(sessionId);
      } catch (caught) {
        setAdjudicateNotice(caught instanceof ApiError
          ? `${caught.code} ${caught.message}`
          : t("应用裁决失败"));
        playSound("warn");
      } finally {
        setAdjudicateBusy(false);
      }
      return;
    }
    const byRow = new Map(decisions.map((decision) => [decision.row_id, decision]));
    // 先算清楚"哪几行真的会变成 confirmed"：setState 的 updater 是延迟执行的，
    // 在里面累加计数会在 StrictMode 下重复，也会让提示语永远是 0。
    const acceptedIndexes = new Set<number>();
    records.forEach((record, index) => {
      const decision = record.row_id ? byRow.get(record.row_id) : undefined;
      if (decision?.verdict === "confirmed" && decision.doi) acceptedIndexes.add(index);
    });
    setRecords((current) => current.map((record) => {
      const decision = record.row_id ? byRow.get(record.row_id) : undefined;
      if (!decision) return record;
      // V4.0-W26：**三种结论都要落标记**。`rejected` / `blocked` 也是结论——只记
      // 理由而不记 verdict，下一批就会把它们重新算进"待裁决"，这正是游标卡死的
      // 原因。`adjudication_verdict` 是游标，`adjudication_reason` 是给人看的说明。
      const verdict = decision.verdict;
      const reason = decision.reason;
      if (verdict !== "confirmed" || !decision.doi) {
        return { ...record, adjudication_verdict: verdict, adjudication_reason: reason };
      }
      const meta = decision.metadata ?? {};
      const patched: BibRecordDict = {
        ...record,
        doi: decision.doi,
        confirmation_status: "confirmed",
        decided_by: "llm",
        tier: "B",
        adjudication_verdict: "confirmed",
        adjudication_reason: reason,
      };
      if (meta.title) patched.title = meta.title;
      if (meta.first_author_family) patched.first_author_family = meta.first_author_family;
      if (meta.authors?.length) patched.authors = meta.authors;
      if (typeof meta.year === "number") patched.year = meta.year;
      if (meta.journal) patched.journal = meta.journal;
      if (meta.volume) patched.volume = meta.volume;
      if (meta.pages) patched.pages = meta.pages;
      if (meta.kind) patched.kind = meta.kind;
      return patched;
    }));
    setSelected((current) => {
      const next = new Set(current);
      acceptedIndexes.forEach((index) => next.add(index));
      return next;
    });
    setAdjudicateApplied(true);
    setAdjudicateNotice(t("已应用 Agent 裁决：确认 {n} 条，其余保留原状态", {
      n: acceptedIndexes.size,
    }));
    playSound("success");
    // 这一批的结论已经落回列表：批次文件不再需要轮询，避免下一次解析被旧批次干扰。
    setAdjudicateBatch("");
  }, [adjudication, records, t, sessionId, adjudicateBatch, loadSessionPage, refreshSession]);

  const dismissAdjudication = useCallback(() => {
    setAdjudication(null);
    setAdjudicateBatch("");
    setAdjudicateApplied(false);
    setAdjudicateNotice(t("已忽略这批裁决"));
  }, [t]);

  /* --------------------------------------------------------- V3.2-W16 ----
   * Agent hand-off: `literature-discovery` writes `staging_discovery/candidates.json`;
   * we detect it once on mount, and the user can pull it into this table with one
   * click. Nothing is imported behind their back — the file is only *detected*.
   */
  const [candidates, setCandidates] = useState<DiscoveryCandidatesPayload | null>(null);
  const [candidateBusy, setCandidateBusy] = useState(false);
  const [candidateNotice, setCandidateNotice] = useState("");

  const checkCandidates = useCallback(async () => {
    setCandidateBusy(true);
    try {
      const payload = await api.discoveryCandidates();
      setCandidates(payload);
      setCandidateNotice(
        payload.found && payload.summary
          ? t("Agent 清单：{n} 篇（中文 {zh} / 英文 {en}，含 DOI {doi}）", {
              n: payload.summary.total,
              zh: payload.summary.zh_count,
              en: payload.summary.en_count,
              doi: payload.summary.with_doi,
            })
          : "",
      );
    } catch (caught) {
      // A missing file is not an error (found:false); a *parse* failure is, and
      // the server's code is what the user can act on.
      setCandidates(null);
      setCandidateNotice(
        caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("清单解析失败"),
      );
    } finally {
      setCandidateBusy(false);
    }
  }, [t]);

  useEffect(() => {
    void checkCandidates();
  }, [checkCandidates]);

  const loadCandidates = useCallback(() => {
    const incoming = candidates?.records ?? [];
    if (!incoming.length) return;
    setRecords(incoming);
    setPristine(incoming);
    setSelected(new Set(incoming.map((_record, index) => index)));
    setTier("all");
    setStatus("all");
    setQuery("");
    setNote(t("已从清单载入 {n} 条", { n: incoming.length }));
    onQueue(incoming);
  }, [candidates, onQueue, t]);

  /* --------------------------------------------------------- V3.3-W18 ----
   * 反方向：Zotero 里「有条目、却没有本地 PDF」的文献回流进下载队列。
   *
   * 两个端点：`GET /api/zotero/missing-pdfs` 只读扫描（分类可筛），
   * `POST /api/zotero/import-missing` 只把这批条目的元数据与一个 QUEUED
   * 任务写进目标库——PDF 由 Stage-2/3 去拿，绝不在 Zotero 里搬文件。
   *
   * 全部只读：扫描是服务端复制快照读完即删，Zotero 那边一个字节都不动；
   * 分类下拉与目标库都只是「范围」，不是权限。
   */
  const [zoteroMissing, setZoteroMissing] = useState<ZoteroMissingPayload | null>(null);
  const [zoteroCollectionList, setZoteroCollectionList] = useState<ZoteroCollection[]>([]);
  const [zoteroCollection, setZoteroCollection] = useState("");
  const [zoteroPicked, setZoteroPicked] = useState<Set<string>>(new Set());
  const [zoteroBusy, setZoteroBusy] = useState(false);
  const [zoteroNotice, setZoteroNotice] = useState("");
  const [zoteroImported, setZoteroImported] = useState<ZoteroImportMissingPayload | null>(
    null,
  );
  const [libraries, setLibraries] = useState<LibraryEntry[]>([]);
  const [targetLibrary, setTargetLibrary] = useState("");

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const payload = await api.zoteroCollections();
        if (!cancelled) setZoteroCollectionList(payload.collections ?? []);
      } catch {
        // 没装 Zotero = 空下拉；这是正常状态，不该在页面上喊错。
      }
      try {
        const payload = await api.get<{ ok: boolean; libraries: LibraryEntry[] }>(
          "/api/libraries",
        );
        if (!cancelled) {
          setLibraries(payload.libraries ?? []);
          setTargetLibrary((current) => current || payload.libraries?.[0]?.id || "");
        }
      } catch {
        /* 库列表读不到就留空，导入按钮自然禁用 */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const scanZoteroMissing = useCallback(async () => {
    setZoteroBusy(true);
    setZoteroNotice("");
    setZoteroImported(null);
    try {
      const payload = await api.zoteroMissingPdfs(zoteroCollection || undefined);
      setZoteroMissing(payload);
      setZoteroCollectionList(payload.collections ?? []);
      setZoteroPicked(new Set((payload.items ?? []).map((item) => item.item_key)));
      setZoteroNotice(
        t("缺 PDF {total} · 无附件 {no_pdf} · 断链 {broken}", {
          total: payload.total,
          no_pdf: payload.no_pdf_count,
          broken: payload.broken_link_count,
        }),
      );
    } catch (caught) {
      setZoteroMissing(null);
      setZoteroPicked(new Set());
      setZoteroNotice(
        caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("扫描失败"),
      );
    } finally {
      setZoteroBusy(false);
    }
  }, [t, zoteroCollection]);

  const toggleZoteroItem = useCallback((key: string) => {
    setZoteroPicked((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);

  const zoteroItemCount = zoteroMissing?.items.length ?? 0;
  const zoteroAllPicked = zoteroItemCount > 0 && zoteroPicked.size === zoteroItemCount;
  const pickAllZotero = useCallback(() => {
    setZoteroPicked(
      zoteroAllPicked
        ? new Set()
        : new Set((zoteroMissing?.items ?? []).map((item) => item.item_key)),
    );
  }, [zoteroAllPicked, zoteroMissing]);

  const openInZotero = useCallback(
    async (selectUri: string) => {
      try {
        await api.zoteroOpen(selectUri);
      } catch (caught) {
        setZoteroNotice(
          caught instanceof ApiError ? `${caught.code} ${caught.message}`
            : t("无法唤起 Zotero"),
        );
      }
    },
    [t],
  );

  const importZoteroMissing = useCallback(async () => {
    if (!targetLibrary || !zoteroPicked.size) return;
    setZoteroBusy(true);
    setZoteroNotice("");
    try {
      const payload = await api.zoteroImportMissing({
        library_id: targetLibrary,
        item_keys: Array.from(zoteroPicked),
        collection_key: zoteroCollection || undefined,
      });
      setZoteroImported(payload);
      setZoteroNotice(
        t("已导入 {n} 篇（已存在 {m}，跳过 {k}）", {
          n: payload.imported,
          m: payload.skipped_existing,
          k: payload.rejected,
        }),
      );
    } catch (caught) {
      setZoteroImported(null);
      setZoteroNotice(
        caught instanceof ApiError ? `${caught.code} ${caught.message}`
          : t("导入失败"),
      );
    } finally {
      setZoteroBusy(false);
    }
  }, [t, targetLibrary, zoteroCollection, zoteroPicked]);

  const stagedCount = files.length + paths.length + (folder ? 1 : 0);
  const hasLocalInput = stagedCount > 0;
  const stageText = hasLocalInput
    ? offline
      ? t("正在离线本地解析文件…")
      : useGrobid
        ? t("正在解析文件（GROBID → 交叉核验）…")
        : t("正在解析文件…")
    : offline
      ? t("正在离线本地解析…")
      : t("正在解析 DOI / 引文…");

  /* --------------------------------------------------------- V3.5-W23 ----
   * 双层进度：文件层（第几份 / 共几份）与条目层（当前文件里核验到第几条）。
   *
   * 进度条按"已完成文件数 + 当前文件内的比例"折算——引文总数要等每份 PDF
   * 解析完才知道，拿不到就别假装有分母。解析（extract）阶段一律走不确定波纹。
   */
  const live = Boolean(taskId);
  const meta = (task?.meta ?? {}) as Record<string, unknown>;
  const metaNumber = (key: string): number => {
    const value = Number(meta[key]);
    return Number.isFinite(value) ? value : 0;
  };
  const fileIndex = metaNumber("file_index");
  const fileTotal = metaNumber("file_total") || Number(task?.total) || 0;
  const refDone = metaNumber("ref_done");
  const refTotal = metaNumber("ref_total");
  const filePhase = String(meta["file_phase"] ?? "");
  const fileName = String(meta["file_name"] ?? "") || (task?.current_item ?? "");
  const extracting = live && (filePhase === "extract" || task?.state === "queued");
  const livePercent = (() => {
    if (!fileTotal) return 0;
    const fraction = refTotal > 0 ? Math.min(1, refDone / refTotal) : 0;
    const completed = Math.max(0, fileIndex - 1) + fraction;
    return Math.round(Math.min(1, completed / fileTotal) * 100);
  })();
  const paused = Boolean(task?.paused) || task?.state === "paused";
  const stopping = aborting || Boolean(task?.cancelled);

  const grobidDot = !grobidStatus
    ? "dot"
    : grobidStatus.available
      ? "dot ok"
      : grobidStarting || grobidStatus.starting
        ? "dot warn"
        : "dot err";
  /* 只在"这一轮要用 GROBID"时提示不可用：用户勾了「离线」还说 GROBID 没开
     就是纯噪音。 */
  const grobidOffline = Boolean(
    useGrobid && !offline && grobidStatus && !grobidStatus.available,
  );
  const grobidWarming = Boolean(grobidStarting || grobidStatus?.starting);

  /* ------------------------------------------------------------- 菜单项 ---- */

  /* 「筛选 ▾」的全部二级条件。一级只留"状态分段 + 搜索"两件，其余收进弹层：
     档位、来源文件、被拒口径、重置标记——它们都是低频且会改变结果口径的操作。 */
  const filterItems: PopoverEntry[] = [
    {
      id: "tier-all",
      label: t("全档"),
      checked: tier === "all",
      onSelect: () => setTier("all"),
    },
    ...tiers.map((name) => ({
      id: `tier-${name}`,
      label: name,
      hint: String(tierCounts[name] ?? 0),
      checked: tier === name,
      onSelect: () => setTier(name),
    })),
    ...(sourceNames.length > 1
      ? [
          { id: "src-sep", divider: true } as PopoverEntry,
          {
            id: "src-all",
            label: t("全部来源"),
            checked: sourceFilter === "all",
            onSelect: () => setSourceFilter("all"),
          } as PopoverEntry,
          ...sourceNames.map((name) => ({
            id: `src-${name}`,
            label: baseName(name),
            hint: String(
              records.filter((record) => (record.sources ?? []).includes(name)).length,
            ),
            checked: sourceFilter === name,
            onSelect: () => setSourceFilter(name),
          } as PopoverEntry)),
        ]
      : []),
    { id: "reject-sep", divider: true } as PopoverEntry,
    {
      id: "rejected",
      label: t("Agent 已拒 ({n})", { n: adjudicatedRejectedCount }),
      checked: showRejected,
      disabled: !adjudicatedRejectedCount,
      onSelect: () => setShowRejected((current) => !current),
    },
    {
      id: "reset-marks",
      label: t("重置裁决标记"),
      icon: <Undo2 size={13} />,
      disabled: !adjudicatedRejectedCount,
      onSelect: resetAdjudicationMarks,
    },
  ];

  /* 布局预设：网格自带的工具条被藏起来，入口由顶栏的「⊞ 布局」统一提供
     （V4.0.1 Wave 28：四页同一个位置、同一个按钮，不再各藏各的）。 */
  useLayoutSlot({
    page: "discover",
    presets,
    presetId: gridPreset,
    choose: (id) => {
      const preset = presets.find((item) => item.id === id);
      if (preset) gridRef.current?.choosePreset(preset.id);
    },
    // V4.3.2-W47B：把编辑态入口交回顶栏——`hideBar` 之后它是唯一入口。
    edit: () => gridRef.current?.startEdit(),
  });

  /* 二级筛选是否生效：决定「筛选 ▾」右上角那个小圆点。 */
  const filterActive = tier !== "all" || sourceFilter !== "all" || showRejected;

  /* 解析选项里是否有非默认值：决定 ⚙ 上的小圆点（离线 / 关 GROBID / 自动裁决）。 */
  const optionsActive = offline || !useGrobid || autoAdjudicate;

  const statusOptions: Array<{ id: "all" | Status; label: string; n: number }> = [
    { id: "all", label: t("全部"), n: counts.total },
    { id: "confirmed", label: t("已确认"), n: counts.confirmed },
    { id: "review", label: t("待核实"), n: counts.review },
    { id: "not_found", label: t("未找到"), n: counts.not_found },
  ];

  /* ---------------------------------------------------------- 输入卡 ------ */

  const stagedChips = (
    <div className="cmd-bar file-bar">
      <span className="cmd-meta">{t("{n} 个文件", { n: stagedCount })}</span>
      {folder ? (
        <label className="file-check" title={t("连同子文件夹一起解析")}>
          <input
            type="checkbox"
            checked={recursive}
            disabled={live}
            onChange={(event) => setRecursive(event.target.checked)}
          />
          {t("包含子文件夹")}
        </label>
      ) : null}
      <div className="chips file-chips">
        {files.map((item, index) => (
          <span className="chip file-chip" key={fileKey(item)} title={item.name}>
            <span className="file-chip-name">{item.name}</span>
            {live ? null : (
              <button className="chip-x" title={t("移除")} onClick={() => removeFile(index)}>
                <X size={10} />
              </button>
            )}
          </span>
        ))}
        {paths.map((item, index) => (
          <span className="chip file-chip mono" key={item} title={item}>
            <span className="file-chip-name">{baseName(item)}</span>
            {live ? null : (
              <button className="chip-x" title={t("移除")} onClick={() => removePath(index)}>
                <X size={10} />
              </button>
            )}
          </span>
        ))}
        {folder ? (
          <span className="chip file-chip" title={folder}>
            <FolderOpen size={11} />
            <span className="file-chip-name">{baseName(folder)}</span>
            {live ? null : (
              <button
                className="chip-x"
                title={t("移除")}
                onClick={() => {
                  setFolder("");
                  setRecursive(false);
                }}
              >
                <X size={10} />
              </button>
            )}
          </span>
        ) : null}
      </div>
      {capNotice ? <span className="cmd-meta is-warn">{capNotice}</span> : null}
    </div>
  );

  const inputSummary = (
    <div className="cmd-bar">
      <FileText size={13} className="muted" />
      <span className="cmd-title">{t("已解析")}</span>
      <span className="cmd-meta" title={result?.source_name || undefined}>
        {t("{n} 条", { n: counts.total })}
        {failures.length ? ` · ${t("含 {n} 份失败", { n: failures.length })}` : ""}
        {result?.source_name ? ` · ${result.source_name}` : ""}
      </span>
      {runTone === "warn" && runNotice ? (
        <span className="cmd-meta is-warn ellip" title={runNotice}>{runNotice}</span>
      ) : null}
      <span className="spacer" />
      <button
        className="cmd-trigger"
        onClick={() => {
          playSound("expand");
          setInputCollapsed(false);
        }}
      >
        <ChevronDown size={13} /> {t("展开输入")}
      </button>
      <button className="cmd-trigger" onClick={clearAll}>
        <X size={13} /> {t("清空")}
      </button>
    </div>
  );

  const inputExpanded = (
    <>
      {/* V4.0.1（Wave 28）：宽屏分栏下左卡只有 5 列宽，这条命令条必须**自己换行**，
          而不是把「开始解析」压成竖排的「始 / 解」。路径框先缩（`flex: 1 1 140px`），
          按钮 `flex-shrink: 0`，空间不够时整条折成两行。 */}
      <div className="cmd-bar discover-cmd">
        <label className="search is-grow" title={t("本地文件完整路径（可多行）")}>
          <FileText size={13} />
          <input
            className="input bare mono"
            placeholder={t("粘贴本地路径，多行可批量，如 …\\Papers\\ref.pdf")}
            value={pathDraft}
            spellCheck={false}
            disabled={live}
            onChange={(event) => setPathDraft(event.target.value)}
            onPaste={(event) => {
              const pasted = event.clipboardData.getData("text");
              const lines = pasted.split(/[\r\n]+/).map(cleanPath).filter(Boolean);
              if (!lines.length || !lines.every(looksLikePath)) return;
              event.preventDefault();
              stagePaths(lines);
              setPathDraft("");
            }}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                commitPathDraft();
              }
              if (event.key === "Escape") setPathDraft("");
            }}
          />
          {pathDraft ? (
            <button className="icon-btn mini" title={t("清空")} onClick={() => setPathDraft("")}>
              <X size={12} />
            </button>
          ) : null}
        </label>
        <button
          className="icon-btn"
          title={t("选择文件（PDF / TXT / JSON / RIS / ENW，可多选）")}
          disabled={live}
          onClick={() => inputRef.current?.click()}
        >
          <Upload size={15} />
        </button>
        <input
          ref={inputRef}
          className="sr-only"
          type="file"
          multiple
          accept={DISCOVER_ACCEPT}
          onChange={(event) => {
            stageFiles(Array.from(event.target.files ?? []));
            event.target.value = "";
          }}
        />
        <button
          className="icon-btn"
          title={t("选择文件夹（批量解析其中的 PDF / TXT / JSON / RIS / ENW）")}
          disabled={live}
          onClick={() => void pickFolder()}
        >
          <FolderOpen size={15} />
        </button>
        <button
          className="icon-btn"
          title={t("从剪贴板导入（路径 / DOI / 引文 / JSON）")}
          disabled={live}
          onClick={() => void pasteClipboard()}
        >
          <ClipboardPaste size={15} />
        </button>
        <button
          className="btn primary"
          onClick={() => void parse()}
          disabled={live}
          title={hasLocalInput
            ? t("批量解析：逐份解析后合并去重，可暂停 / 中止")
            : t("解析粘贴的 DOI / 引文")}
        >
          <FileText size={13} /> {hasLocalInput ? t("开始批量解析") : t("开始解析")}
        </button>

        {/* ⚙ 解析选项：GROBID / 离线 / 自动裁决 / Agent 清单 / 清空。
            这些开关一天改不了一次，没有理由各占一行。 */}
        <PopoverMenu
          label={t("解析选项")}
          iconOnly
          active={optionsActive}
          trigger={<Settings2 size={15} />}
          width={300}
          panelClassName="is-options"
        >
          <div className="popover-row">
            <span className="popover-row-label">GROBID</span>
            <span
              className={grobidDot}
              title={!grobidStatus
                ? t("尚未检测")
                : grobidStatus.available
                  ? t("GROBID 已就绪")
                  : grobidWarming
                    ? t("GROBID 正在启动")
                    : t("GROBID 未连接")}
            />
            <button
              className={`switch${useGrobid ? " is-on" : ""}`}
              role="switch"
              aria-checked={useGrobid}
              title={t(useGrobid ? "PDF 走 GROBID 解析：开启" : "PDF 走 GROBID 解析：关闭")}
              onClick={() => {
                playSound("toggle");
                setUseGrobid((value) => !value);
              }}
            >
              <span className="knob" />
            </button>
          </div>
          <p className="popover-note">
            {!grobidStatus
              ? t("尚未检测")
              : grobidStatus.available
                ? t("GROBID 已就绪")
                : grobidWarming
                  ? t("正在后台启动 GROBID…（首次启动要几十秒）")
                  : t("GROBID 未连接：PDF 会退回内置解析器")}
          </p>
          {grobidOffline ? (
            <div className="popover-row">
              {grobidStatus?.launch_configured ? (
                <button className="btn tiny primary" onClick={() => void startGrobidManually()}>
                  <Play size={11} /> {t("启动 GROBID")}
                </button>
              ) : (
                <button className="btn tiny" onClick={() => onOpenSettings("general")}>
                  {t("配置启动途径")}
                </button>
              )}
              <button className="btn tiny subtle" onClick={() => void probeGrobid()}>
                <RefreshCw size={11} /> {t("重新检测")}
              </button>
              <button
                className="icon-btn mini help-dot"
                title={t("查看 GROBID 配置教程")}
                onClick={() => onOpenHelp("grobid-setup")}
              >
                <CircleHelp size={12} />
              </button>
            </div>
          ) : null}

          <div className="popover-row">
            <span className="popover-row-label">{t("离线")}</span>
            <button
              className={`switch${offline ? " is-on" : ""}`}
              role="switch"
              aria-checked={offline}
              title={t(offline ? "离线仅本地解析：开启" : "离线仅本地解析：关闭")}
              onClick={() => {
                playSound("toggle");
                setOffline((value) => !value);
              }}
            >
              <span className="knob" />
            </button>
          </div>

          <div className="popover-row">
            <span
              className="popover-row-label"
              title={t("解析完成后自动写下裁决批次，并把提示词送进侧栏 Agent")}
            >
              {t("解析后自动唤起侧栏裁决")}
            </span>
            <button
              className={`switch${autoAdjudicate ? " is-on" : ""}`}
              role="switch"
              aria-checked={autoAdjudicate}
              disabled={live}
              title={t("解析完成后自动写下裁决批次，并把提示词送进侧栏 Agent")}
              onClick={() => {
                playSound("toggle");
                setAutoAdjudicate((value) => !value);
              }}
            >
              <span className="knob" />
            </button>
          </div>

          <div className="popover-sep" />
          <button
            className="popover-item"
            disabled={candidateBusy}
            title={t("读取 staging_discovery/candidates.json（Agent 调研清单）")}
            onClick={() => {
              playSound("tap");
              void checkCandidates();
            }}
          >
            <span className="popover-icon"><SearchCheck size={13} /></span>
            <span className="popover-label">{t("检测 Agent 调研清单")}</span>
            {candidateBusy ? <RefreshCw size={12} className="popover-hint" /> : null}
          </button>
          <button
            className="popover-item"
            disabled={live}
            onClick={() => {
              playSound("tap");
              clearAll();
            }}
          >
            <span className="popover-icon"><X size={13} /></span>
            <span className="popover-label">{t("清空")}</span>
          </button>
        </PopoverMenu>
      </div>

      {stagedCount ? stagedChips : null}

      <textarea
        className="input area"
        rows={3}
        placeholder={t("DOI、引文、GB/T 7714 题录或 JSON 批次")}
        value={text}
        spellCheck={false}
        disabled={live}
        onChange={(event) => setText(event.target.value)}
      />

      {/* Agent 调研清单只在**真的存在**时占一行：没有时它只是 ⚙ 里的一个动作。 */}
      {candidates?.found && candidates.summary ? (
        <div className="cmd-bar candidate-bar">
          <span className="badge accent" title={candidates.path}>
            {t("Agent 清单：{n} 篇（中文 {zh} / 英文 {en}，含 DOI {doi}）", {
              n: candidates.summary.total,
              zh: candidates.summary.zh_count,
              en: candidates.summary.en_count,
              doi: candidates.summary.with_doi,
            })}
          </span>
          <span className="spacer" />
          <button
            className="btn tiny"
            disabled={!candidates.records.length}
            onClick={loadCandidates}
            title={t("把清单里的条目放进本页并转交下载队列，仅导入元数据，不下载")}
          >
            <Download size={12} /> {t("导入到下载队列")}
          </button>
        </div>
      ) : null}
      {candidateNotice && !candidates?.found ? (
        <span className="cmd-meta is-warn">{candidateNotice}</span>
      ) : null}

      {error ? <span className="hint-inline err">{error}</span> : null}

      {/* V3.5-W23：活进度条。两层标签（文件 / 条目）+ 暂停 + 中止。 */}
      {live ? (
        <div
          className={`task-bar${paused ? " is-paused" : ""}${stopping ? " is-cancelled" : ""}`}
          data-testid="discover-progress"
          data-state={task?.state ?? "running"}
        >
          <div className="task-bar-row">
            <span className={`badge ${paused ? "warn" : "accent"}`}>
              {paused ? t("已暂停") : extracting ? t("正在解析文件") : t("正在联网核验")}
            </span>
            {fileTotal > 0 ? (
              <span className="badge mono task-bar-count">
                {t("文件 {done}/{total}", { done: Math.max(1, fileIndex), total: fileTotal })}
              </span>
            ) : null}
            {fileName ? (
              <span className="hint-inline ellip task-bar-msg" title={fileName}>
                {fileName}
              </span>
            ) : null}
            <span className="spacer" />
            <span className="task-bar-time mono">
              {t("已用 {elapsed}", { elapsed: formatDuration(task?.elapsed_ms) })}
            </span>
            {task?.pausable ? (
              <button
                className="btn tiny"
                onClick={() => void togglePause()}
                title={paused
                  ? t("继续：从暂停处接着核验")
                  : t("暂停：在下一个条目之前停下，已完成的不会丢")}
              >
                {paused ? <Play size={11} /> : <Pause size={11} />}
                {paused ? t("继续") : t("暂停")}
              </button>
            ) : null}
            {stopping ? (
              <span className="badge warn">{t("正在中止…")}</span>
            ) : task?.cancellable ? (
              <button
                className="btn tiny"
                onClick={() => void abortTask()}
                title={t("中止：保留已完成条目，未开始的保持不动")}
              >
                <Square size={10} /> {t("中止")}
              </button>
            ) : null}
          </div>

          <div
            className={`progress task-bar-track${extracting && !paused ? " is-indeterminate" : ""}`}
            role="progressbar"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={extracting ? undefined : livePercent}
          >
            <div
              className="progress-fill"
              style={extracting ? { width: "38%" } : { width: `${livePercent}%` }}
            />
          </div>

          <div className="task-bar-row">
            <span className="badge mono">
              {t("联网核验 {done}/{total}", {
                done: refDone,
                total: refTotal || 0,
              })}
            </span>
            <span className="badge ok">{t("已确认 {n}", { n: metaNumber("confirmed") })}</span>
            <span className="badge warn">{t("待核实 {n}", { n: metaNumber("review") })}</span>
            <span className="badge">{t("未找到 {n}", { n: metaNumber("not_found") })}</span>
            <span className="spacer" />
            {String(task?.current_item ?? "") && !extracting ? (
              <span className="hint-inline ellip mono" title={String(task?.current_item ?? "")}>
                {String(task?.current_item ?? "")}
              </span>
            ) : null}
          </div>
        </div>
      ) : busy ? (
        <ActivityBar label={stageText} />
      ) : null}

      {runNotice ? (
        <div className={`run-strip${runTone === "warn" ? " is-warn" : " is-ok"}`}>
          <span className={`badge ${runTone === "warn" ? "warn" : "ok"}`}>{runNotice}</span>
          {failures.length ? (
            <span
              className="hint-inline ellip"
              title={failures.map((item) => `${item.name}: ${item.error}`).join("\n")}
            >
              {t("有 {n} 份文件解析失败", { n: failures.length })}
            </span>
          ) : null}
          <span className="spacer" />
          <button className="btn tiny subtle" onClick={() => setRunNotice("")}>
            {t("收起")}
          </button>
        </div>
      ) : null}
      {grobidOffline ? (
        <div className="grobid-strip">
          <span className={`dot ${grobidWarming ? "warn" : "err"}`} />
          <span className="grobid-text">
            {grobidWarming
              ? t("正在后台启动 GROBID…（首次启动要几十秒）")
              : t("GROBID 未打开：PDF 会退回内置解析器，字段可能不全")}
          </span>
          <span className="spacer" />
          {grobidWarming ? null : (
            <>
              {grobidStatus?.launch_configured ? (
                <button className="btn tiny primary" onClick={() => void startGrobidManually()}>
                  <Play size={11} /> {t("启动 GROBID")}
                </button>
              ) : (
                <button className="btn tiny" onClick={() => onOpenSettings("general")}>
                  {t("配置启动途径")}
                </button>
              )}
              <button className="btn tiny subtle" onClick={() => void probeGrobid()}>
                <RefreshCw size={11} /> {t("重新检测")}
              </button>
            </>
          )}
        </div>
      ) : null}
    </>
  );

  /* ---------------------------------------------------------- 结果表 ------ */

  /** 补查入口是否**该存在**：有中文行 / 有待裁决行 / 任务不在空闲态。
   *
   *  V4.3.1-W45B：这一条只是**必要条件**——具体画在哪里还要再过一遍状态：
   *  空闲且无报错 → 结果工具条右侧的紧凑按钮；运行 / 等人工 / 报错 → 状态条。
   *  以前空闲态也占一条 36px 的空 `.cmd-bar.cnki-bar`，左侧还挂着一个孤立的
   *  图标——没有任务在跑时那一行除了一个按钮什么都没有。 */
  const enrichEntryVisible = hasChineseRows || pendingCount > 0 || enrichState !== "IDLE";

  const resultBody = result ? (
    <div className="card grow discover-results">
      {/* 单行筛选条：状态分段 + 搜索 + 「筛选 ▾」。
          原来是四行（页头徽章 + 状态芯片 + 档位芯片 + 来源下拉 + 搜索框），
          光筛选就吃掉 160px 高度。 */}
      <div className="cmd-bar result-bar">
        <div className="seg-control" role="tablist" aria-label={t("按状态筛选")}>
          {statusOptions.map((option) => (
            <button
              key={option.id}
              role="tab"
              aria-selected={status === option.id}
              className={status === option.id ? "is-active" : ""}
              onClick={() => {
                if (status !== option.id) playSound("tap");
                setStatus(option.id);
              }}
            >
              {option.label}
              <span className="seg-n">{option.n}</span>
            </button>
          ))}
        </div>
        <label className="search">
          <Search size={13} />
          <input
            className="input bare"
            placeholder={t("过滤 DOI / 标题")}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
        </label>
        <span className="spacer" />
        {showRejected ? (
          <span className="stat-inline is-warn">{t("只看 Agent 已拒")}</span>
        ) : null}
        {/* V4.3-W34：还有文件没解析完（上次中途暂停/取消/重启）。续跑是会话独有的
            能力——上传临时文件的会话 `resumable` 为假，那时按钮不出现。 */}
        {sessionId && session && session.pending_files > 0 && session.resumable ? (
          <button
            className="btn tiny"
            disabled={sessionBusy || Boolean(taskId)}
            title={t("接着解析上次没跑完的文件，已完成的条目不会重来")}
            onClick={() => void resumeSession()}
          >
            <Play size={12} />{" "}
            {t("继续解析剩余文件（{n}）", { n: session.pending_files })}
          </button>
        ) : null}
        {result.file_count && result.file_count > 1 ? (
          <span className="stat-inline" title={(result.sources ?? []).join("\n")}>
            {t("{n} 个文件", { n: result.file_count })}
          </span>
        ) : null}
        {/* V4.3.1-W45B：空闲态的「补查知网元数据」收进结果工具条右侧。
            以前它独占一条 36px 高的空 `.cmd-bar.cnki-bar`，左侧还挂着一个孤立的
            图标——没有任务在跑时，那一行除了一个按钮什么都没有。运行/暂停/报错
            才需要那条状态条，空闲态不该为它留一行。 */}
        {sessionId && enrichEntryVisible && enrichState === "IDLE" && !enrich?.error ? (
          <button
            className="btn tiny"
            disabled={enrichBusy}
            title={t("逐条到知网补齐题名 / 作者 / 年份 / 学位信息（单标签页串行，带随机间隔）")}
            onClick={() => void startCnkiEnrich()}
          >
            <SearchCheck size={12} /> {t("补查知网元数据")}
          </button>
        ) : null}
        <PopoverMenu
          label={t("筛选")}
          trigger={<><Filter size={13} /> {t("筛选")}</>}
          active={filterActive}
          items={filterItems}
          width={260}
          align="end"
        />
      </div>

      {/* V3.5-W24：Agent 交回结论后的摘要条。拦截数必须显示——
          它才是"模型给了 DOI 但没过门"的可见证据。 */}
      {adjudication?.summary ? (
        <div className="cmd-bar adjudicate-bar">
          <Bot size={13} className="muted" />
          <span
            className="badge accent"
            title={adjudication.path ? String(adjudication.path) : undefined}
          >
            {t("Agent 已裁决：确认 {ok} · 恢复 {recovered} · 拒绝 {rejected} · 拦截 {blocked}", {
              ok: adjudication.summary.confirmed,
              recovered: adjudication.summary.recovered,
              rejected: adjudication.summary.rejected,
              blocked: adjudication.summary.blocked,
            })}
          </span>
          {adjudication.auto_validated ? (
            <span
              className="badge warn"
              title={t("这份结果不是通过工具提交的，服务端已就地重新过了一遍 ADR-0002 硬门")}
            >
              {t("已自动复核")}
            </span>
          ) : null}
          <span className="spacer" />
          {adjudicateNotice ? <span className="hint-inline ellip">{adjudicateNotice}</span> : null}
          <button
            className="btn tiny primary"
            disabled={adjudicateApplied || adjudicateBusy}
            title={t("把 confirmed 的行写进列表并勾选；拦截与拒绝只留理由，状态不变")}
            onClick={() => void applyAdjudication()}
          >
            <CheckCheck size={12} /> {adjudicateApplied ? t("已应用") : t("应用到列表")}
          </button>
          <button className="btn tiny subtle" onClick={dismissAdjudication}>
            {t("忽略")}
          </button>
        </div>
      ) : adjudicateBatch || adjudicateNotice ? (
        <div className="cmd-bar adjudicate-bar">
          <Bot size={13} className="muted" />
          {adjudicateNotice ? (
            <span className="hint-inline ellip">{adjudicateNotice}</span>
          ) : null}
          <span className="spacer" />
          {adjudicateBatch && !adjudicateNotice ? (
            <span className="badge">{t("等待侧栏 Agent 提交裁决…")}</span>
          ) : null}
          {adjudicateBatch ? (
            <button className="btn tiny subtle" onClick={dismissAdjudication}>
              {t("停止等待")}
            </button>
          ) : null}
        </div>
      ) : null}

      {/* V4.4-W37B：按需补查知网元数据的状态条。
          V4.3.1-W45B：**只有**运行 / 等人工 / 报错时才画这一条——空闲态的启动按钮
          已经收进上方结果工具条，不再为它留一行 36px 的空条。暂停态仍然要**说人话**
          ——"该你上一步了"，而不是甩一个错误码。 */}
      {sessionId && enrichEntryVisible && (enrichState === "RUNNING"
        || enrichState === "PAUSED_NEED_HUMAN" || Boolean(enrich?.error)) ? (
        <div className="cmd-bar cnki-bar">
          <SearchCheck size={13} className="muted" />
          {enrichState === "PAUSED_NEED_HUMAN" ? (
            <span className="badge warn cnki-pause" title={enrich?.pause_detail ?? ""}>
              {t("需要人工处理：{reason}", {
                reason: t(CNKI_PAUSE_LABEL[enrich?.pause_reason ?? ""] ?? "登录"),
              })}
            </span>
          ) : null}
          {enrichState === "RUNNING" || enrichState === "PAUSED_NEED_HUMAN" ? (
            <span className="hint-inline ellip" title={enrich?.current_title ?? ""}>
              {t("补查 {done} / {total} · 已补齐 {ok}", {
                done: enrich?.completed ?? 0,
                total: enrich?.total ?? 0,
                ok: enrich?.enriched ?? 0,
              })}
            </span>
          ) : null}
          {enrichState === "PAUSED_NEED_HUMAN" ? (
            <span className="hint-inline">{t("请在 Chrome 完成验证后点击继续")}</span>
          ) : null}
          {enrich?.error ? (
            <span className="hint-inline is-warn" title={enrich.error.detail}>
              {enrich.error.code}
            </span>
          ) : null}
          <span className="spacer" />
          {enrichState === "PAUSED_NEED_HUMAN" ? (
            <>
              <button className="btn tiny" onClick={() => void focusChrome()}>
                <ExternalLink size={12} /> {t("切回 Chrome")}
              </button>
              <button
                className="btn tiny primary"
                disabled={enrichBusy}
                onClick={() => void resumeCnkiEnrich()}
              >
                <Play size={12} /> {t("继续")}
              </button>
              <button
                className="btn tiny subtle"
                disabled={enrichBusy}
                onClick={() => void stopCnkiEnrich()}
              >
                <Square size={12} /> {t("停止")}
              </button>
            </>
          ) : enrichState === "RUNNING" ? (
            <button
              className="btn tiny subtle"
              disabled={enrichBusy}
              onClick={() => void stopCnkiEnrich()}
            >
              <Square size={12} /> {t("停止")}
            </button>
          ) : null}
        </div>
      ) : null}

      <div className="table-wrap" ref={resultWrapRef}>
        <table className="table">
          <thead>
            <tr>
              <th className="c-check" />
              <th className="c-num">#</th>
              <th className="c-tier">{t("档")}</th>
              <th className="c-status">{t("状态")}</th>
              <th>{t("DOI / 标识")}</th>
              <th>{t("标题")}</th>
              {showSourceColumn ? <th className="c-source">{t("来源")}</th> : null}
              <th className="c-year">{t("年")}</th>
              <th className="c-ops">{t("操作")}</th>
            </tr>
          </thead>
          <tbody>
            <VirtualRows
              items={rows}
              scrollContainerRef={resultWrapRef}
              colSpan={showSourceColumn ? 9 : 8}
              rowHeight={36}
              expandedIndex={openRowPosition}
              expandedHeight={REVIEW_ROW_HEIGHT}
              renderRow={({ record, index }) => (
                <ResultRow
                  key={`row-${record.row_id ?? index}`}
                  record={record}
                  index={index}
                  isOpen={openIndex === index}
                  canPick={selectable(record)}
                  checked={isSelected(record, index)}
                  showSourceColumn={showSourceColumn}
                  review={openIndex === index ? reviewState : null}
                  actions={rowActions}
                  t={t}
                />
              )}
            />
          </tbody>
        </table>
        {rows.length === 0 ? (
          <EmptyState
            compact
            icon={<Filter size={15} />}
            title={t("无匹配条目")}
            hint={t("放宽筛选条件，或点「重置」回到全部条目")}
          />
        ) : null}
      </div>

      {/* V4.3-W34：会话态的分页续拉。表里只画了前 500 行，但选择集是
          「全部已确认」——所以「加载更多」只是为了看得全，不是为了选得全。 */}
      {sessionId && !showRejected && sessionLoaded < sessionTotal ? (
        <div className="cmd-bar session-more-bar">
          <span className="stat-inline">
            {t("已显示 {shown} / 共 {total} 条", {
              shown: sessionLoaded,
              total: sessionTotal,
            })}
          </span>
          <span className="spacer" />
          <button
            className="btn tiny"
            disabled={sessionBusy}
            onClick={() => void loadSessionPage(true)}
          >
            <ChevronDown size={12} /> {t("加载更多")}
          </button>
        </div>
      ) : null}

      {result.warnings.length ? (
        <p className="empty-note" title={result.warnings.join("\n")}>
          {result.warnings[0]}
        </p>
      ) : null}

      {/* 紧凑底栏：左边"选了多少"，右边三个动作。 */}
      <div className="cmd-bar result-foot">
        <span className="stat-inline">
          {t("已选")} <b>{selectedCount}</b>
        </span>
        <button className="cmd-trigger" onClick={selectAllConfirmed}>
          <CheckCheck size={13} /> {t("全选已确认")}
        </button>
        {note ? <span className="hint-inline ellip">{note}</span> : null}
        <span className="spacer" />
        <button
          className="btn tiny subtle"
          disabled={!selectedCount}
          onClick={() => void copyPickedDois()}
        >
          <Copy size={12} /> {t("复制 DOI 列表")}
        </button>
        <button
          className="btn tiny"
          disabled={adjudicateBusy || !adjudicatePool}
          title={adjudicatePool
            ? t("把这 {n} 条待核实引文写成裁决批次，并唤起侧栏 Agent（结论仍由服务端复核）", {
                n: adjudicatePool,
              })
            : t("没有待核实条目：全部已确认或未找到之外无需裁决")}
          onClick={() => void startAdjudication()}
        >
          <Bot size={12} />{" "}
          {adjudicateBusy
            ? t("正在写裁决批次…")
            : t("侧栏 Agent 裁决（{n} 条待核实）", { n: adjudicatePool })}
        </button>
        <button className="btn primary" disabled={!selectedCount} onClick={() => queue()}>
          <Download size={13} /> {t("送入下载队列 ({n})", { n: selectedCount })}
        </button>
      </div>

      {/* V4.3.1-W43B：目标文献库闸门。选完直接续跑，不用来回切页。 */}
      {libraryGate ? (
        <div className="library-gate" role="alert">
          <span className="badge warn">{t("先选目标文献库")}</span>
          <span>{t("这批文献要下到哪个库？选好之后直接送入下载队列。")}</span>
          <span className="spacer" />
          {libraries.map((library) => (
            <button
              key={library.id}
              className="btn tiny"
              onClick={() => {
                onTargetLibraryChange?.(library.id);
                setLibraryGate(false);
                queue(library.id);
              }}
            >
              {library.name}
            </button>
          ))}
          <button className="btn tiny subtle" onClick={() => setLibraryGate(false)}>
            {t("取消")}
          </button>
        </div>
      ) : null}
    </div>
  ) : (
    <div className="card">
      <div className="card-head">
        <span className="card-title">{t("解析结果")}</span>
      </div>
      {/* V4.1-W29：角落里那句孤零零的灰字换成居中的空状态。文案一字未改——
          i18n 契约与既有断言要求它原样存在——变的只是形态。 */}
      <EmptyState
        icon={<Search size={18} />}
        title={t("解析结果会显示在这里")}
        hint={t("粘贴 DOI、引文或拖入文件后，这里会列出解析出的每一条书目")}
      />
    </div>
  );

  return (
    <div className="page discover-page">
      <ModuleGrid
        ref={gridRef}
        page="discover"
        hideBar
        presets={presets}
        onPresetChange={setGridPreset}
        modules={[
          {
            id: "input",
            title: t("导入与解析"),
            minW: 4,
            minH: 1,
            /* V4.1-W29：解析完成后输入条折叠成 36px 摘要行。折叠态必须**自然高度**，
               否则 `grid-row: span 2` 会给它留 240px，摘要行下面挂着一大块死空白。 */
            autoHeight: true,
            node: (
              <div
                className={`card discover-input${dropping ? " is-hot" : ""}${
                  inputCollapsed && result ? " is-collapsed" : ""
                }`}
                onDragOver={(event) => {
                  event.preventDefault();
                  setDropping(true);
                }}
                onDragLeave={() => setDropping(false)}
                onDrop={(event) => {
                  event.preventDefault();
                  setDropping(false);
                  const dropped = Array.from(event.dataTransfer.files ?? []);
                  if (dropped.length) stageFiles(dropped);
                }}
              >
                {inputCollapsed && result ? inputSummary : inputExpanded}
              </div>
            ),
          },
          {
            id: "zotero",
            title: t("Zotero 缺 PDF 回流"),
            minW: 4,
            minH: 2,
            autoHeight: true,
            node: (
              <CollapsibleBar
                title={t("从 Zotero 扫描缺 PDF")}
                summary={
                  zoteroMissing
                    ? t("缺 PDF {n} · 无附件 {m} · 断链 {k}", {
                        n: zoteroMissing.total,
                        m: zoteroMissing.no_pdf_count,
                        k: zoteroMissing.broken_link_count,
                      })
                    : t("只读扫描 · 不写 zotero.sqlite、不改 prefs.js")
                }
                badge={zoteroPicked.size ? t("已选 {n} 条", { n: zoteroPicked.size }) : undefined}
                actions={(
                  <button
                    className="icon-btn mini help-dot"
                    title={t("查看 Zotero 联动说明")}
                    onClick={() => onOpenHelp("zotero-setup")}
                  >
                    <CircleHelp size={12} />
                  </button>
                )}
              >
                <div className="card">
                  <div className="card-head">
                    <span className="card-title">{t("扫描范围")}</span>
                    <span className="spacer" />
                    <span className="hint-inline">
                      {t("只读：不写 zotero.sqlite、不改 prefs.js")}
                    </span>
                  </div>

                  <div className="toolbar">
                    <select
                      className="input select"
                      value={zoteroCollection}
                      disabled={zoteroBusy}
                      title={t("只扫描这个分类")}
                      onChange={(event) => setZoteroCollection(event.target.value)}
                    >
                      <option value="">{t("全部分类")}</option>
                      {zoteroCollectionList.map((entry) => (
                        <option key={entry.key} value={entry.key}>
                          {entry.name}（{entry.item_count}）
                        </option>
                      ))}
                    </select>
                    <button
                      className="btn"
                      disabled={zoteroBusy}
                      title={t("只读扫描：Zotero 里有条目、但磁盘上没有可用 PDF 的文献")}
                      onClick={() => void scanZoteroMissing()}
                    >
                      <SearchCheck size={13} /> {t("扫描 Zotero 缺 PDF")}
                    </button>
                    <span className="spacer" />
                    {zoteroBusy ? (
                      <span className="hint-inline">{t("正在只读扫描 Zotero…")}</span>
                    ) : null}
                    {zoteroNotice ? <span className="hint-inline">{zoteroNotice}</span> : null}
                  </div>

                  {zoteroMissing && zoteroMissing.items.length ? (
                    <div className="table-wrap">
                      <table className="table">
                        <thead>
                          <tr>
                            <th className="c-check">
                              <input
                                type="checkbox"
                                checked={zoteroAllPicked}
                                title={t("全选 / 取消全选")}
                                onChange={pickAllZotero}
                              />
                            </th>
                            <th>{t("标题")}</th>
                            <th className="c-year">{t("年")}</th>
                            <th>DOI</th>
                            <th className="c-status">{t("原因")}</th>
                            <th className="c-ops">{t("操作")}</th>
                          </tr>
                        </thead>
                        <tbody>
                          {zoteroMissing.items.map((item: ZoteroMissingItem) => (
                            <tr key={item.item_key}>
                              <td className="c-check">
                                <input
                                  type="checkbox"
                                  checked={zoteroPicked.has(item.item_key)}
                                  onChange={() => toggleZoteroItem(item.item_key)}
                                />
                              </td>
                              <td className="ellip c-title" title={item.title}>
                                {item.title || t("（无标题）")}
                                <br />
                                <span className="hint-inline">
                                  {[item.authors.slice(0, 2).join(", "), item.year ?? ""]
                                    .filter(Boolean)
                                    .join(" · ") || t("（无作者）")}
                                  {item.venue ? ` · ${item.venue}` : ""}
                                </span>
                              </td>
                              <td className="c-year">{item.year ?? ""}</td>
                              <td className="mono ellip" title={item.doi ?? ""}>
                                {item.doi ?? "—"}
                              </td>
                              <td className="c-status">
                                <span
                                  className={item.missing_reason === "no_pdf" ? "badge warn"
                                    : "badge err"}
                                  title={item.broken_paths.join("\n") || undefined}
                                >
                                  {item.missing_reason === "no_pdf" ? t("无 PDF") : t("链接失效")}
                                </span>
                              </td>
                              <td className="c-ops">
                                <button
                                  className="btn tiny subtle"
                                  title={t("用 zotero://select 精确定位到这一条")}
                                  onClick={() => void openInZotero(item.select_uri)}
                                >
                                  <ExternalLink size={12} /> {t("在 Zotero 中打开")}
                                </button>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <EmptyState
                      compact
                      icon={<FolderOpen size={15} />}
                      title={
                        zoteroMissing
                          ? t("没有缺 PDF 的条目：这个范围里每条都有本地 PDF。")
                          : t("还没扫描。先选分类，再点「扫描 Zotero 缺 PDF」。")
                      }
                    />
                  )}

                  <div className="toolbar">
                    <span className="badge">{t("已选 {n} 条", { n: zoteroPicked.size })}</span>
                    {zoteroMissing?.truncated ? (
                      <span className="badge warn">
                        {t("已截断到 {n} 条", { n: zoteroMissing.limit })}
                      </span>
                    ) : null}
                    <span className="spacer" />
                    <select
                      className="input select"
                      value={targetLibrary}
                      disabled={zoteroBusy || !libraries.length}
                      title={t("目标库：导入到这个库的下载队列")}
                      onChange={(event) => setTargetLibrary(event.target.value)}
                    >
                      {libraries.length === 0 ? <option value="">{t("（无库）")}</option> : null}
                      {libraries.map((library) => (
                        <option key={library.id} value={library.id}>
                          {library.name}
                        </option>
                      ))}
                    </select>
                    <button
                      className="btn primary"
                      disabled={zoteroBusy || !zoteroPicked.size || !targetLibrary}
                      title={t("只导入元数据并入队：不下载、不写 SUCCESS")}
                      onClick={() => void importZoteroMissing()}
                    >
                      <Download size={13} /> {t("导入已选条目到下载队列")}
                    </button>
                    {zoteroImported ? (
                      <button className="btn" onClick={onOpenQueue}>
                        <Play size={12} /> {t("去下载队列（Stage 2/3）")}
                      </button>
                    ) : null}
                  </div>
                </div>
              </CollapsibleBar>
            ),
          },
          {
            /* V4.3.1-W45B：知网读取条拆成独立模块。
               以前它和 Zotero 条用裸 Fragment 拼在同一个 `id: "zotero"` 里——两条
               之间零间距、挤在一个格子里，用户也没法单独拖拽或隐藏。拆开之后各有
               自己的格子，布局编辑模式里能独立摆放。 */
            id: "cnki",
            title: t("知网页面读取"),
            minW: 4,
            minH: 2,
            autoHeight: true,
            /* V4.4-W37B：知网 CDP 读取条。与 Zotero 条同级、默认折叠、风格一致——
                它是**读取**用户已经打开的那一页，不是又一个爬虫入口。 */
            node: (
              <CollapsibleBar
                title={t("从浏览器知网页面读取（Chrome :9333）")}
                summary={cnkiNotice || t("只读你已经打开的那一页 · 不检索、不绕过人机验证")}
                badge={cnkiNeedHuman ? t("需人工") : undefined}
              >
                <div className="card">
                  <div className="card-head">
                    <span className="card-title">{t("读取范围")}</span>
                    <span className="spacer" />
                    <span className="hint-inline">
                      {t("只读当前标签页：登录与验证码仍由你在 Chrome 里完成")}
                    </span>
                  </div>
                  <div className="toolbar">
                    <span className="field-label">{t("页数")}</span>
                    <input
                      className="input number"
                      type="number"
                      min={1}
                      max={10}
                      value={cnkiPages}
                      onChange={(event) => setCnkiPages(
                        Math.min(10, Math.max(1, Number(event.target.value) || 1)),
                      )}
                    />
                    <span className="spacer" />
                    <button
                      className="btn primary"
                      disabled={cnkiBusy}
                      onClick={() => void captureCnki()}
                    >
                      <SearchCheck size={13} /> {cnkiBusy ? t("处理中…") : t("读取当前知网页")}
                    </button>
                  </div>
                  {cnkiNeedHuman ? (
                    <div className="cnki-pause">
                      <strong>
                        {t("需要人工处理：{reason}", {
                          reason: t(CNKI_PAUSE_LABEL[cnkiNeedHuman.reason] ?? "登录"),
                        })}
                      </strong>
                      <span className="hint-inline">
                        {cnkiNeedHuman.detail || t("请在校园网 Chrome 完成登录或验证后重试")}
                      </span>
                      <button className="btn tiny" onClick={() => void focusChrome()}>
                        <ExternalLink size={12} /> {t("切回 Chrome")}
                      </button>
                    </div>
                  ) : null}
                </div>
              </CollapsibleBar>
            ),
          },
          {
            id: "results",
            title: t("解析结果"),
            minW: 4,
            minH: 3,
            node: resultBody,
          },
        ]}
      />
    </div>
  );
}
