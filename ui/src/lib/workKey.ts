/**
 * V4.4 Wave 35B：中文文献的**标识与入队判定**。
 *
 * 为什么单独一个文件：Wave 35A 之后「能不能进队列」不再等于「有没有 DOI」，而是
 * 后端 `BibRecord.is_queueable` 的四条路；前端如果还按 `Boolean(record.doi)` 判，
 * 无 DOI 的中文文献就会在三个地方同时消失——勾选框是灰的、标识列是一个 `—`、
 * 待下载队列预览里整行不见。这一份是**唯一**的口径，四个页面共用。
 *
 * 这里只有纯函数：不发请求、不读 DOM、不碰用户数据。
 */
import type { BibRecordDict } from "../types";

/** 与 `useT()` 的返回同形；非组件代码传进来即可，纯函数本身不依赖 React。 */
export type TranslateFn = (key: string, vars?: Record<string, string | number>) => string;

/** 与后端 `dofe.is_doi` 同形状：看不懂的就别当 DOI 复制出去。 */
const DOI_SHAPE = /^10\.\d{4,9}\/\S{1,255}$/;

/** `https://doi.org/10.x/y`、`doi:10.x/y` → `10.x/y`。 */
export function stripDoiPrefix(raw: string | null | undefined): string {
  return String(raw ?? "")
    .trim()
    .replace(/^https?:\/\/(?:dx\.)?doi\.org\//i, "")
    .replace(/^doi:\s*/i, "")
    .trim();
}

/** 是不是一个真 DOI（`10.xxxx/…`）。`cnki:` / `fp:` 这类平台键一律为假。 */
export function isRealDoi(value: string | null | undefined): boolean {
  return DOI_SHAPE.test(stripDoiPrefix(value));
}

/** 平台键前缀 → 展示名。顺序即优先级：有 CNKI 就不显示万方。 */
const PLATFORM_ORDER = ["cnki", "wanfang", "cqvip", "ncpssd", "pubscholar", "cstr"] as const;

const PLATFORM_LABEL: Record<string, string> = {
  cnki: "CNKI",
  wanfang: "万方",
  cqvip: "维普",
  ncpssd: "NCPSSD",
  pubscholar: "PubScholar",
  cstr: "CSTR",
};

export interface IdentifierBadge {
  /** 紧凑标签：`CNKI` / `万方` / `指纹`…… */
  label: string;
  /** 完整键或来源链接，交给 `title` 做 tooltip。 */
  title: string;
}

/** 书目核心三件套：题名 + 作者 + 年份。无 DOI 的中文文献靠它才认得回来。 */
export function hasBibliographicCore(record: BibRecordDict | null | undefined): boolean {
  if (!record) return false;
  const hasAuthor = Boolean(record.first_author_family) || (record.authors?.length ?? 0) > 0;
  return Boolean(record.title && hasAuthor && record.year);
}

/**
 * 能不能进 Stage-2 队列——与后端 `BibRecord.is_queueable` 同口径。
 *
 * 已确认 **且** 满足以下任一条：有 DOI / 有平台标识 / 题名+作者+年份齐全 /
 * 有 `work_key` 且有题名。刻意不接受「只有题名」：那既查不到也认不回，放进队列
 * 只会变成一条「下载失败」。
 */
export function isQueueableRecord(record: BibRecordDict | null | undefined): boolean {
  if (!record || record.confirmation_status !== "confirmed") return false;
  if (String(record.doi ?? "").trim()) return true;
  if (Object.keys(record.external_ids ?? {}).length > 0) return true;
  if (hasBibliographicCore(record)) return true;
  return Boolean(record.work_key && record.title);
}

/**
 * 标识列的紧凑徽章：**只在没有真 DOI 时**返回，`null` 表示调用方原样显示 DOI
 * （或确实什么都没有）。
 */
export function recordIdentifierBadge(
  record: BibRecordDict | null | undefined,
  translate?: TranslateFn,
): IdentifierBadge | null {
  if (!record || String(record.doi ?? "").trim()) return null;
  const say: TranslateFn = translate ?? ((key) => key);
  const ids = record.external_ids ?? {};
  for (const name of PLATFORM_ORDER) {
    const value = ids[name];
    if (value) {
      return {
        label: say(PLATFORM_LABEL[name]),
        title: record.work_key || record.source_url || `${name}:${value}`,
      };
    }
  }
  const fromKey = identifierBadge(String(record.work_key ?? ""), say);
  if (fromKey) return fromKey;
  if (record.source_url) return { label: say("来源"), title: record.source_url };
  return null;
}

/**
 * Stage-2 / Stage-3 的 `doi` 位上可能是 `cnki:…` / `fp:…`：真 DOI 返回 `null`
 * （原样显示），平台键返回一个紧凑徽章，完整键进 tooltip。
 */
export function identifierBadge(
  value: string | null | undefined,
  translate?: TranslateFn,
): IdentifierBadge | null {
  const text = String(value ?? "").trim();
  if (!text || isRealDoi(text)) return null;
  const match = /^([A-Za-z_]+):(.*)$/.exec(text);
  if (!match) return null;
  const prefix = match[1].toLowerCase();
  if (prefix === "doi") return null;
  const say: TranslateFn = translate ?? ((key) => key);
  if (prefix === "fp") return { label: say("指纹"), title: text };
  const known = PLATFORM_LABEL[prefix];
  return { label: known ? say(known) : match[1].toUpperCase(), title: text };
}

/** 学位论文的紧凑标签：优先用后端给的学位（`硕士` / `博士`），否则退回通称。 */
export function recordDegreeLabel(
  record: BibRecordDict | null | undefined,
  translate?: TranslateFn,
): string | null {
  if (!record) return null;
  if (String(record.doc_type ?? "").trim().toUpperCase() !== "THESIS") return null;
  const say: TranslateFn = translate ?? ((key) => key);
  const degree = String(record.degree ?? "").trim();
  return degree || say("学位论文");
}

/* -------------------------------------------------------- V4.4-W37B ---- */

/** 文本里有没有中日韩统一表意文字（判断"这是不是一条中文文献"的最省事口径）。 */
export function hasCjk(text: string | null | undefined): boolean {
  return /[\u3400-\u9fff]/.test(String(text ?? ""));
}

/**
 * Stage-3 待补齐条目是不是知网 CDP 候选。
 *
 * 四条路任一成立即可：出版商提示是 `cnki` / 身份键是 `cnki:…` / 错误码是
 * `CAJ_ONLY`（后端只在知网条目上写它）/ 题名是中文。中文题名这条是兜底：
 * 出版商提示缺失时，宁可多问一句，也不要把中文条目漏在确定性通道之外。
 */
export function isCnkiCandidateItem(item: {
  publisher_hint?: string | null;
  work_key?: string | null;
  error_code?: string | null;
  title?: string | null;
  external_ids?: Record<string, string> | null;
} | null | undefined): boolean {
  if (!item) return false;
  if (String(item.publisher_hint ?? "").trim().toLowerCase() === "cnki") return true;
  if (String(item.work_key ?? "").trim().toLowerCase().startsWith("cnki:")) return true;
  if (String(item.error_code ?? "").trim().toUpperCase() === "CAJ_ONLY") return true;
  if (item.external_ids && Object.keys(item.external_ids).some((key) => key.toLowerCase() === "cnki")) {
    return true;
  }
  return hasCjk(item.title);
}

/** `pause_reason` → 人话。界面上不许把 "rate_limit" 直接甩给用户。 */
export const CNKI_PAUSE_LABEL: Record<string, string> = {
  captcha: "人机验证",
  login: "登录",
  rate_limit: "频次限制",
  paywall_no_access: "无访问权限",
};
