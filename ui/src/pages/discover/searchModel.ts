/**
 * V4.5 Wave 55：一框式文献全景检索的纯模型（无 state / 无 effect）。
 *
 * 表单类型、目标篇数档位、七家内置网页 AI 兜底站点、纯函数 `buildSearchParams`
 * 与结果微标共享的立场短标签都收在这里，让 `useDiscoverSearch` / 面板 / 结果行
 * 取同一份口径；`useDiscoverSearch.ts` 因此能压在 450 行红线内。
 */
import type { SearchParamsDict, WebAiPreset } from "../../types";
import type { T } from "./constants";

export type EngineMode = "quick" | "ai";
export type SearchYearPreset = "any" | "3" | "5" | "10" | "custom";
export type SearchQualityTier = "loose" | "standard" | "strict";
export type SearchLanguage = "bilingual" | "en" | "zh";
export type SearchWorkTypes = "research_review" | "all";
export type SearchAiStatus =
  | "idle" | "sending" | "waiting" | "generating" | "verifying"
  | "need_human" | "captcha_required" | "imported" | "error";

export interface SearchFormState {
  query: string;
  yearPreset: SearchYearPreset;
  yearFrom: string;
  yearTo: string;
  language: SearchLanguage;
  qualityTier: SearchQualityTier;
  workTypes: SearchWorkTypes;
  targetCount: number;
  author: string;
  journal: string;
}

export const QUICK_TARGET_OPTIONS = [20, 40, 80, 120] as const;
export const AI_TARGET_OPTIONS = [15, 30, 50] as const;
export const WATCH_POLL_MS = 1500;
export const AI_BUSY_STATUSES: readonly SearchAiStatus[] = [
  "sending", "waiting", "generating", "verifying",
];

/** 立场短标签（结果行 2 字微标；`t()` 的键逐字在 `en.ts` 里）。 */
export const STANCE_SHORT: Record<string, string> = {
  seminal: "奠基", review: "综述", support: "正方", oppose: "反方", recent: "前沿",
};
/** 全景概览条里的芯片长标签（`recent` 用「近期突破」）。 */
export const STANCE_CHIP: Record<string, string> = {
  seminal: "奠基", review: "综述", support: "正方", oppose: "反方", recent: "近期突破",
};
export const STANCE_ORDER: readonly string[] = [
  "seminal", "review", "support", "oppose", "recent",
];

/** 预设接口读不到时的兜底元信息（与后端 `BUILTIN_WEB_AI_PRESETS` 同口径）。 */
const FALLBACK_SITE_META: Record<string, Partial<WebAiPreset>> = {
  chatgpt: { temp_url: "https://chatgpt.com/?temporary-chat=true", temp_mode: "url_temp" },
  claude: { temp_url: "https://claude.ai/new?incognito", temp_mode: "url_temp" },
  gemini: { temp_mode: "click_temp" },
  perplexity: { temp_mode: "reuse_tab", no_login_hint: true },
  metaso: { temp_mode: "reuse_tab", no_login_hint: true },
};

/** 七家内置网页 AI 站点：预设接口读不到时兜底，表单下拉永远有选项。 */
export const FALLBACK_SITES: WebAiPreset[] = [
  ["deepseek", "DeepSeek", "https://chat.deepseek.com/"],
  ["kimi", "Kimi", "https://www.kimi.com/"],
  ["chatgpt", "ChatGPT", "https://chatgpt.com/"],
  ["claude", "Claude", "https://claude.ai/"],
  ["gemini", "Gemini", "https://gemini.google.com/"],
  ["perplexity", "Perplexity", "https://www.perplexity.ai/"],
  ["metaso", "秘塔搜索", "https://metaso.cn/"],
].map(([id, name, url]) => ({
  id, name, url, builtin: true, temp_mode: "reuse_tab", ...(FALLBACK_SITE_META[id] ?? {}),
}));

export function defaultTargetCount(mode: EngineMode): number {
  return mode === "ai" ? 30 : 40;
}

export function defaultSearchForm(): SearchFormState {
  return {
    query: "", yearPreset: "any", yearFrom: "", yearTo: "",
    language: "bilingual", qualityTier: "standard", workTypes: "research_review",
    targetCount: 40, author: "", journal: "",
  };
}

/** 条件弹层里的下拉选项（中文标签作为 `t()` 的键，逐字在 `en.ts` 里）。 */
export const YEAR_PRESET_OPTIONS: ReadonlyArray<readonly [SearchYearPreset, string]> = [
  ["any", "不限"], ["3", "近 3 年"], ["5", "近 5 年"], ["10", "近 10 年"], ["custom", "自定义"],
];
export const LANGUAGE_OPTIONS: ReadonlyArray<readonly [SearchLanguage, string]> = [
  ["bilingual", "中英双语"], ["en", "仅英文"], ["zh", "仅中文"],
];
export const QUALITY_OPTIONS: ReadonlyArray<readonly [SearchQualityTier, string]> = [
  ["loose", "宽松"], ["standard", "标准精选"], ["strict", "严选高影响"],
];
export const WORK_TYPE_OPTIONS: ReadonlyArray<readonly [SearchWorkTypes, string]> = [
  ["research_review", "期刊与综述"], ["all", "不限"],
];
export const QUALITY_TIER_LABEL: Record<string, string> = {
  loose: "宽松", standard: "标准精选", strict: "严选高影响",
};

/** 已选条件极简摘要行（仅非默认时非空）。 */
export function summarizeConditions(
  form: SearchFormState, mode: EngineMode, t: T,
): string {
  const parts: string[] = [];
  if (form.yearPreset === "custom") {
    const from = form.yearFrom.trim();
    const to = form.yearTo.trim();
    if (from || to) {
      parts.push(t("年份 {from} 至 {to}", { from: from || "…", to: to || "…" }));
    }
  } else if (form.yearPreset !== "any") {
    parts.push(t("近 {n} 年", { n: form.yearPreset }));
  }
  if (form.language !== "bilingual") {
    parts.push(form.language === "en" ? t("仅英文") : t("仅中文"));
  }
  if (form.qualityTier !== "standard") {
    parts.push(t(QUALITY_TIER_LABEL[form.qualityTier] ?? "标准精选"));
  }
  if (form.workTypes !== "research_review") parts.push(t("不限文献类型"));
  if (form.targetCount !== defaultTargetCount(mode)) {
    parts.push(t("目标 {n} 篇", { n: form.targetCount }));
  }
  if (form.author.trim()) parts.push(t("作者：{q}", { q: form.author.trim() }));
  if (form.journal.trim()) parts.push(t("期刊：{q}", { q: form.journal.trim() }));
  return parts.length ? t("条件：{list}", { list: parts.join(" · ") }) : "";
}

export function isAiBusyStatus(status: string): boolean {
  return (AI_BUSY_STATUSES as readonly string[]).includes(status);
}

/** 表单 + 引擎模式 → 后端 `SearchParamsDict`（纯函数，测试可直接断言）。 */
export function buildSearchParams(
  form: SearchFormState, mode: EngineMode, now = new Date().getFullYear(),
): SearchParamsDict {
  let yearFrom: number | null = null;
  let yearTo: number | null = null;
  if (form.yearPreset === "custom") {
    const from = Number.parseInt(form.yearFrom, 10);
    const to = Number.parseInt(form.yearTo, 10);
    yearFrom = Number.isFinite(from) ? from : null;
    yearTo = Number.isFinite(to) ? to : null;
  } else if (form.yearPreset !== "any") {
    yearFrom = now - (Number(form.yearPreset) - 1);
  }
  return {
    query: form.query.trim(),
    mode: mode === "ai" ? "ai" : "quick",
    year_from: yearFrom,
    year_to: yearTo,
    work_types: form.workTypes,
    language: form.language,
    quality_tier: form.qualityTier,
    target_count: form.targetCount,
    author: form.author.trim(),
    journal: form.journal.trim(),
  };
}
