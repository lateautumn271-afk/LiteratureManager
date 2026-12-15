/**
 * Wave 50B-1：从 `AcquirePage.tsx` 拆出的纯展示常量与格式化小工具。
 *
 * 这里只有字面量与纯函数：没有 state、没有 effect，拆出来不会改变任何时序。
 */
import type { GridPreset } from "../../components/ModuleGrid";
import type { PipelineAttempt, Stage3ImportPayload } from "../../types";

export const COUNT_LABELS: Array<[string, string]> = [
  ["archived_new", "新归档"],
  ["short_circuited_existing", "本库复用"],
  ["short_circuited_copied", "跨库复用"],
  ["need_approval", "待审批"],
  ["failed", "失败"],
  ["remaining", "剩余"],
];

export const STATUS_TEXT: Record<string, string> = {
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
export const COUNT_TONE: Record<string, string> = {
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
export const ERROR_LABEL: Record<string, string> = {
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
export const CHANNEL_LABEL: Record<string, string> = {
  builtin_segmented: "内置分片",
  builtin_single: "内置单流",
};

export const EXTERNAL_CHANNEL_PREFIX = "external:";

/**
 * V4.4-W48B：字节 → MiB，保留 1 位小数。
 *
 * 配额默认 1024 MiB、缓存常常是几百 MiB 的零头：只给整数的话，"已用 0 / 配额 1024"
 * 会让用户以为按钮没生效，给一位小数才看得出清理确实腾出了空间。
 */
export function toMib(bytes: number): string {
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
export const CNKI_STEP_LABEL: Record<string, string> = {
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
export const CNKI_ITEM_LABEL: Record<string, string> = {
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
export function attemptChannel(attempt: PipelineAttempt, itemDetail?: string | null): string {
  const direct = String(attempt.channel ?? "").trim();
  if (direct) return direct;
  for (const raw of [attempt.detail ?? "", itemDetail ?? ""]) {
    const match = /channel=([^\s]+)/.exec(String(raw));
    if (match) return match[1];
  }
  return "";
}

/** 一次尝试算成功还是失败：`error_type` 为空即视为成功。 */
export function attemptTone(errorType: string | null | undefined): string {
  return errorType ? "warn" : "ok";
}

export const PRESETS: GridPreset[] = [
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

export function shortDoi(doi: string): string {
  return doi.length > 34 ? `${doi.slice(0, 32)}…` : doi;
}

/** 批量归档里除 SUCCESS / ALREADY_ARCHIVED 之外的都算「没进去」，必须让用户看见。 */
export const IMPORT_FAILURE_STATUSES = new Set([
  "ERROR",
  "NEED_REVIEW",
  "INVALID_PDF",
  "SINGLE_PAGE_PREVIEW",
  "AMBIGUOUS",
  "UNMATCHED",
  "NEED_APPROVAL",
]);

export function failureRows(payload: Stage3ImportPayload) {
  return (payload.items ?? []).filter((item) => IMPORT_FAILURE_STATUSES.has(item.status));
}

export type T = (key: string, vars?: Record<string, string | number>) => string;

export function failureCodes(
  rows: Array<{ error_code?: string | null; status: string }>,
  t: T,
): string {
  const codes = Array.from(
    new Set(rows.map((row) => row.error_code || row.status).filter(Boolean)),
  );
  return codes.slice(0, 3).join(t("、")) + (codes.length > 3 ? t(" 等") : "");
}
