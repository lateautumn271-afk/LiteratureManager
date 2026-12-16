import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  BookMarked,
  CheckCircle2,
  ChevronRight,
  ClipboardCopy,
  CircleHelp,
  Database,
  Download,
  FileSearch,
  KeyRound,
  RefreshCw,
  Sparkles,
  Terminal,
  XCircle,
} from "lucide-react";
import { api } from "../api";
import { copyText } from "../components/ContextMenu";
import { useI18n } from "../i18n";
import type { DiagnosticsPayload, Health } from "../types";

interface Props {
  targetAnchor?: string;
  health: Health | null;
  onOpenHelp: (anchor: string) => void;
}

interface SourceGuide {
  name: string;
  docs: string;
  required: string[];
  optional: string[];
  /** 中文原文键（同时也是英文键）。 */
  title: string;
  note: string;
  setx: string[];
}

const SOURCES: SourceGuide[] = [
  {
    name: "openalex_content",
    title: "OpenAlex 全文",
    docs: "https://openalex.org",
    required: ["OPENALEX_API_KEY"],
    optional: [],
    note: "OpenAlex 自 2024 起要求 Key 才能用全文索引。申请是免费的，填上以后能稳定拿到大量 OA 直链。",
    setx: ['setx OPENALEX_API_KEY "your-openalex-key"'],
  },
  {
    name: "europepmc",
    title: "Europe PMC",
    docs: "https://europepmc.org",
    required: [],
    optional: [],
    note: "零配置。生命科学领域的 PMC 全文会优先走匿名 S3 桶，稳定且不限速。",
    setx: [],
  },
  {
    name: "unpaywall",
    title: "Unpaywall",
    docs: "https://unpaywall.org/products/api",
    required: ["UNPAYWALL_EMAIL"],
    optional: ["LM_UNPAYWALL_EMAIL"],
    note: "只要一个邮箱即可，覆盖率是所有免费源里最高的。填了之后「已生效」会变成绿色。",
    setx: ['setx UNPAYWALL_EMAIL "you@example.edu"'],
  },
  {
    name: "openaire",
    title: "OpenAIRE",
    docs: "https://graph.openaire.eu",
    required: [],
    optional: [],
    note: "零配置。欧盟资助产出的聚合索引，机构仓储与预印本覆盖好。",
    setx: [],
  },
  {
    name: "openalex",
    title: "OpenAlex 元数据",
    docs: "https://docs.openalex.org",
    required: [],
    optional: ["OPENALEX_API_KEY"],
    note: "零配置即可用，只补书目；有 Key 时与全文源共用同一个变量。",
    setx: [],
  },
  {
    name: "semantic_scholar",
    title: "Semantic Scholar",
    docs: "https://www.semanticscholar.org/product/api",
    required: [],
    optional: ["DOFE_S2_KEY"],
    note: "零配置可用，限速较紧；有 Key 时配额更高，适合大批量引用核对。",
    setx: ['setx DOFE_S2_KEY "your-s2-key"'],
  },
  {
    name: "core",
    title: "CORE",
    docs: "https://core.ac.uk/services/api",
    required: ["CORE_API_KEY"],
    optional: [],
    note: "必须申请免费 Key。全球机构仓储聚合，是补漏的主力。",
    setx: ['setx CORE_API_KEY "your-core-key"'],
  },
  {
    name: "bhl",
    title: "Biodiversity Heritage Library",
    docs: "https://about.biodiversitylibrary.org/tools-and-services/developer-and-data-tools/",
    required: ["BHL_API_KEY"],
    optional: [],
    note: "分类学与博物学老文献的合法扫描件来源，需要免费 Key。",
    setx: ['setx BHL_API_KEY "your-bhl-key"'],
  },
  {
    name: "internet_archive",
    title: "Internet Archive",
    docs: "https://archive.org/developers/",
    required: [],
    optional: [],
    note: "零配置。绝版书与历史文献的公开扫描件，命中率取决于馆藏。",
    setx: [],
  },
  {
    name: "wiley_tdm",
    title: "Wiley TDM",
    docs: "https://onlinelibrary.wiley.com/library-info/resources/text-and-datamining",
    required: ["WILEY_TDM_TOKEN"],
    optional: ["WILEY_TDM_CLIENT_TOKEN", "TDM_API_TOKEN"],
    note: "需要机构 TDM Token（个人 Token 也认）。默认 10 秒/篇限速，避免打爆机构配额。",
    setx: ['setx WILEY_TDM_TOKEN "your-wiley-token"'],
  },
  {
    name: "elsevier_tdm",
    title: "Elsevier TDM",
    docs: "https://dev.elsevier.com/",
    required: ["ELSEVIER_API_KEY"],
    optional: ["ELSEVIER_KEY", "ELSEVIER_INSTTOKEN", "ELSEVIER_INST_TOKEN", "ELSEVIER_PDF_OPT_IN"],
    note: "个人 Key 默认只返回单页预览：要拿全文必须配机构 ELSEVIER_INSTTOKEN，或在你确认自己有权下载后设置 ELSEVIER_PDF_OPT_IN=1。",
    setx: [
      'setx ELSEVIER_API_KEY "your-elsevier-key"',
      'setx ELSEVIER_INSTTOKEN "your-insttoken"',
      'setx ELSEVIER_PDF_OPT_IN "1"',
    ],
  },
  {
    name: "campus_direct",
    title: "校园网直连（Springer / Nature）",
    docs: "https://link.springer.com",
    required: [],
    optional: [],
    note: "零配置、零密钥：只按 DOI 前缀拼出 Springer / Nature 的订阅直链。在校园网里用浏览器登录过一次，直链就能直接下到 PDF；没订阅时会拿回一个网页，被下载器识别为非 PDF，不会污染库。",
    setx: [],
  },
  {
    name: "scihub",
    title: "Sci-Hub（L2 最后备选）",
    docs: "",
    required: [],
    /* Wave 30B：后端已把 SCIHUB_MIRRORS 声明为 scihub 的 optional_env，
       这里同构补上——帮助页的「可选变量」与设置页的 env-chips 读的是同一份清单，
       少写一条用户就会以为没有这个变量。 */
    optional: ["SCIHUB_MIRRORS"],
    note: "影子库。开关默认关闭（enable_shadow_library_fallback=false），此时影子库相关逻辑完全禁用、不做任何尝试。确认风险告知并手动开启后，顺序不变——先依次跑完 L1 合法渠道（期刊/出版商 OA 页面 → 预印本库 → 开放获取聚合 API → 本校图书馆订阅 → 馆际互借与 NSTL → 作者主页与机构库）并记录每条失败原因，确认全部无法获取之后，才作为最后备选尝试 Sci-Hub 镜像解析，下载结果仍要过双重 PDF 校验才会归档。遇到人机验证直接停止、绝不绕过，且 MCP 自动化入口始终强制禁用。可选通过环境变量 SCIHUB_MIRRORS（逗号分隔的 https:// 地址）自定义镜像列表。",
    setx: [],
  },
];

const GROUPS = [
  { id: "quick-start", title: "三步快速上手与核心流程", icon: FileSearch },
  { id: "sources-guide", title: "数据源与 API 密钥配置", icon: KeyRound },
  { id: "grobid-setup", title: "GROBID 本地解析配置", icon: Database },
  { id: "zotero-setup", title: "Zotero 联动与文献复用", icon: BookMarked },
  { id: "codebuddy-setup", title: "CodeBuddy CLI 与校园网补齐配置", icon: Terminal },
  { id: "agent-setup", title: "Agent 引擎（Codex / Claude / 自定义 CLI）", icon: Sparkles },
  { id: "faq", title: "常见问题、文献库与快捷键", icon: CircleHelp },
  /* V4.3-W40B：两块新指南**追加**在末尾——上面七条按 groups[0..6] 渲染，
     插在中间会把既有下标全部顶歪。 */
  { id: "cn-guide", title: "中文文献检索与知网 CDP 下载指南", icon: FileSearch },
  { id: "download-accel", title: "下载加速与外部下载器配置指南", icon: Download },
  /* V4.5 Wave 55：一框式文献全景检索指南——同样追加在末尾，不顶歪既有下标。 */
  { id: "search-guide", title: "文献全景检索", icon: Sparkles },
];

const GROBID_DOCKER =
  "docker run --rm -p 127.0.0.1:8070:8070 lfoppiano/grobid:0.8.1";

/** 一键复制的命令块：复制成功就地给出「已复制」，不弹全局通知。 */
function CmdBlock({ command }: { command: string }) {
  const { t } = useI18n();
  const [copied, setCopied] = useState(false);
  return (
    <div className="cmd-block">
      <code className="cmd-text">{command}</code>
      <button
        className="btn tiny subtle"
        onClick={async () => {
          const ok = await copyText(command);
          setCopied(ok);
          if (ok) window.setTimeout(() => setCopied(false), 1800);
        }}
      >
        <ClipboardCopy size={12} /> {copied ? t("已复制") : t("一键复制")}
      </button>
    </div>
  );
}

function Badge({ ok, label }: { ok: boolean; label: string }) {
  return (
    <span className={`badge ${ok ? "ok" : "warn"}`}>
      {ok ? <CheckCircle2 size={12} /> : <XCircle size={12} />}
      {label}
    </span>
  );
}

export default function HelpPage({ targetAnchor = "", health, onOpenHelp }: Props) {
  const { t, lang, sourceMeta } = useI18n();
  const [diagnostics, setDiagnostics] = useState<DiagnosticsPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [flash, setFlash] = useState("");
  const [openSources, setOpenSources] = useState<Record<string, boolean>>({});
  const timer = useRef<number | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setDiagnostics(await api.get<DiagnosticsPayload>("/api/diagnostics"));
    } catch {
      setDiagnostics(null);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  // 锚点跳转：先展开再滚动，最后短暂高亮——用户从别的页面点 `?` 过来要一眼看到。
  useEffect(() => {
    if (!targetAnchor) return;
    if (targetAnchor.startsWith("source:")) {
      setOpenSources((current) => ({ ...current, [targetAnchor]: true }));
    }
    const handle = window.setTimeout(() => {
      const node = document.getElementById(targetAnchor);
      if (!node) return;
      node.scrollIntoView({ behavior: "smooth", block: "center" });
      setFlash(targetAnchor);
      if (timer.current) window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => setFlash(""), 1900);
    }, 120);
    return () => window.clearTimeout(handle);
  }, [targetAnchor]);

  useEffect(() => () => {
    if (timer.current) window.clearTimeout(timer.current);
  }, []);

  const grobid = diagnostics?.grobid;
  const codebuddy = diagnostics?.codebuddy;
  const sources = diagnostics?.sources;
  const libraries = diagnostics?.libraries_count ?? 0;
  const suggested = diagnostics?.suggested_paths;
  const anchorClass = (id: string) => `help-section${flash === id ? " is-flash" : ""}`;

  const groups = useMemo(() => GROUPS.map((group) => ({ ...group, label: t(group.title) })),
    [t]);

  return (
    <div className="page help-page">
      <div className="settings-grid">
        <div className="card">
          <div className="card-head">
            <span className="card-title">{t("环境自检")}</span>
            <span className="spacer" />
            <button className="btn tiny" disabled={loading} onClick={() => void load()}>
              <RefreshCw size={12} /> {t("刷新自检")}
            </button>
          </div>
          <div className="diag-grid">
            <div className="diag-row">
              <span className="diag-label">GROBID · 127.0.0.1:8070</span>
              <Badge ok={Boolean(grobid?.available)}
                     label={grobid?.available ? t("就绪") : t("未启动")} />
              <button className="btn tiny subtle" onClick={() => onOpenHelp("grobid-setup")}>
                {t("查看教程")}
              </button>
            </div>
            <div className="diag-row">
              <span className="diag-label">{t("数据源与密钥")}</span>
              <Badge ok={Boolean(sources?.effective)} label={t("{n} / {total} 生效", {
                n: sources?.effective ?? 0, total: sources?.total ?? 0,
              })} />
              <span className={`hint-inline${sources?.unpaywall_ready ? "" : " err"}`}>
                {sources?.unpaywall_ready
                  ? t("UNPAYWALL_EMAIL 已就绪")
                  : t("UNPAYWALL_EMAIL 未配置")}
              </span>
            </div>
            <div className="diag-row">
              <span className="diag-label">CodeBuddy CLI &amp; campus-lit</span>
              <Badge ok={Boolean(codebuddy?.ready)}
                     label={codebuddy?.ready ? t("就绪") : t("未配置")} />
              <button className="btn tiny subtle" onClick={() => onOpenHelp("codebuddy-setup")}>
                {t("查看教程")}
              </button>
            </div>
            <div className="diag-row">
              <span className="diag-label">{t("文献库")}</span>
              <Badge ok={libraries > 0} label={t("已登记 {n} 个", { n: libraries })} />
              <button className="btn tiny subtle" onClick={() => onOpenHelp("quick-start")}>
                {t("三步快速上手")}
              </button>
            </div>
          </div>
          <span className="field-hint">
            {t("自检只读本机：GROBID 仅探测 127.0.0.1，数据源只统计数量，不回传任何密钥值")}
          </span>
        </div>
      </div>

      {/* ---------------------------------------------------- 1 快速上手 ---- */}
      <section id="quick-start" className={anchorClass("quick-start")}>
        <h3 className="help-h">{groups[0].label}</h3>
        <div className="card">
          <p className="help-p">
            {t("零配置即可跑通：Stage-1 基础解析 + Stage-2 全自动免费源下载。GROBID 与 Stage-3 校园网补齐都是可选增强，不装也能用。")}
          </p>
          <ol className="help-ol">
            <li>
              <b>{t("① 建库")}</b>：{t("到「文献库」新建一个目标库，所有下载都会归档进它。")}
            </li>
            <li>
              <b>{t("② 解析")}</b>：{t("在「发现与导入」粘贴路径、拖入 PDF，或直接贴 DOI / 引文，点「开始解析」。")}
            </li>
            <li>
              <b>{t("③ 下载")}</b>：{t("确认条目后送入队列，在「下载与补齐」点开始；没下到的会按出版商分组留给 Stage-3。")}
            </li>
          </ol>
          <p className="help-p">
            {t("核心流程：发现与导入 → 下载与补齐 → 文献库；「待核实与报告」用来处理阶段二的 NEED_REVIEW 与导出报告。")}
          </p>
        </div>
      </section>

      {/* ------------------------------------------------------ 2 数据源 ---- */}
      <section id="sources-guide" className={anchorClass("sources-guide")}>
        <h3 className="help-h">{groups[1].label}</h3>
        <div className="card">
          <p className="help-p">
            {t("密钥只从系统环境变量读取，永远不会写进 settings.json；配置完回到「数据源与密钥」点刷新按钮，即可从注册表热加载，不用重启。")}
          </p>
          <p className="help-p">
            {t("下面每条都可以展开：需要哪些变量、去哪申请、以及可直接复制的 PowerShell 命令（setx 写入的是当前用户环境变量）。")}
          </p>
          <div className="help">
            {SOURCES.map((source) => {
              const anchor = `source:${source.name}`;
              const isOpen = Boolean(openSources[anchor]);
              const meta = sourceMeta(source.name);
              return (
                <div
                  key={source.name}
                  id={anchor}
                  className={`help-item${isOpen ? " is-open" : ""}${
                    flash === anchor ? " is-flash" : ""
                  }`}
                >
                  <button
                    className="help-q"
                    onClick={() => setOpenSources((cur) => ({ ...cur, [anchor]: !isOpen }))}
                  >
                    <ChevronRight size={13} className="chev" />
                    <span>{meta?.name ?? t(source.title)}</span>
                    {source.required.length ? (
                      <span className="badge warn">{t("需要密钥")}</span>
                    ) : (
                      <span className="badge ok">{t("零配置")}</span>
                    )}
                  </button>
                  {isOpen ? (
                    <div className="help-a">
                      <p className="help-p">{meta?.description ?? t(source.note)}</p>
                      <p className="help-p">{t(source.note)}</p>
                      <dl className="help-dl">
                        <dt>{t("必需变量")}</dt>
                        <dd className="mono">
                          {source.required.length ? source.required.join(" · ") : t("无")}
                        </dd>
                        <dt>{t("可选变量")}</dt>
                        <dd className="mono">
                          {source.optional.length ? source.optional.join(" · ") : t("无")}
                        </dd>
                        {source.docs ? (
                          <>
                            <dt>{t("官方文档")}</dt>
                            <dd>
                              <a href={source.docs} target="_blank" rel="noreferrer">
                                {source.docs}
                              </a>
                            </dd>
                          </>
                        ) : null}
                      </dl>
                      {source.setx.map((command) => (
                        <CmdBlock key={command} command={command} />
                      ))}
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>
          <span className="field-hint">
            {t("填完变量后请点「数据源与密钥」的刷新按钮；变量名拼错时该源会显示为「未生效」，不影响其它源。")}
          </span>
        </div>
      </section>

      {/* ------------------------------------------------------- 3 GROBID ---- */}
      <section id="grobid-setup" className={anchorClass("grobid-setup")}>
        <h3 className="help-h">{groups[2].label}</h3>
        <div className="card">
          <p className="help-p">
            {t("GROBID 负责从 PDF 里抽参考文献：开了它，引文核对精度会明显提升。没启动也没关系，系统会自动退回内置解析器，流程不会卡住。")}
          </p>
          <p className="help-p">
            {t("安全边界：只连本机回环 127.0.0.1:8070，绝不把你的 PDF 正文发给任何外部服务器。")}
          </p>
          <h4 className="help-h4">{t("方式 A（推荐 · Docker）")}</h4>
          <CmdBlock command={GROBID_DOCKER} />
          <p className="help-p">
            {t("启动后浏览器打开 http://127.0.0.1:8070/api/isalive ，看到 true 就绪。")}
          </p>
          <CmdBlock command="http://127.0.0.1:8070/api/isalive" />
          <h4 className="help-h4">{t("方式 B（本地源码 / JVM）")}</h4>
          <ol className="help-ol">
            <li>{t("安装 Java 11 或更高版本（JDK）。")}</li>
            <li>{t("下载 GROBID 发布版并解压。")}</li>
            <li>{t("在解压目录执行 ./gradlew run（Windows 用 gradlew.bat run）。")}</li>
            <li>{t("确认 8070 端口在监听，再回到「发现与导入」打开 GROBID 开关。")}</li>
          </ol>
        </div>
      </section>

      {/* --------------------------------------------------------- 4 ZOTERO ---- */}
      <section id="zotero-setup" className={anchorClass("zotero-setup")}>
        <h3 className="help-h">{groups[3].label}</h3>
        <div className="card">
          <p className="help-p">
            {t("Zotero 只是「邻居」，不是「后端」：本系统只读取它的书目与附件清单，从不写入 zotero.sqlite，也不改你的 prefs.js。要把条目交进去，一律走 Zotero 自己的导入/连接器通道。")}
          </p>
          <ul className="help-ul">
            <li>
              {t("探测分四层：手动覆盖 → 注册表（卸载项 / App Paths / 关联命令）→ 常见安装目录 → 数据目录。四层全落空也不影响主流程，只是文献库里没有匹配徽章。")}
            </li>
            <li>
              {t("手动覆盖优先：在设置页填 zotero_exe_path / zotero_data_dir 就跳过自动探测，留空即自动。探测失败不影响主流程。")}
            </li>
            <li>
              {t("只连本机回环 127.0.0.1:23119：探活超时 0.35 秒、实时直推超时 5 秒，不走代理、不碰外网，也不会去占用 9222。")}
            </li>
            <li>
              {t("索引优先走 Zotero 的 Local API（需在 Zotero 设置 → 高级里勾选「允许此计算机上的其他应用与 Zotero 通信」）；不可用时改用只读快照：把 zotero.sqlite 与 -wal 复制到临时目录、以 query_only 打开，读完立刻删除，零残留。")}
            </li>
            <li>
              {t("匹配优先用 DOI；没有 DOI 的中文文献用「标题 + 作者 + 年份」指纹，所以同一篇 CNKI 论文在两边也能对上。命中的条目在文献库里显示 Z 徽章，点「在 Zotero 中打开」会用 zotero://select 精确定位到那一条。")}
            </li>
            <li>
              {t("导出默认「仅导出 Zotero 尚无的新文献」：生成 BibLaTeX (.bib) 或 RIS (.ris) 放到便携目录的 reports 下；PDF 走 BibLaTeX 的 file 字段（Full Text PDF）指向原始位置，不复制文件、不占双份磁盘。")}
            </li>
            <li>
              {t("从本系统增量导入 BibLaTeX / RIS 时，在 Zotero 的导入对话框里选「链接到原始位置（Link to files in original location）」：PDF 零拷贝，两边指向同一份文件，搬库也不会翻倍占盘。")}
            </li>
            <li>
              {t("反向扫描：Zotero 里「有条目、却没有本地 PDF」的文献可以在「发现与导入 → Zotero 缺 PDF 回流」里一次性回填进下载队列，命令行的等价物是 litman zotero-missing。它只写元数据与一个 QUEUED 任务，不写 SUCCESS、不搬文件。")}
            </li>
            <li>
              {t("实时直推一次最多 50 篇（超过请改用 BibLaTeX），且要求 Zotero 正在运行——它只是在替你点 Zotero 的「保存到 Zotero」，不会绕开 Zotero 的库结构。")}
            </li>
            <li>
              {t("「链接附件根目录」（baseAttachmentPath）体检只给结论、不替你改设置：Zotero 里「文件 → 链接附件根目录」若与本系统的文献库目录不一致，搬盘或换机后附件会整批失联，请到 Zotero 里手动调整。")}
            </li>
            <li>
              {t("只读体检不改 prefs.js：本系统对 Zotero 的任何结论——探测、断链、附件根目录对齐——都只输出建议，改设置这件事永远由你在 Zotero 里完成。")}
            </li>
          </ul>
          <dl className="help-dl">
            <dt>{t("手动指定安装路径")}</dt>
            <dd className="mono">zotero_exe_path</dd>
            <dt>{t("手动指定数据目录")}</dt>
            <dd className="mono">zotero_data_dir</dd>
            <dt>{t("命令行等价物")}</dt>
            <dd className="mono">litman zotero-status / zotero-export / zotero-missing</dd>
          </dl>
        </div>
      </section>

      {/* --------------------------------------------------- 5 CodeBuddy ---- */}
      <section id="codebuddy-setup" className={anchorClass("codebuddy-setup")}>
        <h3 className="help-h">{groups[4].label}</h3>
        <div className="card">
          <p className="help-p">
            {t("CodeBuddy 是可选的 Stage-3 增强组件，只在「免费渠道下不到」时才用得上：它驱动一个专属 Chrome，用你的校园网登录态把剩余 PDF 补齐。不配置也能用前两阶段。")}
          </p>
          <dl className="help-dl">
            <dt>{t("CLI 路径")}</dt>
            <dd className="mono">
              {suggested?.codebuddy_cli_path ?? "<PortableRoot>\\tools\\CodeBuddyCLI\\bin\\codebuddy.ps1"}
            </dd>
            <dt>{t("campus-lit 目录")}</dt>
            <dd className="mono">
              {suggested?.campus_lit_dir ?? "<PortableRoot>\\tools\\CodeBuddyCLI\\campus-lit"}
            </dd>
            <dt>{t("配置目录")}</dt>
            <dd className="mono">
              {suggested?.codebuddy_config_dir ?? "<PortableRoot>\\tools\\CodeBuddyCLI\\data"}
            </dd>
          </dl>
          <span id="terminal-chrome" className={`anchor-mark${flash === "terminal-chrome" ? " is-flash" : ""}`} />
          <h4 className="help-h4">{t("Chrome 调试端口与 Pass-1 / Pass-2")}</h4>
          <ul className="help-ul">
            <li>
              {t("端口默认 9333，只用回环地址；本项目永远不会占用 9222（那是你日常浏览器的调试端口）。")}
            </li>
            <li>
              {t("登录态持久化在便携目录里的独立 profile 中：登录一次，之后启动的 Campus Chrome 仍然是登录状态。")}
            </li>
            <li>
              {t("Pass-1 遇到登录 / 条款 / 人机验证会记录并跳过该出版商，同时在 Windows 右下角弹一条不抢焦点的提醒。")}
            </li>
            <li>
              {t("你在那个 Chrome 窗口里人工过完验证后，点「已验证，继续补齐」即可发出 Pass-2：已落盘的跳过，只重试仍需人工的部分。")}
            </li>
            <li>
              {t("本项目绝不自动点击验证码、绝不自动等待过关——这一步永远由你自己完成。")}
            </li>
          </ul>
        </div>
      </section>

      {/* --------------------------------------------------------- 6 Agent ---- */}
      <section id="agent-setup" className={anchorClass("agent-setup")}>
        <h3 className="help-h">{groups[5].label}</h3>
        <div className="card">
          <p className="help-p">
            {t("终端里能打开哪些引擎由「设置 → 常规与终端 → Agent 引擎」这张表决定。内置四个预设（CodeBuddy / Codex / Claude Code / OpenCode）只提供名称和期望的可执行文件名，命令由你指定或交给 PATH 探测。")}
          </p>
          <ul className="help-ul">
            <li>
              {t("三个内置便携技能：campus-literature-download（校园网 PDF 补齐）、literature-discovery（中英文文献调研 → 一键入队）与 reference-adjudication（侧栏 Agent 裁决引文）。它们随安装包一起分发，不用另装。")}
            </li>
            <li>
              {t("技能目录会被投影到 .codebuddy/skills、.claude/skills、.agents/skills，CodeBuddy / Claude Code / Codex / OpenCode 都能直接发现，不需要手工复制。")}
            </li>
            <li>
              {t("Agent 调研清单（lm.candidates.v1）放在 staging_discovery/candidates.json；在「发现与导入」页点「导入 Agent 调研清单」即可入队。")}
            </li>
            <li>
              {t("中文文献是一等公民：姓氏按拼音分桶（张三 与 Zhang 同在 Zh/），CJK FTS5 支持中文片语检索，没有 DOI 的条目用 CSTR / CNKI 号或标题指纹作身份。")}
            </li>
            <li>
              {t("「默认」那一个就是工具栏「Agent」按钮与 Stage-3 交接时使用的引擎；换默认不需要重启。")}
            </li>
            <li>
              {t("任何能接受「一条提示词」的 CLI 都能接进来：填名称、ID、命令与启动参数即可。参数与环境变量按行编辑。")}
            </li>
            <li>
              {t("环境变量只放配置目录这类非敏感值：settings.json 是明文文件。名称里含 token / key / secret / password 的变量会被直接拒绝，请改用系统环境变量。")}
            </li>
            <li>
              {t("找不到命令时终端会自动退回 PowerShell，并在标签里打出提示行——不会静默失败。")}
            </li>
          </ul>
          <dl className="help-dl">
            <dt>CodeBuddy</dt>
            <dd className="mono">CODEBUDDY_CONFIG_DIR</dd>
            <dt>Codex</dt>
            <dd className="mono">CODEX_HOME</dd>
            <dt>Claude Code</dt>
            <dd className="mono">CLAUDE_CONFIG_DIR</dd>
          </dl>
        </div>

        <div className="card">
          <h4 className="help-h4">{t("侧栏 Agent 裁决（替代旧的进程内 LLM）")}</h4>
          <p className="help-p">
            {t("V3.5 起，引文裁决不再由脚本自己拉起模型子进程（旧的环境变量入口已退役），改在「发现与导入」页的侧栏 Agent 里完成：脚本只写批次文件，Agent 读同一份批次，结论再回服务端过门。")}
          </p>
          <ul className="help-ul">
            <li>
              {t("点「侧栏 Agent 裁决（N 条待核实）」，或勾上「解析后自动唤起侧栏裁决」，就会写下一份 lm.adjudicate_request.v1，并把提示词送进侧栏终端。")}
            </li>
            <li>
              {t("Agent 侧用 reference-adjudication 技能：MCP 工具是 litman_get_adjudication_batch 与 litman_submit_adjudication；没有 MCP 时退化为 litman-cli adjudicate-show / adjudicate-submit。")}
            </li>
            <li>
              {t("两类条目、两条硬门：Class A（有候选）只能从真实候选白名单里挑 DOI；Class B（无候选）给出的 DOI 必须由注册机构实际返回该记录，否则一律拦截。作者不一致时还要题名/卷页/年份三项同时成立才允许推翻。")}
            </li>
            <li>
              {t("结论回来后页面显示「确认 X · 恢复 Y · 拒绝 Z · 拦截 W」：只有确认的行在点「应用到列表」时才入库（档位记为 B），拦截与拒绝只留理由，随时可撤销。")}
            </li>
            <li>
              {t("手写结果文件也没用：没有经过工具提交的结果会被服务端就地重新过一遍 ADR-0002 硬门，再决定是否采信。")}
            </li>
          </ul>
          <dl className="help-dl">
            <dt>{t("批次文件")}</dt>
            <dd className="mono">
              {"<PortableRoot>\\staging_discovery\\adjudicate_request.json"}
            </dd>
            <dt>{t("结果文件")}</dt>
            <dd className="mono">
              {"<PortableRoot>\\staging_discovery\\adjudicate_result.json"}
            </dd>
            <dt>{t("命令行等价物")}</dt>
            <dd className="mono">litman adjudicate-show / adjudicate-submit</dd>
          </dl>
        </div>
      </section>

      {/* -------------------------------------------------- 6.5 MCP 接入 ---- */}
      <section id="mcp-integration" className={anchorClass("mcp-integration")}>
        <h3 className="help-h">{t("内置 MCP 服务（stdio）")}</h3>
        <div className="card">
          <p className="help-p">
            {t("本应用自带一个纯标准库的 MCP Server。连接后，Agent 可以直接检索书目、定位已归档 PDF 的绝对路径、导入候选清单、跑受控 OA 下载并调用归档，而不必反复敲命令行。")}
          </p>
          <ul className="help-ul">
            <li>{t("接入方式有三种，任选其一即可：")}</li>
            <li>
              {t("便携根目录下的 .mcp.json 会在打开 Agent 终端时自动、非破坏性地合并（只写入 litman 一项，保留你已有的其他 server）。")}
            </li>
            <li>
              {t("在设置 → 常规 → MCP 服务集成里点「一键复制 MCP 配置」，粘贴到任意客户端的配置文件。")}
            </li>
            <li>
              {t("命令行等价物：litman-cli mcp --portable-root <便携根目录>（stdout 只输出 JSON-RPC 帧，日志全部走 stderr）。")}
            </li>
            <li>
              {t("安全边界：MCP 不暴露 apply / delete 等破坏性工具，也不暴露影子库兜底（开关默认关闭，且只由人开启、人工作业），归档一律走 archive_verified，Zotero 保持只读。")}
            </li>
          </ul>
          <pre className="help-code mono">{`{
  "mcpServers": {
    "litman": {
      "command": "litman-cli.exe",
      "args": ["mcp", "--portable-root", "<portable root>"]
    }
  }
}`}</pre>
        </div>
      </section>

      {/* --------------------------------------------------------- 7 FAQ ---- */}
      <section id="faq" className={anchorClass("faq")}>
        <h3 className="help-h">{groups[6].label}</h3>
        <div className="card">
          <div className="help">
            {[
              {
                q: "为什么有些文献会自动跳过下载？",
                a: "目标库已有同一篇的完好文件时会直接复用，不联网；其它库有同一篇时复制一份过来，原库只读不改。计数里分别显示「本库复用」「跨库复用」。",
              },
              {
                q: "免费渠道下不到怎么办？",
                a: "没下到的条目会按出版商分组：Springer、Nature、IEEE 这类排在前面，Wiley、Elsevier 这类常要登录的排在后面。启动 Campus Chrome 登录后用「一键补齐」，遇到验证就跳过该出版商并提醒你。",
              },
              {
                q: "文献库会不会被自动整理弄乱？",
                a: "不会。整理是两段式：先出一份只读计划（哪些要移动、哪些是重复、哪些要改名），你在弹窗里逐条看清「源路径 → 目标路径」后再填写确认摘要才会执行。默认是保守整理：只处理文件名里已经没有可信书目信息的散落文件，已经归位且命名正确的文件一律不动；要按模板统一重命名才勾「严格规范重命名」。去重删掉的只是哈希完全相同的副本。",
              },
              {
                q: "为什么整理计划里有些文件一条动作都没有？",
                a: "因为默认走保守整理。判断依据是文件名能不能解析出「作者 + 年份 + 标题」：解析不出来、又已经躺在正确分类目录里的文件，系统不会去改名——它没有可靠依据，硬改只会把好文件弄坏。反过来，如果文件名本身是完整的「作者 - 年份 - 标题」，它会被认作已规范而跳过。要全量重命名，生成计划时勾「严格规范重命名」（CLI 为 --strict-rename）。",
              },
              {
                q: "入库时提示 E_METADATA_MISMATCH 是什么意思？",
                a: "说明这个 PDF 自己写的作者 / 标题，和它携带的 DOI 查回来的记录对不上——最常见的原因是 PDF 断行把 DOI 截断了，于是拼出一个「长得像、其实是别人」的 DOI。系统会拒绝写入并把它留在「待核实」等你换一个 DOI 再查。宁可留白，也不把错的 DOI 记进库里。",
              },
              {
                q: "长任务能中途停止吗？",
                a: "能。解析、下载、入库、生成计划、执行计划都走同一条进度通道，面板上有「中止」按钮，并显示阶段、已用时间、预计剩余和当前条目。中止只会停在已经完成的条目上，不会留下半完成的批次。同一时刻只允许一个占用数据库的长任务，第二个会被明确拒绝（E_TASK_BUSY）。",
              },
              {
                q: "怎么看核对结果与导出报告？",
                a: "「待核实与报告」列出阶段二的 NEED_REVIEW 与作业报告，可以导出 CSV / JSON / DOI 清单 / 未完成清单。阶段一的引文核对在「发现与导入」里完成。",
              },
              {
                q: "已有的 PDF 文件夹怎么一键入库？",
                a: "「文献库」里选中库后点「扫描入库」：只读扫描、原地登记，不移动也不改名。可以顺带补齐 DOI 书目或高置信反查缺失 DOI，完成后给出体检报告（含损坏、单页、扫描件与重复分组）。整个过程有统一进度条（已用时间 / 预计剩余 / 当前文件），随时可以中止。",
              },
              {
                q: "终端快捷键是什么？",
                a: "Ctrl+` 展开或收起内置终端；终端里 Esc 是返回。Stage-3 的提示词会直接送进终端执行，不需要手工粘贴。",
              },
              {
                q: "我用的不是 CodeBuddy，能换成 Codex 或 Claude Code 吗？",
                a: "能。在「设置 → 常规与终端 → Agent 引擎」里给对应预设填上命令（或让它自己从 PATH 探测），再点「设为默认」。之后工具栏「Agent」按钮和 Stage-3 交接都会打开那一个引擎，终端右上角的下拉菜单也能临时开别的引擎。",
              },
              {
                q: "为什么 Agent 的环境变量填 token 会被拒绝？",
                a: "settings.json 是明文文件，会跟着便携目录被备份或发给别人。密钥类变量（名称含 token / key / secret / password / credential）一律拒绝写入，请改在系统环境变量里设置；App 会直接继承系统环境变量。",
              },
              {
                q: "可以自己加主题吗？",
                a: "可以。在「外观」里点「打开主题目录」，把主题 JSON 放进去后点「重载」即可，无需改代码。",
              },
            ].map((item) => {
              const isOpen = openSources[item.q];
              return (
                <div key={item.q} className={`help-item${isOpen ? " is-open" : ""}`}>
                  <button
                    className="help-q"
                    onClick={() => setOpenSources((cur) => ({ ...cur, [item.q]: !isOpen }))}
                  >
                    <ChevronRight size={13} className="chev" />
                    {t(item.q)}
                  </button>
                  {isOpen ? <div className="help-a">{t(item.a)}</div> : null}
                </div>
              );
            })}
          </div>
        </div>
      </section>

      {/* ------------------------------------ 8 中文文献与知网 CDP（40B） ---- */}
      <section id="cn-guide" className={anchorClass("cn-guide")}>
        <h3 className="help-h">{groups[7].label}</h3>
        <div className="card">
          <p className="help-p">
            {t("中文文献没有 DOI，所以走的不是同一条链：先由合法开放获取源补书目，再由你在浏览器里登录知网，程序只读你已经打开的那一页。")}
          </p>
          <h4 className="help-h4">{t("第一步：中文合法 OA 源")}</h4>
          <ul className="help-ul">
            <li>{t("OpenAlex / CrossRef：补标题、作者、年份与可能的 OA 位置，零配置可用。")}</li>
            <li>{t("NSTL 与馆际互借：国内文献的合法获取入口，下不到时留给人工。")}</li>
            <li>{t("PubScholar 等公开检索平台：只取元数据与开放链接，不绕过人机验证。")}</li>
          </ul>
          <h4 className="help-h4">{t("第二步：知网只读 CDP 工作流")}</h4>
          <ol className="help-ol">
            <li>{t("在「下载与补齐」点「启动 Chrome」，程序拉起带调试端口 :9333 的浏览器。")}</li>
            <li>{t("你自己登录知网、自己过验证码——程序绝不代劳，遇到验证码就停下来等你。")}</li>
            <li>{t("停在要抓的那一页，点「读取当前知网页」：只读当前可见 DOM，不检索、不翻页。")}</li>
            <li>{t("需要补全字段时点「补查知网元数据」，它按礼貌间隔串行补查，可随时停止。")}</li>
            <li>{t("下不到 PDF 的条目走 Stage-3 知网补齐；只给 CAJ 的会标成「仅 CAJ（需人工）」交给你。")}</li>
          </ol>
          <span className="field-hint">
            {t("安全边界：CDP 只连本机 127.0.0.1:9333，只读你已打开的页面；不存账号密码，不自动过验证码。")}
          </span>
        </div>
      </section>

      {/* ------------------------------- 9 下载加速与外部下载器（40B） ---- */}
      <section id="download-accel" className={anchorClass("download-accel")}>
        <h3 className="help-h">{groups[8].label}</h3>
        <div className="card">
          <h4 className="help-h4">{t("内置加速：跨主机并发 + Range 分片")}</h4>
          <ul className="help-ul">
            <li>{t("跨主机并发（1–6）：不同主机并行下载；同一个域名自动串行并保持礼貌间隔。")}</li>
            <li>{t("单文件 Range 分片（1–8）：只对足够大的文件启用，小文件一律单流。")}</li>
            <li>{t("临时目录配额默认 1024 MiB：不够时 Stage-2 会暂停并留下断点，释放空间后可继续。")}</li>
            <li>{t("断点续跑：跑一半关掉程序，下次打开会在「下载与补齐」看到「继续剩余 N 条」。")}</li>
          </ul>
          <h4 className="help-h4">{t("外部下载器：Motrix / Ghost Downloader / IDM")}</h4>
          <ul className="help-ul">
            <li>{t("aria2 RPC（Motrix / Ghost Downloader）：端点填 http://127.0.0.1:16800/jsonrpc，只接受本机回环地址。")}</li>
            <li>{t("RPC 密钥只填环境变量名（如 MOTRIX_RPC_SECRET），程序绝不保存密钥本身。")}</li>
            <li>{t("命令行（IDM）：填可执行文件路径与参数模板，支持 {url} {dir} {filename} 占位符。")}</li>
            <li>{t("委托最小体积填 0 表示所有无密钥直链都交给外部下载器；测试连接只探测连通性，不会真的发起下载。")}</li>
          </ul>
          <h4 className="help-h4">{t("安全边界")}</h4>
          <ul className="help-ul">
            <li>{t("含 API 密钥的受保护 TDM 源强制走内置下载器——外部程序拿不到你的鉴权头。")}</li>
            <li>{t("外部落盘之后仍然要过完整的 SHA-256 与 PDF 验真才会归档。")}</li>
            <li>{t("设置里只保存环境变量名；密钥类字段一律被服务端拒绝写入。")}</li>
          </ul>
          <h4 className="help-h4">{t("浏览器拓展：装不装，怎么装")}</h4>
          <p className="help-p">
            {t("Stage-2 通过本机 JSON-RPC / CLI 直连 Motrix、Ghost Downloader 或 IDM，无需在浏览器安装任何拓展；Stage-3 使用的校园网 Chrome（:9333）请勿安装下载器接管拓展，否则浏览器下载会被外部下载器截走，无法落入 staging_browser/ 完成自动校验归档。")}
          </p>
          <ul className="help-ul">
            <li>{t("Stage-2（下载与补齐）：程序自己发请求、自己在本机落盘，所以完全不依赖浏览器，也不需要任何拓展。")}</li>
            <li>{t("Stage-3（校园网 / 知网）：由带调试端口 :9333 的 Chrome 负责下载，必须让浏览器把文件落到 staging_browser/，程序才能自动校验归档。")}</li>
            <li>{t("装了「接管浏览器下载」的拓展，文件会被外部下载器截走，Stage-3 就再也等不到落盘——请在校园网那个 Chrome 里关掉或卸载它。")}</li>
          </ul>
        </div>
      </section>

      {/* ------------------------------- 10 文献全景检索（Wave 55） ---- */}
      <section id="search-guide" className={anchorClass("search-guide")}>
        <h3 className="help-h">{groups[9].label}</h3>
        <div className="card">
          <p className="help-p">
            {t("发现页顶部的「文献检索」页签把多源开放检索、侧栏 Agent 检索与 Chrome :9333 网页 AI 聊进了同一个一框式入口；「引文与文件解析」页签全程原样保留。")}
          </p>
          <h4 className="help-h4">{t("快速多源检索")}</h4>
          <ul className="help-ul">
            <li>{t("输入研究问题或中英文关键词后回车，并发检索 OpenAlex、Semantic Scholar、Crossref、Europe PMC 与 PubScholar 五个合法公开源。")}</li>
            <li>{t("年份、语言、质量门槛、文献类型、目标篇数、作者与期刊都收在「条件」弹层里；只有非默认条件时才显示摘要行。")}</li>
            <li>{t("质量三档：宽松、标准精选（默认）、严选高影响；被软过滤的条目仍会列出，但默认不勾选，展开可看到软过滤原因。")}</li>
            <li>{t("结果表上方会显示多源检索概览与开放源命中情况；点击立场或质量芯片可按当前口径刷新结果表。")}</li>
          </ul>
          <h4 className="help-h4">{t("侧栏 Agent 检索（MCP）")}</h4>
          <ol className="help-ol">
            <li>{t("切到「AI 全景」后点「侧栏 Agent 检索」，程序生成检索简报并唤起侧栏 Agent。")}</li>
            <li>{t("侧栏 Agent 通过 MCP 使用 litman_get_search_brief 读取简报，再用 litman_search_academic 检索，最后用 litman_submit_search_result 提交。")}</li>
            <li>{t("提交落库后页面自动拉取结果会话并播放完成提示，不需要手动刷新。")}</li>
          </ol>
          <h4 className="help-h4">{t("Chrome :9333 网页 AI 自动发送与抓回")}</h4>
          <ul className="help-ul">
            <li>{t("在「网页 AI 站点」选内置七家或自定义站点（名称 + http/https 地址，可设为默认），勾选「自动发送」后点「发送到网页 AI」。")}</li>
            <li>{t("程序把带起止标记的提示词送进你已登录的网页 AI；AI 输出完毕后点「读取当前 AI 页」抓回，由服务端强制验真并导入结果表。")}</li>
            <li>{t("登录与人机验证始终由你在 Chrome 里完成：遇到 captcha_required 或 need_human，程序只停下来提示，绝不绕过验证码。")}</li>
            <li>{t("兜底：可复制提示词手动粘贴到任意网页 AI，再把回答粘回「粘贴回答导入」做服务端验真；也可以用「在 Chrome 打开知网」补中文检索。")}</li>
          </ul>
          <h4 className="help-h4">{t("质量三档与软过滤捞回")}</h4>
          <ul className="help-ul">
            <li>{t("检索概览条会统计已通过与已筛除低质；「仅看已筛除低质」可单独查看被软过滤的条目。")}</li>
            <li>{t("软过滤条目默认不勾选、不随队列导出；展开任一行查看「检索评估与摘要」，勾选复选框即可一键捞回入队。")}</li>
          </ul>
          <h4 className="help-h4">{t("安全边界")}</h4>
          <ul className="help-ul">
            <li>{t("只调用合法公开检索接口与读取你自己已登录的 Chrome 页面；不存账号密码、不碰影子库、不绕过人机验证。")}</li>
            <li>{t("自定义站点只接受 http/https 地址，保存在本机网页 AI 预设中。")}</li>
          </ul>
        </div>
      </section>

      {health ? (
        <div className="card tight">
          <div className="status-line">
            <span className={`dot ${health.db_locked ? "warn" : "ok"}`} />
            <span className="mono ellip" title={health.portable_root}>
              {health.portable_root}
            </span>
            <span className="spacer" />
            <span className="badge">{health.version}</span>
            <span className="badge mono">Py {health.python}</span>
            <span className="badge">{health.db_locked ? t("DB 占用") : t("DB 空闲")}</span>
            <span className="badge mono">{lang}</span>
          </div>
        </div>
      ) : null}
    </div>
  );
}
