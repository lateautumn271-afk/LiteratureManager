/**
 * Wave 50B-1：从 `LibraryPage.tsx` 拆出的纯展示常量、类型与格式化小工具。
 *
 * 这里只有字面量与纯函数：没有 state、没有 effect，拆出来不会改变任何时序。
 */
import { ApiError } from "../../api";
import type { GridPreset } from "../../components/ModuleGrid";
import type { LibraryWork } from "../../types";

export type T = (
  key: string,
  vars?: Record<string, string | number | undefined | null>,
) => string;

export const MAX_BATCH_FILES = 2000;

/** 「已入库」多选快照：跨页、跨搜索都要留得住的东西。 */
export interface SelectedWork {
  work_id: number;
  doi: string | null;
  title: string | null;
  /** 本地 PDF 的绝对路径；这篇文献没有任何文件时为 null。 */
  abs_path: string | null;
  /**
   * V4.3.1-W43B：跨库迁移要用的 `work_key`。
   *
   * 服务端的 `get_work_by_key` 认 DOI，也认 `fp:`/`cnki:` 这类带命名空间的标识；
   * 所以这里优先用真 DOI，没有就退回指纹——否则中文文献永远迁不动。
   */
  work_key?: string;
}

/** 「目录浏览」多选快照：一个 PDF 文件。 */
export interface SelectedPdf {
  rel_path: string;
  name: string;
  abs_path: string;
}

export const KIND_LABEL: Record<string, string> = { dedup: "去重", organize: "整理" };

/**
 * V3.2-W15：中文文献的外部标识。键与 `works.external_ids_json` 一一对应——
 * 这些编号是**数据**，不进字典；只有平台的显示名走 `t()`（万方 / 维普 是
 * 中文品牌名，英文界面下要换写法）。顺序固定，免得同一篇文献在不同的刷新
 * 里徽章位置乱跳。
 */
export const EXTERNAL_ID_LABELS: Record<string, string> = {
  cstr: "CSTR",
  cnki_id: "CNKI",
  wanfang_id: "万方",
  vip_id: "维普",
  arxiv: "arXiv",
  pmid: "PMID",
};

export const EXTERNAL_ID_ORDER = ["cstr", "cnki_id", "wanfang_id", "vip_id", "arxiv", "pmid"];

/** Only the ids that carry a value, in the canonical order, unknowns last. */
export function externalIdEntries(work: LibraryWork): Array<[string, string]> {
  const ids = work.external_ids ?? {};
  const known = EXTERNAL_ID_ORDER.filter((key) => String(ids[key] ?? "").trim() !== "");
  const extra = Object.keys(ids)
    .filter((key) => !EXTERNAL_ID_ORDER.includes(key))
    .sort();
  return [...known, ...extra].map((key) => [key, String(ids[key]).trim()] as [string, string]);
}

export const LANGUAGE_LABEL: Record<string, string> = { zh: "中文", en: "英文" };

/**
 * V3.1-W9：锁冲突的原文（``stage-2 batch is running``）是写给日志看的。
 * 一次入库扫描 + 页面浏览同时发生时，用户该看到的是"正在扫描，稍等"，
 * 而不是一句英文断言；其它错误原样透出，免得把真正的失败也糊掉。
 */
export function friendlyError(
  caught: unknown,
  t: (key: string, vars?: Record<string, string | number>) => string,
): string {
  const code = caught instanceof ApiError ? caught.code : "";
  const detail = caught instanceof Error ? caught.message : String(caught);
  const text = `${code} ${detail}`.toLowerCase();
  if (code === "E_ADOPT_BUSY" || text.includes("adoption scan is running")) {
    return t("入库扫描正在进行，稍等一下再试");
  }
  if (text.includes("stage-2 batch is running")) {
    return t("下载批次正在运行，稍等一下再试");
  }
  if (code === "E_DB_LOCKED") {
    return t("数据库正被其它任务占用，稍等一下再试");
  }
  // V3.4-W20：取消登记在扫描/整理期间会被拒；这不是"库有问题"，是"等一会儿"。
  if (code === "E_DB_BUSY" || text.includes("a scan or plan is running")) {
    return t("入库扫描或整理任务正在运行，稍等一下再试");
  }
  return detail || t("操作失败");
}

/** Rows per page. 6,316 works at 300/page was still a 300-row DOM and a slow
 *  first paint; 100 keeps a page under 10 ms and the pager does the rest. */
export const PAGE_SIZE = 100;

export const PRESETS: GridPreset[] = [
  {
    id: "balanced",
    label: "均衡",
    hint: "左列表撑满 · 右详情+维护",
    sizes: {
      toolbar: { w: 12, h: 1 },
      list: { w: 8, h: 3 },
      detail: { w: 4, h: 2 },
      maintenance: { w: 4, h: 1 },
      directory: { w: 12, h: 4 },
    },
  },
  {
    id: "list",
    label: "列表优先",
    hint: "宽表 + 下方并排",
    sizes: {
      toolbar: { w: 12, h: 1 },
      list: { w: 12, h: 4 },
      detail: { w: 6, h: 2 },
      maintenance: { w: 6, h: 2 },
      directory: { w: 12, h: 5 },
    },
  },
  {
    id: "detail",
    label: "详情优先",
    hint: "左列表 7 · 右详情/维护 5",
    sizes: {
      toolbar: { w: 12, h: 1 },
      list: { w: 7, h: 4 },
      detail: { w: 5, h: 3 },
      maintenance: { w: 5, h: 2 },
      directory: { w: 12, h: 3 },
    },
  },
];

export function sha12(value: string): string {
  return value.slice(0, 12);
}

/** 入库阶段码 → 中文。``walk`` 是 Wave 12 新增的清点阶段，裸码看不出含义。 */
export const ADOPT_PHASE_LABEL: Record<string, string> = {
  walk: "清点文件",
  A: "扫描正文",
  B1: "补齐书目",
  B2: "反查 DOI",
};

export function adoptPhaseLabel(
  phase: string,
  t: (key: string, vars?: Record<string, string | number>) => string,
): string {
  return t(ADOPT_PHASE_LABEL[phase] ?? phase);
}

export function dirname(relPath: string): string {
  const index = relPath.lastIndexOf("/");
  return index < 0 ? "" : relPath.slice(0, index);
}

/**
 * V3.3-W19：「OpenAlex 额度已限流」徽章的 tooltip。
 *
 * 补全阶段被 429 挡下来时，界面最不该做的是安静地把数字变小。徽章说清"换源
 * 了"，tooltip 再把每个源各自命中多少摊开——这样"补得少"与"源没数据"能分开看。
 */
export function openAlexSourceHint(
  sources: Record<string, number> | undefined,
  t: (key: string, vars?: Record<string, string | number>) => string,
): string {
  const headline = t("OpenAlex 额度已限流，已自动切换免费源（Crossref / Europe PMC / DataCite）接力完成");
  const entries = Object.entries(sources ?? {}).filter(([, count]) => count);
  if (!entries.length) return headline;
  return `${headline} · ${entries.map(([name, count]) => `${name} ${count}`).join(" · ")}`;
}

export function humanSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1048576) return `${Math.round(bytes / 1024)} KB`;
  if (bytes < 1073741824) return `${(bytes / 1048576).toFixed(1)} MB`;
  return `${(bytes / 1073741824).toFixed(2)} GB`;
}
