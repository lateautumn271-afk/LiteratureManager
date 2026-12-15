/**
 * Wave 50B-1：「目标库与控制」模块节点。
 *
 * 纯展示：state 与回调一律由入口壳传入，这里不持有 state、不起 effect。
 */
import {
  Play,
  RefreshCw,
  Sparkles,
  Square,
} from "lucide-react";
import type { BibRecordDict, LibraryEntry, SessionQueueHandoff } from "../../types";
import type { T } from "./constants";

export interface ControlPanelProps {
  t: T;
  libraryCount: number;
  libraries: LibraryEntry[];
  libraryId: string;
  setLibraryId: (id: string) => void;
  libraryGate: "" | "start" | "import";
  setLibraryGate: (gate: "" | "start" | "import") => void;
  sessionQueue: SessionQueueHandoff | null;
  queue: BibRecordDict[];
  queuedCount: number;
  error: string;
  running: boolean;
  busy: string;
  start: (override?: string) => Promise<unknown>;
  stop: () => Promise<unknown>;
  refreshAll: () => Promise<unknown>;
  runImport: (override?: string) => Promise<unknown>;
  onOpenLibrary: () => void;
  onOpenHelp: (anchor: string) => void;
}

export default function ControlPanel({
  t,
  libraryCount,
  libraries,
  libraryId,
  setLibraryId,
  libraryGate,
  setLibraryGate,
  sessionQueue,
  queue,
  queuedCount,
  error,
  running,
  busy,
  start,
  stop,
  refreshAll,
  runImport,
  onOpenLibrary,
  onOpenHelp,
}: ControlPanelProps) {
  return (
    <div className="card">
      {libraryCount === 0 ? (
        <div className="onboard-strip">
          <Sparkles size={13} />
          <span>{t("还没有文献库：先建一个目标库，下载才能归档进去")}</span>
          <span className="spacer" />
          <button className="btn tiny" onClick={onOpenLibrary}>
            {t("先去文献库")}
          </button>
          <button className="btn tiny subtle" onClick={() => onOpenHelp("quick-start")}>
            {t("查看快速上手")}
          </button>
        </div>
      ) : null}
      <div className="cmd-bar">
        <select
          className={`input select${libraryId ? "" : " is-empty"}`}
          value={libraryId}
          onChange={(event) => {
            setLibraryId(event.target.value);
            if (event.target.value) setLibraryGate("");
          }}
          title={t("目标库")}
        >
          {/* V4.3.1-W43B：占位项永远存在——目标库默认是空的，绝不默默选中第一个。 */}
          <option value="">{t("请选择目标文献库…")}</option>
          {libraries.map((library) => (
            <option key={library.id} value={library.id}>
              {library.name}
            </option>
          ))}
        </select>
        <span className={`badge${sessionQueue ? " accent" : queue.length ? " accent" : ""}`}>
          {queuedCount ? t("{n} 条待下载", { n: queuedCount }) : t("无待下载")}
        </span>
        <span className="spacer" />
        {error ? <span className="cmd-meta is-warn ellip" title={error}>{error}</span> : null}
        <button
          className="btn primary"
          disabled={running || busy === "start" || !queuedCount}
          onClick={() => void start()}
        >
          <Play size={13} /> {t("开始下载")}
        </button>
        <button className="btn" disabled={!running} onClick={() => void stop()}>
          <Square size={13} /> {t("暂停")}
        </button>
        <button
          className="cmd-trigger"
          disabled={busy === "refresh"}
          title={t("刷新")}
          onClick={() => void refreshAll()}
        >
          <RefreshCw size={13} /> {t("刷新")}
        </button>
      </div>

      {/* V4.3.1-W43B：未选目标库时的引导闸门。
          提交被拦下之后不丢上下文：选好库直接续跑刚才那个动作。 */}
      {libraryGate ? (
        <div className="library-gate" role="alert">
          <div className="library-gate-head">
            <span className="badge warn">{t("先选目标文献库")}</span>
            <span>
              {libraryGate === "start"
                ? t("这批文献要下到哪个库？选好之后直接开始下载。")
                : t("这批 PDF 要归档到哪个库？选好之后直接批量校验归档。")}
            </span>
            <span className="spacer" />
            <button className="btn tiny subtle" onClick={() => setLibraryGate("")}>
              {t("取消")}
            </button>
          </div>
          <div className="library-gate-list">
            {libraries.map((library) => (
              <button
                key={library.id}
                className="btn tiny"
                onClick={() => {
                  setLibraryId(library.id);
                  setLibraryGate("");
                  if (libraryGate === "start") void start(library.id);
                  else void runImport(library.id);
                }}
              >
                {library.name}
              </button>
            ))}
          </div>
        </div>
      ) : null}
    </div>
  );
}
