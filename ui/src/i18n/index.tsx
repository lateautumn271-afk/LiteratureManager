/**
 * 零依赖双语运行时（V3.0 Wave 4）。
 *
 * 设计取舍：**中文原文就是键**。`t("已确认")` 在中文下原样返回，在英文下查
 * `EN` 表。这样界面代码不必先起一套 key 命名，也不会出现"改了文案忘了改键"。
 *
 * 约定：
 *  - `{name}` 为插值占位符：`t("已复制 {n} 条 DOI", { n: 3 })`；
 *  - 论文标题/作者、自定义插件源名、后端异常详情属于**数据**，不经 `t()`；
 *  - 找不到英文时回退中文原文，绝不显示空白或键名。
 */
import {
  createContext,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { EN } from "./en";

export type UiLanguage = "auto" | "zh-CN" | "en";
export type ResolvedLanguage = "zh-CN" | "en";

export const UI_LANGUAGES: UiLanguage[] = ["auto", "zh-CN", "en"];

/** `auto` 按浏览器/系统语言解析：`zh*` 一律当简体中文，其余按英文。 */
export function resolveLanguage(pref: UiLanguage | string | undefined): ResolvedLanguage {
  const value = String(pref ?? "auto").trim();
  if (value === "zh-CN") return "zh-CN";
  if (value === "en") return "en";
  const nav = typeof navigator === "undefined" ? "" : navigator.language || "";
  return nav.toLowerCase().startsWith("zh") ? "zh-CN" : "en";
}

type Vars = Record<string, string | number | undefined | null>;

function interpolate(text: string, vars?: Vars): string {
  if (!vars) return text;
  return text.replace(/\{(\w+)\}/g, (whole, name: string) => {
    const value = vars[name];
    return value === undefined || value === null ? whole : String(value);
  });
}

const EMPTY_EN: Record<string, string> = EN;

export function translate(lang: ResolvedLanguage, key: string, vars?: Vars): string {
  const text = lang === "en" ? EMPTY_EN[key] ?? key : key;
  return interpolate(text, vars);
}

/* ------------------------------------------------------------ 内置源元数据 ---- */

export interface SourceMeta {
  name: string;
  description: string;
}

const SOURCE_META_ZH: Record<string, SourceMeta> = {
  scihub: { name: "Sci-Hub（L2 兜底，默认关闭）", description: "由 enable_shadow_library_fallback 开关控制，默认关闭；开启前强制风险告知，且 L1 全流程跑完、失败原因记录齐全后才轮到它。" },
  openalex_content: { name: "OpenAlex 全文", description: "通过 OpenAlex 的全文索引拿到合法开放获取 PDF 直链。" },
  europepmc: { name: "Europe PMC", description: "生命科学开放获取库，PMC 全文的稳定镜像。" },
  unpaywall: { name: "Unpaywall", description: "跨出版商开放获取定位器；填 UNPAYWALL_EMAIL 后覆盖最广。" },
  openaire: { name: "OpenAIRE", description: "欧盟科研资助产出的聚合索引，覆盖机构仓储与预印本。" },
  openalex: { name: "OpenAlex 元数据", description: "书目元数据与 OA 位置信息，用于补全标题、作者与年份。" },
  semantic_scholar: { name: "Semantic Scholar", description: "语义学术索引，补充 OA PDF 位置。" },
  core: { name: "CORE", description: "全球机构仓储聚合库，覆盖面广、下载稳定。" },
  bhl: { name: "Biodiversity Heritage Library", description: "生物多样性历史文献库，老文献扫描件的合法来源。" },
  internet_archive: { name: "Internet Archive", description: "互联网档案馆，历史与绝版文献的公开扫描件。" },
  wiley_tdm: { name: "Wiley TDM", description: "Wiley 官方文本挖掘接口，需机构 Token。" },
  elsevier_tdm: { name: "Elsevier TDM", description: "Elsevier 官方接口，个人 Key 只给单页预览，机构需 INSTTOKEN。" },
  campus_direct: { name: "校园网直连（Springer / Nature）", description: "仅按 DOI 前缀构造订阅直链；未订阅时返回 HTML 页面，由下载器识别。" },
};

const SOURCE_META_EN: Record<string, SourceMeta> = {
  scihub: { name: "Sci-Hub (L2 fallback, off by default)", description: "Gated by the enable_shadow_library_fallback switch (off by default); a risk notice is mandatory before enabling, and it is only reached after the whole L1 flow fails and every failure reason is recorded." },
  openalex_content: { name: "OpenAlex full text", description: "Legal open-access PDF links from the OpenAlex full-text index." },
  europepmc: { name: "Europe PMC", description: "Life-science open-access library; a stable mirror of PMC full text." },
  unpaywall: { name: "Unpaywall", description: "Cross-publisher open-access locator; widest coverage once UNPAYWALL_EMAIL is set." },
  openaire: { name: "OpenAIRE", description: "EU-funded research aggregator covering repositories and preprints." },
  openalex: { name: "OpenAlex metadata", description: "Bibliographic metadata and OA locations for titles, authors and years." },
  semantic_scholar: { name: "Semantic Scholar", description: "Semantic scholarly index used to add OA PDF locations." },
  core: { name: "CORE", description: "Global repository aggregator with broad, reliable coverage." },
  bhl: { name: "Biodiversity Heritage Library", description: "Legal scans of historical biodiversity literature." },
  internet_archive: { name: "Internet Archive", description: "Public-domain and out-of-print scans from the Internet Archive." },
  wiley_tdm: { name: "Wiley TDM", description: "Wiley's official text-mining API; needs an institutional token." },
  elsevier_tdm: { name: "Elsevier TDM", description: "Elsevier's official API; a personal key returns single-page previews, institutions need INSTTOKEN." },
  campus_direct: { name: "Campus direct (Springer / Nature)", description: "Builds subscription PDF links from the DOI prefix only; unsubscribed titles come back as HTML." },
};

export function sourceMeta(name: string, lang: ResolvedLanguage): SourceMeta | null {
  const table = lang === "en" ? SOURCE_META_EN : SOURCE_META_ZH;
  const key = String(name || "").trim();
  return table[key] ?? table[key.replace("_", "")] ?? null;
}

/* --------------------------------------------------------------- 错误码 ---- */

const ERROR_TEXT: Record<string, { zh: string; en: string }> = {
  E_ACCESS_DENIED: { zh: "本地访问被拒绝，请从应用内重新打开页面", en: "Local access denied — reopen the page from the app" },
  E_BAD_JSON: { zh: "请求格式不合法", en: "Malformed request" },
  E_BAD_DOI: { zh: "DOI 形状不合法，应以 10.xxxx/ 开头", en: "Invalid DOI shape; it must start with 10.xxxx/" },
  E_LOOKUP_FAILED: { zh: "联网查询失败，请检查网络或代理", en: "Online lookup failed — check the network or proxy" },
  E_DISCOVER_FAILED: { zh: "解析失败，请检查输入内容", en: "Parsing failed — check the input" },
  E_DISCOVER_PATH: { zh: "本地路径不存在或不可读", en: "The local path is missing or unreadable" },
  E_DISCOVER_TOO_LARGE: { zh: "输入文件超过大小上限", en: "The input file exceeds the size limit" },
  E_BATCH_TOO_MANY: { zh: "文件数超过批量上限（50）", en: "More files than the batch limit (50)" },
  E_BATCH_EMPTY: { zh: "这个文件夹里没有可解析的文件", en: "No parsable file in this folder" },
  E_BATCH_PATH: { zh: "文件夹不存在或不可读", en: "The folder is missing or unreadable" },
  E_PIPELINE_BUSY: { zh: "已有下载任务在运行", en: "A download run is already in progress" },
  E_LIBRARY_REQUIRED: { zh: "请先选择目标文献库", en: "Choose a target library first" },
  E_LIBRARY_MISSING: { zh: "目标文献库不存在", en: "The target library does not exist" },
  E_RECORD_UNCONFIRMED: { zh: "有条目还没确认，不能入队", en: "Some items are unconfirmed and cannot be queued" },
  E_DB_LOCKED: { zh: "数据库正被占用，稍后再试", en: "The database is busy; try again shortly" },
  E_SHADOW_RISK_ACK_REQUIRED: { zh: "开启影子库兜底前必须先确认风险告知", en: "The shadow-library fallback needs the risk notice acknowledged first" },
  E_POLICY: { zh: "该操作被策略拒绝", en: "Policy refused this operation" },
  E_MANIFEST_MISSING: { zh: "还没有导出未完成清单", en: "No unfinished manifest has been exported yet" },
  E_CHROME_NO_BROWSER: { zh: "没找到 Chrome/Edge，也没找到启动脚本", en: "Neither Chrome/Edge nor a launch script was found" },
  E_CHROME_WINDOW_NOT_FOUND: { zh: "没找到 Campus Chrome 窗口", en: "The Campus Chrome window was not found" },
  E_NOTIFY_FAILED: { zh: "弹窗失败", en: "Notification failed" },
  E_CONFIG_UI_LANGUAGE: { zh: "界面语言取值不合法", en: "Invalid interface language" },
  E_TIMEOUT: { zh: "等待超时", en: "Timed out" },
};

export function errorText(code: string | undefined | null, lang: ResolvedLanguage,
                          fallback?: string): string {
  const key = String(code || "").trim();
  const entry = ERROR_TEXT[key];
  if (entry) return lang === "en" ? entry.en : entry.zh;
  return fallback || key;
}

/* ---------------------------------------------------------------- 上下文 ---- */

export interface I18nValue {
  /** 当前生效语言（`auto` 已解析）。 */
  lang: ResolvedLanguage;
  /** 用户的原始偏好，用于三段式选择器。 */
  pref: UiLanguage;
  t: (key: string, vars?: Vars) => string;
  sourceMeta: (name: string) => SourceMeta | null;
  errorText: (code?: string | null, fallback?: string) => string;
}

const FALLBACK: I18nValue = {
  lang: "zh-CN",
  pref: "auto",
  t: (key, vars) => interpolate(key, vars),
  sourceMeta: (name) => sourceMeta(name, "zh-CN"),
  errorText: (code, fallback) => errorText(code, "zh-CN", fallback),
};

const I18nContext = createContext<I18nValue>(FALLBACK);

export function I18nProvider({ language, children }: { language?: string; children: ReactNode }) {
  const pref = (String(language || "auto").trim() || "auto") as UiLanguage;
  const [systemLang, setSystemLang] = useState<ResolvedLanguage>(() => resolveLanguage(pref));
  // 浏览器语言可能在运行中变化（切换系统语言），`auto` 要跟着动。
  useEffect(() => {
    if (pref !== "auto") return;
    const update = () => setSystemLang(resolveLanguage("auto"));
    update();
    window.addEventListener("languagechange", update);
    return () => window.removeEventListener("languagechange", update);
  }, [pref]);

  const lang = pref === "auto" ? systemLang : resolveLanguage(pref);

  useEffect(() => {
    document.documentElement.lang = lang;
  }, [lang]);

  const value = useMemo<I18nValue>(() => ({
    lang,
    pref,
    t: (key, vars) => translate(lang, key, vars),
    sourceMeta: (name) => sourceMeta(name, lang),
    errorText: (code, fallback) => errorText(code, lang, fallback),
  }), [lang, pref]);

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
}

export function useI18n(): I18nValue {
  return useContext(I18nContext);
}

/** 组件里只想拿 `t` 时用它，少写一行解构。 */
export function useT() {
  return useI18n().t;
}

/** 非组件代码（极少）需要临时翻译时用这个。 */
export function makeT(lang: ResolvedLanguage) {
  return (key: string, vars?: Vars) => translate(lang, key, vars);
}

export type { I18nValue as I18nApi };
