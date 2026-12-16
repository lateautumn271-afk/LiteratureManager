/**
 * Wave 50B-2：从 `DiscoverPage.tsx` 拆出的类型、常量与纯工具函数。
 *
 * 这里只有字面量、类型与纯函数：没有 state、没有 effect、没有 JSX，拆出来不会
 * 改变任何时序。`ResultRow.tsx` / `DiscoverInputPanel.tsx` / `ZoteroImportBar.tsx`
 * 与各个 `useDiscover*.ts` 都从这里取同一份口径——"一行到底勾没勾"、"一个文件
 * 算不算 DOI 形状"这类判断全页只有一处实现。
 */
import type { GridPreset } from "../../components/ModuleGrid";
import type { BibRecordDict, LookupPayload } from "../../types";
import { isQueueableRecord } from "../../lib/workKey";

/** 翻译函数：键就是中文原句，`vars` 是具名占位符。 */
export type T = (key: string, vars?: Record<string, string | number>) => string;

export type Status = "confirmed" | "review" | "not_found";

export const STATUS_LABEL: Record<Status, string> = {
  confirmed: "已确认",
  review: "待核实",
  not_found: "未找到",
};

export const STATUS_CLASS: Record<Status, string> = {
  confirmed: "badge ok",
  review: "badge warn",
  not_found: "badge",
};

/** 芯片顺序固定：DIRECT（引文自带）→ A（自动）→ B（人工/模型）→ C（未定）。 */
export const TIER_ORDER: ReadonlyArray<string> = ["DIRECT", "A", "B", "C"];

/** 与后端 `MAX_BATCH_FILES` 同一个上限：超出的部分在前端就挡掉，不发请求。
 *  V4.3-W34：后端 Wave 33A 已把上限提到 2000，前端跟着提——旧的前端 50 篇墙
 *  比后端更早把用户挡住，用户看到的是"最多 50 个文件"而不是后端真正的能力。 */
export const MAX_STAGE_FILES = 2000;

/**
 * V4.4-W35B：前端认的文件后缀，**与后端 `DISCOVER_SUFFIXES` 逐项一致**。
 *
 * `.ris` / `.enw` 是中文题录（CNKI / 万方 / 维普导出）的常见格式，Wave 35A 后端
 * 已经能解析；前端此前只放行 `.pdf/.txt/.json`，用户选不到、拖进来也被静默忽略。
 */
export const DISCOVER_SUFFIXES = [".pdf", ".txt", ".json", ".ris", ".enw"] as const;
export const DISCOVER_ACCEPT = DISCOVER_SUFFIXES.join(",");

export function hasDiscoverSuffix(name: string): boolean {
  const lower = String(name ?? "").trim().toLowerCase();
  return DISCOVER_SUFFIXES.some((suffix) => lower.endsWith(suffix));
}

/** 任务落地状态：SSE 收到其中之一就立刻收尾并断开流。 */
export const TERMINAL_STATES = new Set(["done", "cancelled", "error"]);

/** 展开的核验抽屉占的额外高度（px）：虚拟滚动按它做高度补偿。
 *  取值只影响滚动条长度与滚到展开行时的定位精度，不影响布局本身。 */
export const REVIEW_ROW_HEIGHT = 320;

/** V4.3-W34：会话分页的每页条数。服务端上限是 1000，500 是首屏与响应体之间的折中。 */
export const SESSION_PAGE_SIZE = 500;

/** V4.3-W34：「Agent 已拒」在服务端要查两个 verdict，各取一页（服务端上限）。 */
export const SESSION_REJECTED_PAGE = 1000;

export const PRESETS: GridPreset[] = [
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
export function cleanPath(raw: string): string {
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

export function looksLikePath(text: string): boolean {
  const value = cleanPath(text);
  return /^[A-Za-z]:[\\/]/.test(value) || value.startsWith("\\\\") || value.startsWith("/");
}

/** 「https://doi.org/10.x/y」「doi:10.x/y」→「10.x/y」；核对面板的输入框只收裸 DOI。 */
export function stripDoiPrefix(raw: string): string {
  return String(raw ?? "")
    .trim()
    .replace(/^https?:\/\/(?:dx\.)?doi\.org\//i, "")
    .replace(/^doi:\s*/i, "")
    .trim();
}

/** 与后端 `dofe.is_doi` 同形状：看不懂的就别送去联网查询。 */
export const DOI_SHAPE = /^10\.\d{4,9}\/\S{1,255}$/;

export function isDoiLike(raw: string): boolean {
  return DOI_SHAPE.test(stripDoiPrefix(raw));
}

/** 默认勾选＝后端已经确认过**且能进队列**的条目；待核实的必须人工过手。
 *  V4.4-W35B：口径从「已确认且带 DOI」放宽到 `isQueueableRecord`——无 DOI 的
 *  中文文献只要题名 + 作者 + 年份齐全（或带平台标识），默认就勾上。 */
export function defaultSelection(rows: BibRecordDict[]): Set<number> {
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
export function isUnadjudicated(record: BibRecordDict): boolean {
  return record.confirmation_status !== "confirmed" && !record.adjudication_verdict;
}

/** 已经有结论、但结论不是"确认"的行（被拒 / 被拦）：可以随时回看理由。 */
export function isAdjudicatedRejected(record: BibRecordDict): boolean {
  return record.adjudication_verdict === "rejected" || record.adjudication_verdict === "blocked";
}

/** 路径的显示名：`…\Papers\ref.pdf` → `ref.pdf`（两种分隔符都认）。 */
export function baseName(path: string): string {
  const normalized = cleanPath(path).replace(/[\\/]+$/, "");
  const cut = Math.max(normalized.lastIndexOf("/"), normalized.lastIndexOf("\\"));
  return cut === -1 ? normalized : normalized.slice(cut + 1) || normalized;
}

/** 同一个文件被拖两次不该变成两份上传：按名字+大小+修改时间认身份。 */
export function fileKey(file: File): string {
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
export function toQueueRecord(record: BibRecordDict): BibRecordDict {
  const { row_id: _rowId, sources: _sources, source_count: _count,
    candidates: _candidates, script_note: _note, search_info: _searchInfo,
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
export function toPreviewRecord(record: BibRecordDict): BibRecordDict {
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
export interface RowActions {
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

export interface RowReviewState {
  draftDoi: string;
  lookupBusy: boolean;
  lookup: LookupPayload | null;
  note: string;
}

export interface ResultRowProps {
  record: BibRecordDict;
  index: number;
  isOpen: boolean;
  canPick: boolean;
  checked: boolean;
  showSourceColumn: boolean;
  /** 只有展开的那一行才传：其余行拿到 `null`，`memo` 才能挡住重渲染。 */
  review: RowReviewState | null;
  actions: RowActions;
  t: T;
}
