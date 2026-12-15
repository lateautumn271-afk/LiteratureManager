/**
 * Wave 50B-2：输入卡的两个形态。
 *
 * 折叠态是一条 36px 的摘要行（「已解析 · N 条」+「展开输入」+「清空」），展开态是
 * 命令条 + 暂存区 + 文本框 + 活进度条。两个形态共用同一份 props：折叠时用不到的
 * 字段只是没被读到，不额外拆第二套接口。
 *
 * `activityBar` 由入口壳渲染好再传进来——`tests/test_v30_polish3.py` 逐字断言入口
 * 文件里同时有 `from "../components/ActivityBar"` 与 `<ActivityBar`，所以渲染点必须
 * 留在入口那一层。
 */
import type { ReactNode } from "react";import {
  ChevronDown,
  CircleHelp,
  ClipboardPaste,
  Download,
  FileText,
  FolderOpen,
  Pause,
  Play,
  RefreshCw,
  SearchCheck,
  Settings2,
  Square,
  Upload,
  X,
} from "lucide-react";
import PopoverMenu from "../../components/PopoverMenu";
import { formatDuration } from "../../components/TaskProgressBar";
import { playSound } from "../../sound";
import type {
  DiscoverPayload,
  DiscoverTaskSnapshot,
  DiscoveryCandidatesPayload,
  GrobidStatus,
  SettingsSection,
} from "../../types";
import {
  DISCOVER_ACCEPT,
  baseName,
  cleanPath,
  fileKey,
  looksLikePath,
  type T,
} from "./constants";

export interface DiscoverInputPanelProps {
  t: T;
  /** 入口壳渲染好的 `<ActivityBar>`（忙碌且不在跑任务时才非空）。 */
  activityBar: ReactNode;
  live: boolean;
  busy: boolean;
  hasLocalInput: boolean;
  stageText: string;
  stagedCount: number;
  files: File[];
  paths: string[];
  folder: string;
  recursive: boolean;
  setRecursive: (value: boolean) => void;
  pathDraft: string;
  setPathDraft: (value: string) => void;
  capNotice: string;
  text: string;
  setText: (value: string) => void;
  inputRef: { current: HTMLInputElement | null };
  stageFiles: (incoming: File[]) => void;
  stagePaths: (incoming: string[]) => void;
  removeFile: (index: number) => void;
  removePath: (index: number) => void;
  setFolder: (value: string) => void;
  pickFolder: () => Promise<void>;
  commitPathDraft: () => void;
  pasteClipboard: () => Promise<void>;
  parse: () => Promise<void>;
  clearAll: () => void;
  setInputCollapsed: (value: boolean) => void;
  error: string;
  useGrobid: boolean;
  setUseGrobid: (updater: (value: boolean) => boolean) => void;
  offline: boolean;
  setOffline: (updater: (value: boolean) => boolean) => void;
  autoAdjudicate: boolean;
  setAutoAdjudicate: (updater: (value: boolean) => boolean) => void;
  optionsActive: boolean;
  grobidStatus: GrobidStatus | null;
  grobidDot: string;
  grobidOffline: boolean;
  grobidWarming: boolean;
  probeGrobid: () => Promise<GrobidStatus | null>;
  startGrobidManually: () => Promise<void>;
  onOpenSettings: (section: SettingsSection) => void;
  onOpenHelp: (anchor: string) => void;
  candidates: DiscoveryCandidatesPayload | null;
  candidateBusy: boolean;
  candidateNotice: string;
  checkCandidates: () => Promise<void>;
  loadCandidates: () => void;
  task: DiscoverTaskSnapshot | null;
  paused: boolean;
  stopping: boolean;
  extracting: boolean;
  fileIndex: number;
  fileTotal: number;
  fileName: string;
  refDone: number;
  refTotal: number;
  livePercent: number;
  metaNumber: (key: string) => number;
  togglePause: () => Promise<void>;
  abortTask: () => Promise<void>;
  runNotice: string;
  runTone: "ok" | "warn";
  setRunNotice: (value: string) => void;
  failures: { name: string; error: string }[];
  result: DiscoverPayload | null;
  counts: { total: number; confirmed: number; review: number; not_found: number };
}

export function DiscoverInputSummary(props: DiscoverInputPanelProps) {
  const { t, result, counts, failures, runTone, runNotice, setInputCollapsed, clearAll } = props;
  return (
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
}

export function DiscoverInputExpanded(props: DiscoverInputPanelProps) {
  const {
    t, activityBar, live, hasLocalInput, stagedCount, files, paths, folder, recursive,
    setRecursive, pathDraft, setPathDraft, capNotice, text, setText, inputRef, stageFiles,
    stagePaths, removeFile, removePath, setFolder, pickFolder, commitPathDraft,
    pasteClipboard, parse, clearAll, error, useGrobid, setUseGrobid, offline, setOffline,
    autoAdjudicate, setAutoAdjudicate, optionsActive, grobidStatus, grobidDot,
    grobidOffline, grobidWarming, probeGrobid, startGrobidManually, onOpenSettings,
    onOpenHelp, candidates, candidateBusy, candidateNotice, checkCandidates, loadCandidates,
    task, paused, stopping, extracting, fileIndex, fileTotal, fileName, refDone, refTotal,
    livePercent, metaNumber, togglePause, abortTask, runNotice, runTone, setRunNotice,
    failures,
  } = props;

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

  return (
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
      ) : activityBar}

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
}
