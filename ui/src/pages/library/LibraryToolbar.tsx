/**
 * Wave 50B-1：「库选择与搜索」模块节点。
 *
 * 含：单行命令条、Zotero 面板、登记库工具条与本地快扫入库（adopt）面板。
 * 纯展示：state 与回调一律由入口壳传入。
 */
import type { Dispatch, RefObject, SetStateAction } from "react";
import {
  Copy,
  FileText,
  FolderOpen,
  FolderSearch,
  RefreshCw,
  ScanLine,
  Search,
  Settings2,
  Sparkles,
  X,
  Zap,
} from "lucide-react";
import PopoverMenu, { type PopoverEntry } from "../../components/PopoverMenu";
import { formatDuration } from "../../components/TaskProgressBar";
import { playSound } from "../../sound";
import type {
  AdoptProbe,
  AdoptStatus,
  LibraryBrowsePayload,
  LibraryEntry,
  LibraryWorksPayload,
  PlanPayload,
  ZoteroExportPayload,
  ZoteroStatusPayload,
} from "../../types";
import { adoptPhaseLabel, openAlexSourceHint, type T } from "./constants";

export interface LibraryToolbarProps {
  t: T;
  onOpenHelp: (anchor: string) => void;
  libraries: LibraryEntry[];
  libId: string;
  setLibId: Dispatch<SetStateAction<string>>;
  data: LibraryWorksPayload | null;
  query: string;
  setQuery: Dispatch<SetStateAction<string>>;
  mode: "works" | "browse";
  setMode: Dispatch<SetStateAction<"works" | "browse">>;
  busy: boolean;
  error: string;
  register: boolean;
  regName: string;
  setRegName: Dispatch<SetStateAction<string>>;
  regNameRef: RefObject<HTMLInputElement>;
  regPath: string;
  setRegPath: Dispatch<SetStateAction<string>>;
  picking: boolean;
  pickFolder: () => Promise<unknown>;
  registerLibrary: () => Promise<unknown>;
  focusRegister: () => void;
  copy: (value: string | null | undefined, label: string) => Promise<unknown>;
  loadWorks: () => Promise<unknown>;
  loadBrowse: () => Promise<unknown>;
  openDir: (relPath?: string) => Promise<unknown>;
  browseBusy: boolean;
  setBrowse: Dispatch<SetStateAction<LibraryBrowsePayload | null>>;
  setBrowsePath: Dispatch<SetStateAction<string>>;
  setOffset: Dispatch<SetStateAction<number>>;
  setPlan: Dispatch<SetStateAction<PlanPayload | null>>;
  manageItems: PopoverEntry[];
  zotero: ZoteroStatusPayload | null;
  zoteroPanel: boolean;
  setZoteroPanel: Dispatch<SetStateAction<boolean>>;
  zoteroBusy: boolean;
  zoteroNote: string;
  zoteroScope: number[] | null;
  setZoteroScope: Dispatch<SetStateAction<number[] | null>>;
  zoteroFormat: "bib" | "ris";
  setZoteroFormat: Dispatch<SetStateAction<"bib" | "ris">>;
  zoteroIncremental: boolean;
  setZoteroIncremental: Dispatch<SetStateAction<boolean>>;
  zoteroExported: ZoteroExportPayload | null;
  exportToZotero: () => Promise<unknown>;
  pushToZotero: () => Promise<unknown>;
  probe: AdoptProbe | null;
  adoptOpen: boolean;
  adoptStatus: AdoptStatus | null;
  adoptEnrich: boolean;
  setAdoptEnrich: Dispatch<SetStateAction<boolean>>;
  adoptResolve: boolean;
  setAdoptResolve: Dispatch<SetStateAction<boolean>>;
  adoptError: string;
  adoptStarting: boolean;
  adoptRunning: boolean;
  adoptCancelling: boolean;
  adoptCancelSecs: number;
  adoptPercent: number | null;
  adoptEta: number | null;
  adoptCurrent: string;
  adoptReportName: string;
  startAdopt: (enrichOnly?: boolean) => Promise<unknown>;
  cancelAdopt: () => Promise<unknown>;
}

export default function LibraryToolbar({
  t, onOpenHelp, libraries, libId, setLibId, data, query, setQuery, mode, setMode,
  busy, error, register, regName, setRegName, regNameRef, regPath, setRegPath,
  picking, pickFolder, registerLibrary, focusRegister, copy, loadWorks, loadBrowse,
  openDir, browseBusy, setBrowse, setBrowsePath, setOffset,
  setPlan, manageItems, zotero, zoteroPanel, setZoteroPanel, zoteroBusy, zoteroNote,
  zoteroScope, setZoteroScope, zoteroFormat, setZoteroFormat, zoteroIncremental,
  setZoteroIncremental, zoteroExported, exportToZotero, pushToZotero, probe,
  adoptOpen, adoptStatus, adoptEnrich, setAdoptEnrich, adoptResolve,
  setAdoptResolve, adoptError, adoptStarting, adoptRunning, adoptCancelling,
  adoptCancelSecs, adoptPercent, adoptEta, adoptCurrent, adoptReportName,
  startAdopt, cancelAdopt,
}: LibraryToolbarProps) {
  return (
    <div className="card tight">
      {/* 单行命令条（Tier-1）：库选择 + 一句统计 + 视图分段 + 搜索 + 多选 + 管理 ▾。
          原来这里是 9 个平铺按钮 + 3 个徽章，一行装不下就换行，光工具栏吃掉
          两行半；低频动作（登记 / 扫描 / 打开目录 / Zotero / 删除库 / 布局）
          全部下沉到「管理 ▾」。 */}
      <div className="cmd-bar">
        <select
          className="input select"
          value={libId}
          onChange={(event) => {
            setLibId(event.target.value);
            setOffset(0); // page 1 of the newly selected library
            setPlan(null);
            setBrowsePath("");
            setBrowse(null);
          }}
          title={t("选择库")}
        >
          {libraries.length === 0 ? <option value="">{t("未登记")}</option> : null}
          {libraries.map((item) => (
            <option key={item.id} value={item.id}>
              {item.name}
            </option>
          ))}
        </select>
        <span className="stat-inline">
          <b>{libraries.length}</b> {t("库")} · <b>{data?.counts.works ?? 0}</b>{" "}
          {t("文献")} · <b>{data?.counts.files ?? 0}</b> {t("文件")}
        </span>
        {data?.counts.missing ? (
          <span className="stat-inline is-dotted is-warn">
            <span className="dot warn" aria-hidden />
            <b>{data.counts.missing}</b> {t("缺文件")}
          </span>
        ) : null}
        <div className="seg-control" role="tablist" aria-label={t("浏览方式")}>
          <button
            role="tab"
            aria-selected={mode === "works"}
            className={mode === "works" ? "is-active" : ""}
            title={t("按已入库文献浏览")}
            onClick={() => {
              if (mode !== "works") playSound("tap");
              setMode("works");
            }}
          >
            {t("已入库")}
          </button>
          <button
            role="tab"
            aria-selected={mode === "browse"}
            className={mode === "browse" ? "is-active" : ""}
            title={t("按磁盘目录逐层浏览")}
            onClick={() => {
              if (mode !== "browse") playSound("tap");
              setMode("browse");
            }}
          >
            {t("目录浏览")}
          </button>
        </div>
        {mode === "works" ? (
          <label className="search">
            <Search size={13} />
            <input
              className="input bare"
              placeholder={t("DOI / 标题 / 作者")}
              value={query}
              onChange={(event) => setQuery(event.target.value)}
            />
          </label>
        ) : null}
        <span className="spacer" />
        {error ? (
          <span className="cmd-meta is-warn ellip" title={error}>{error}</span>
        ) : null}
        {/* Tier-2：六个低频动作 + 三个布局预设收进一个弹层。破坏性动作
            （删除库）单独分隔并标红，它只取消登记，硬盘上的 PDF 一个字节都不动。 */}
        <PopoverMenu
          label={t("管理")}
          trigger={<><Settings2 size={13} /> {t("管理")}</>}
          active={Boolean(register || adoptOpen || zoteroPanel)}
          items={manageItems}
          width={250}
          align="end"
        />
        <button
          className="icon-btn"
          title={t("刷新")}
          onClick={() => void (mode === "browse" ? loadBrowse() : loadWorks())}
          disabled={busy || browseBusy}
        >
          <RefreshCw size={15} />
        </button>
      </div>
      {zoteroPanel ? (
        <div className="card tight">
          <div className="toolbar">
            <span className="badge accent">Zotero</span>
            <span className="hint-inline">
              {zotero?.installed
                ? `${t("已安装")} ${zotero.version || ""}`.trim()
                : t("未检测到 Zotero")}
              {zotero?.running ? ` · ${t("运行中")}` : ` · ${t("未运行")}`}
            </span>
            <span className="spacer" />
            <button
              className="icon-btn"
              title={t("关闭")}
              onClick={() => setZoteroPanel(false)}
            >
              <X size={14} />
            </button>
          </div>
          <p className="field-hint">
            {t("在 Zotero 里用「文件 → 导入」选择这个文件；导入时选「链接到原始位置」，不要复制一份 PDF")}
          </p>
          <div className="toolbar">
            <div className="seg">
              <button
                className={`seg-item${zoteroFormat === "bib" ? " is-active" : ""}`}
                onClick={() => setZoteroFormat("bib")}
              >
                {t("导出 BibLaTeX (.bib)")}
              </button>
              <button
                className={`seg-item${zoteroFormat === "ris" ? " is-active" : ""}`}
                onClick={() => setZoteroFormat("ris")}
              >
                {t("导出 RIS (.ris)")}
              </button>
            </div>
            <label className="hint-inline">
              <input
                type="checkbox"
                checked={zoteroIncremental}
                onChange={(event) => setZoteroIncremental(event.target.checked)}
              />{" "}
              {t("仅导出 Zotero 尚无的新文献")}
            </label>
            <span className="spacer" />
            <button
              className="btn"
              disabled={!libId || zoteroBusy}
              onClick={() => void exportToZotero()}
            >
              <FileText size={13} /> {t("导出文件")}
            </button>
          </div>
          {zoteroExported ? (
            <div className="toolbar">
              <span className="badge ok">
                {t("已导出 {n} 篇，跳过 Zotero 已有的 {m} 篇", {
                  n: zoteroExported.exported,
                  m: zoteroExported.skipped_existing,
                })}
              </span>
              <span className="mono ellip" title={zoteroExported.output_path}>
                {zoteroExported.output_path}
              </span>
              <span className="spacer" />
              <button
                className="btn tiny"
                onClick={() => void copy(zoteroExported.output_path, t("文件位置"))}
              >
                <Copy size={12} /> {t("复制路径")}
              </button>
              <button
                className="btn tiny"
                onClick={() => void openDir("")}
              >
                <FolderOpen size={12} /> {t("打开所在目录")}
              </button>
            </div>
          ) : null}
          <div className="toolbar">
            <span className="hint-inline">{t("小批量实时直推")}</span>
            <span className="hint-inline">
              · {t("实时直推一次最多 50 篇；更多请用上面的导出文件")}
            </span>
            {/* V3.6-W25：作用域可见、可撤销。不写这一条的话，"为什么只导出了 3
                篇"会变成一个无从解释的现象。 */}
            {zoteroScope?.length ? (
              <>
                <span className="badge accent">
                  {t("仅已选 {n} 篇", { n: zoteroScope.length })}
                </span>
                <button
                  className="btn tiny subtle"
                  onClick={() => setZoteroScope(null)}
                  title={t("改为整库导出/直推")}
                >
                  {t("改为整库")}
                </button>
              </>
            ) : (
              <span className="badge">{t("整库")}</span>
            )}
            <span className="spacer" />
            <button
              className="btn"
              disabled={
                !zotero?.running
                || zoteroBusy
                || !(zoteroScope?.length || (data?.items ?? []).length)
              }
              title={
                zotero?.running
                  ? zoteroScope?.length
                    ? t("只推送已选的 {n} 篇", { n: zoteroScope.length })
                    : t("推送当前筛选结果的前 50 篇")
                  : t("Zotero 没有运行，实时直推不可用")
              }
              onClick={() => void pushToZotero()}
            >
              <Zap size={13} />{" "}
              {t("直推 {n} 篇到 Zotero", {
                n: Math.min(50, zoteroScope?.length || (data?.items ?? []).length),
              })}
            </button>
          </div>
          {zoteroNote ? <span className="badge warn">{zoteroNote}</span> : null}
        </div>
      ) : null}
      {libraries.length === 0 ? (
        <div className="onboard-strip">
          <Sparkles size={13} />
          <span>{t("还没有文献库：先建一个目标库，下载才会归档进去")}</span>
          <span className="spacer" />
          <button className="btn tiny" onClick={focusRegister}>
            {t("新建文献库")}
          </button>
          <button className="btn tiny subtle" onClick={() => onOpenHelp("quick-start")}>
            {t("查看快速上手")}
          </button>
        </div>
      ) : null}
      {register ? (
        <div className="toolbar">
          <input
            ref={regNameRef}
            className="input"
            placeholder={t("名称")}
            value={regName}
            onChange={(event) => setRegName(event.target.value)}
          />
          <input
            className="input wide"
            placeholder={t("本地路径")}
            value={regPath}
            spellCheck={false}
            onChange={(event) => setRegPath(event.target.value)}
          />
          <button
            className="btn subtle"
            disabled={picking}
            title={t("在系统对话框里选择库文件夹，自动填入路径与库名")}
            onClick={() => void pickFolder()}
          >
            <FolderSearch size={13} /> {picking ? t("选择中…") : t("选择文件夹…")}
          </button>
          <button className="btn primary" disabled={busy} onClick={() => void registerLibrary()}>
            {t("登记")}
          </button>
        </div>
      ) : null}
      {libId && probe?.has_unindexed && !adoptRunning ? (
        <div className="onboard-strip">
          <ScanLine size={13} />
          <span>{t("检测到目录中存在未入库 PDF，是否原地扫描入库？（只读不移动、不改名）")}</span>
          <span className="spacer" />
          <button
            className="btn tiny primary"
            disabled={adoptStarting}
            onClick={() => void startAdopt()}
          >
            {adoptStarting ? t("启动中…") : t("扫描入库")}
          </button>
        </div>
      ) : null}
      {adoptOpen && libId ? (
        <div className="adopt-panel">
          <div className="toolbar">
            <label className="toggle" title={t("用 OpenAlex 批量补齐期刊、卷期、页码与作者")}>
              <input
                type="checkbox"
                checked={adoptEnrich}
                disabled={adoptRunning || adoptStarting}
                onChange={(event) => setAdoptEnrich(event.target.checked)}
              />
              {t("扫完后批量补齐 DOI 书目（OpenAlex 50 条/批）")}
            </label>
            <label className="toggle" title={t("只接受标题、年份、作者同时命中的高置信结果")}>
              <input
                type="checkbox"
                checked={adoptResolve}
                disabled={adoptRunning || adoptStarting}
                onChange={(event) => setAdoptResolve(event.target.checked)}
              />
              {t("高置信反查缺失 DOI")}
            </label>
            <span className="spacer" />
            <button
              className="btn primary"
              disabled={adoptRunning || adoptStarting}
              onClick={() => void startAdopt(false)}
            >
              <ScanLine size={13} />{' '}
              {adoptStarting ? t("启动中…") : t("本地快扫入库（增量）")}
            </button>
            <button
              className="btn"
              disabled={adoptRunning || adoptStarting}
              onClick={() => void startAdopt(true)}
            >
              {t("仅补全已有条目")}
            </button>
            {adoptRunning ? (
              <button
                className={`btn${adoptCancelling ? " is-cancelling" : ""}`}
                disabled={adoptCancelling}
                aria-busy={adoptCancelling}
                onClick={() => void cancelAdopt()}
              >
                {adoptCancelling ? (
                  <>
                    <span className="adopt-spinner" aria-hidden="true" />
                    {t("正在中止…")}
                  </>
                ) : (
                  t("中止")
                )}
              </button>
            ) : null}
          </div>
          {adoptError ? <p className="hint-inline err">{adoptError}</p> : null}
          {adoptStatus && (adoptRunning || adoptStatus.finished_at) ? (
            <>
              <div className="toolbar adopt-stats">
                <span className="badge accent">
                  {t("阶段 {phase}", { phase: adoptPhaseLabel(adoptStatus.phase, t) })}
                </span>
                <span className="badge mono">
                  {adoptStatus.processed}/{adoptStatus.total}
                </span>
                <span className="badge ok">{t("新增 {n}", { n: adoptStatus.adopted })}</span>
                <span className="badge">{t("跳过 {n}", { n: adoptStatus.skipped })}</span>
                <span className="badge">
                  {t("含 DOI {n}", { n: adoptStatus.with_doi })}
                </span>
                <span className="badge">
                  {t("已补全 {n}", { n: adoptStatus.enriched })}
                </span>
                {adoptStatus.corrupt ? (
                  <span className="badge warn">
                    {t("异常 {n}", { n: adoptStatus.corrupt })}
                  </span>
                ) : null}
                {adoptStatus.cancelled && !adoptRunning ? (
                  <span className="badge warn">{t("已中止")}</span>
                ) : null}
                {adoptCancelling ? (
                  <span
                    className="badge warn adopt-cancelling-badge"
                    role="status"
                    aria-live="polite"
                  >
                    {t("正在中止…")}
                  </span>
                ) : null}
                {adoptStatus.openalex_quota_exhausted ? (
                  <span
                    className="badge warn"
                    title={openAlexSourceHint(adoptStatus.sources_used, t)}
                  >
                    {t("OpenAlex 额度已限流 · 免费源接力")}
                  </span>
                ) : null}
                <span className="spacer" />
                {adoptRunning && !adoptCancelling ? (
                  <span className="hint-inline mono">
                    {t("已用 {elapsed}", { elapsed: formatDuration(adoptStatus.elapsed_ms) })}
                    {adoptEta !== null && adoptEta !== undefined
                      ? ` · ${t("预计剩余 {eta}", { eta: formatDuration(adoptEta) })}`
                      : ""}
                  </span>
                ) : null}
                {adoptCancelling ? (
                  <span
                    className="hint-inline adopt-cancel-hint"
                    role="status"
                    aria-live="polite"
                  >
                    {t(
                      "正在中止：等待当前网络请求/批次安全落盘后停止（已等待 {secs}s，已入库条目不会丢失）",
                      { secs: adoptCancelSecs },
                    )}
                  </span>
                ) : null}
              </div>
              {/* percent 为 null 时画不确定波纹条——它必须与「停在 0%」不同。 */}
              <div
                className={`progress task-bar-track${
                  adoptPercent === null && adoptRunning ? " is-indeterminate" : ""
                }${adoptCancelling ? " is-cancelling" : ""}`}
                title={adoptPercent === null ? t("计数中") : `${adoptPercent}%`}
              >
                <div
                  className="progress-fill"
                  style={adoptPercent === null
                    ? { width: "38%" }
                    : { width: `${Math.max(0, Math.min(100, adoptPercent))}%` }}
                />
              </div>
              {adoptRunning && adoptCurrent ? (
                <p className="hint-inline mono ellip" title={adoptCurrent}>
                  {adoptCurrent}
                </p>
              ) : null}
              {adoptStatus.error ? (
                <p className="hint-inline err">{t("入库失败：{code}", { code: adoptStatus.error })}</p>
              ) : null}
              {!adoptRunning && adoptStatus.report_path ? (
                <div className="toolbar">
                  <span className="hint-inline mono ellip" title={adoptStatus.report_path}>
                    {t("体检报告")}：{adoptReportName}
                  </span>
                  <span className="spacer" />
                  <button
                    className="icon-btn"
                    title={t("复制报告路径")}
                    onClick={() => void copy(adoptStatus.report_path, t("报告路径"))}
                  >
                    <Copy size={13} />
                  </button>
                </div>
              ) : null}
            </>
          ) : (
            <p className="empty-note">{t("原地扫描：只读文件，只写数据库与体检报告")}</p>
          )}
        </div>
      ) : null}
    </div>
  );
}
