import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Copy } from "lucide-react";
import { api, clearPipelineCheckpoint, getPipelineCheckpoint, resumePipelineCheckpoint, wsUrl } from "../api";
import ActivityBar from "../components/ActivityBar";
import { ContextMenu, copyText, useContextMenu } from "../components/ContextMenu";
import { useLayoutSlot } from "../components/LayoutRegistry";
import ModuleGrid, { type GridHandle } from "../components/ModuleGrid";
import MigrateLibraryModal from "../components/MigrateLibraryModal";
import VirtualRows from "../components/VirtualRows";
import { playSound } from "../sound";
import type {
  BibRecordDict,
  LibraryEntry,
  PipelineCheckpoint,
  PipelineSnapshot,
  SessionQueueHandoff,
  Stage3DismissPayload,
  Stage3ExportPayload,
  Stage3ImportPayload,
  Stage3Payload,
  Stage3ResumePayload,
} from "../types";
import { useT } from "../i18n";
import { CNKI_STEP_LABEL, PRESETS, failureCodes, failureRows } from "./acquire/constants";
import { IdentifierCell } from "./acquire/IdentifierCell";
import { QueuePreviewCard } from "./acquire/QueuePreviewCard";
import { useQueueDois } from "./acquire/useQueueDois";
import { useSessionPreview } from "./acquire/useSessionPreview";
import { useTempCache } from "./acquire/useTempCache";
import { useStage3Cnki } from "./acquire/useStage3Cnki";
import { useStage3Menus } from "./acquire/useStage3Menus";
import ControlPanel from "./acquire/ControlPanel";
import Stage2Panel from "./acquire/Stage2Panel";
import Stage3Panel from "./acquire/Stage3Panel";
import useMultiSelect from "../hooks/useMultiSelect";
import { isCnkiCandidateItem } from "../lib/workKey";

interface Props {
  queue: BibRecordDict[];
  /** V4.3-W34：会话队列（与 `queue` 互斥，App 保证同一时刻只有一个非空）。 */
  sessionQueue: SessionQueueHandoff | null;
  /** 两种队列的合计条数：会话队列用服务端 `totalCount`，不是预览行数。 */
  queuedCount: number;
  onConsumed: () => void;
  onRemoveQueued: (index: number) => void;
  /** 会话队列按 `row_id` 移出：App 改的是 `selection`，不是内存数组。 */
  onRemoveSessionRow: (rowId: string) => void;
  /** 「加载更多预览」拉回来的行交给 App 统一持有，去重也在那儿做。 */
  onAppendSessionPreview: (rows: BibRecordDict[]) => void;
  onClearQueue: () => void;
  onSendPrompt: (prompt: string) => Promise<void>;
  onNotice: (text: string) => void;
  onOverviewRefresh: () => void;
  libraryCount: number;
  onOpenLibrary: () => void;
  onOpenHelp: (anchor: string) => void;
  /**
   * V4.3.1-W43B：**下载目标文献库**由 App 统一持有。
   *
   * 「发现与导入」的「送入下载队列」与本页的「开始下载」都要用到它，两页各存一份
   * 必然漂移。默认是空串 `""`——绝不默默选中第一个库，那正是"下错库"的根因。
   */
  targetLibraryId: string;
  onTargetLibraryChange: (id: string) => void;
  /** 文献库清单版本号：库增删改后由 App 递增，驱动下拉框与闸门重拉库列表。 */
  librariesVersion?: number;
}



export interface SessionQueuePreviewProps {
  handoff: SessionQueueHandoff;
  onCopyDois: () => void;
  onRemoveRow: (rowId: string) => void;
  onClearQueue: () => void;
  onLoadMore: () => void;
  loadingMore: boolean;
  /** 服务端还有没有可预览的行：拉到底之后按钮就该老实停住，而不是点了没反应。 */
  canLoadMore: boolean;
}

export const SessionQueuePreviewCard = memo(function SessionQueuePreviewCard({
  handoff,
  onCopyDois,
  onRemoveRow,
  onClearQueue,
  onLoadMore,
  loadingMore,
  canLoadMore,
}: SessionQueuePreviewProps) {
  const t = useT();
  const wrapRef = useRef<HTMLDivElement>(null);
  const rows = handoff.previewRows;
  const shown = rows.length;
  const hasMore = handoff.totalCount > shown;
  return (
    <div className="queue-preview" data-testid="download-queue">
      <div className="queue-head">
        <span className="card-title">{t("待下载队列（{n} 条）", { n: handoff.totalCount })}</span>
        <span className="queue-hint">
          {t("已就绪，点击上方「开始下载」启动 Stage-2 自动下载")}
        </span>
        <span className="spacer" />
        <button
          className="btn"
          disabled={!handoff.totalCount}
          title={t("复制 DOI 列表")}
          onClick={onCopyDois}
        >
          <Copy size={13} /> {t("复制 DOI")}
        </button>
        <button className="btn" onClick={onClearQueue}>
          {t("清空队列")}
        </button>
      </div>
      <div className="table-wrap" ref={wrapRef}>
        <table className="table">
          <thead>
            <tr>
              <th>DOI</th>
              <th>{t("标题")}</th>
              <th className="c-year">{t("年份")}</th>
              <th className="c-act" aria-label={t("移除")} />
            </tr>
          </thead>
          <tbody>
            <VirtualRows
              items={rows}
              scrollContainerRef={wrapRef}
              colSpan={4}
              rowHeight={36}
              renderRow={(record) => (
                <tr key={String(record.row_id ?? record.doi ?? record.work_key ?? "row")}>
                  <td className="mono ellip" title={record.doi ?? record.work_key ?? ""}>
                    <IdentifierCell value={record.doi} record={record} t={t} />
                  </td>
                  <td className="ellip c-title" title={record.title ?? record.raw_citation ?? ""}>
                    {record.title || record.raw_citation || "—"}
                  </td>
                  <td className="c-year mono">{record.year ?? "—"}</td>
                  <td className="c-act">
                    <button
                      className="queue-remove"
                      title={t("从队列移除")}
                      aria-label={t("移除 {target}", { target: record.doi ?? t("该条") })}
                      onClick={() => onRemoveRow(String(record.row_id ?? ""))}
                    >
                      ×
                    </button>
                  </td>
                </tr>
              )}
            />
          </tbody>
        </table>
      </div>
      {hasMore ? (
        <div className="cmd-bar">
          <span className="hint-inline">
            {t("已预览 {shown} / 共 {total} 条", { shown, total: handoff.totalCount })}
          </span>
          <span className="spacer" />
          <button
            className="btn tiny"
            disabled={loadingMore || !canLoadMore}
            onClick={onLoadMore}
          >
            {loadingMore ? t("处理中…") : t("加载更多预览")}
          </button>
        </div>
      ) : null}
    </div>
  );
});

export default function AcquirePage(props: Props) {
  const t = useT();
  const { queue, sessionQueue, queuedCount, onConsumed, onRemoveQueued, onRemoveSessionRow,
    onAppendSessionPreview, onClearQueue, onSendPrompt, onNotice, onOverviewRefresh,
    libraryCount, onOpenLibrary, onOpenHelp, targetLibraryId, onTargetLibraryChange,
    librariesVersion = 0 } = props;
  const libraryId = targetLibraryId;
  const setLibraryId = onTargetLibraryChange;

  /** 预设只存中文键，渲染时过 t()。 */
  const presets = PRESETS.map((preset) => ({
    ...preset,
    label: t(preset.label),
    hint: preset.hint ? t(preset.hint) : undefined,
  }));

  /* V4.0-W27：布局入口从"独占一行的 均衡 ▾"搬进「更多工具 ▾」。
     V4.0.1（Wave 28）：再搬一次——四页统一由顶栏的「⊞ 布局」提供。 */
  const gridRef = useRef<GridHandle>(null);
  const [gridPreset, setGridPreset] = useState("balanced");
  useLayoutSlot({
    page: "download",
    presets,
    presetId: gridPreset,
    choose: (id) => {
      const preset = presets.find((item) => item.id === id);
      if (preset) gridRef.current?.choosePreset(preset.id);
    },
    // V4.3.2-W47B：把编辑态入口交回顶栏——`hideBar` 之后它是唯一入口。
    edit: () => gridRef.current?.startEdit(),
  });

  const { queueDois, copyQueueDois } = useQueueDois({ t, onNotice, queue, sessionQueue });
  const [libraries, setLibraries] = useState<LibraryEntry[]>([]);
  /** V4.3.1-W43B：未选目标库时的引导闸门。记住用户刚才点的是哪个动作，选完直接续跑。 */
  const [libraryGate, setLibraryGate] = useState<"" | "start" | "import">("");
  const [snapshot, setSnapshot] = useState<PipelineSnapshot | null>(null);
  const [stage3, setStage3] = useState<Stage3Payload | null>(null);
  const [exported, setExported] = useState<Stage3ExportPayload | null>(null);
  const [imported, setImported] = useState<Stage3ImportPayload | null>(null);
  const [allowSinglePage, setAllowSinglePage] = useState(false);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [oneStep, setOneStep] = useState(0);
  const [publisherFilter, setPublisherFilter] = useState("");
  /* V3.6-W25: 待补齐清单是要能「收尾」的。选中的是 `job_item_id`（稳定行 id），
     不是数组下标——移除一行之后下标全会错位。
     V4.3.1-W43B：选择本身交给全域统一的 `useMultiSelect`（Shift 区间 + 刷选），
     见 `selectableIds` 下方。 */
  const [dismissBusy, setDismissBusy] = useState(false);
  /* 「清空未完成」的两步确认状态只活在这个组件里：不用 `window.confirm`，因为
     它在打包后的 WebView 里会阻塞渲染线程，弹窗背后的页面看起来像死机。 */
  const [confirmClear, setConfirmClear] = useState(false);
  /* V4.2-W31B：Stage-2 逐源诊断的展开态。键是 `doi#index` 而不是 doi 本身——
     同一个 DOI 可能在一次作业里出现两次（下标不同），只按 doi 记会一起展开。 */
  const [openDiag, setOpenDiag] = useState<Set<string>>(new Set());
  /* V4.3-W40B：跨重启断点。它是**服务端文件**上的状态，不是本次会话的内存，
     所以只在挂载与"这一轮不再跑了"时拉一次——每次进度推送都拉等于白烧一个往返。 */
  const [checkpoint, setCheckpoint] = useState<PipelineCheckpoint | null>(null);
  const [checkpointBusy, setCheckpointBusy] = useState("");
  /** V4.3.1-W43B：迁错库的事后补救——按本批 `job_id` 生成迁移计划。 */
  const [migrateJobId, setMigrateJobId] = useState<number | null>(null);
  const { menu, openMenu, closeMenu } = useContextMenu();
  const { previewBusy, previewMore, loadMorePreview } = useSessionPreview({
    t, setError, sessionQueue, onAppendSessionPreview,
  });

  const running = snapshot?.state === "RUNNING" || snapshot?.state === "STOPPING";

  const { tempStatus, cleaningTemp, cleanTemp } = useTempCache({
    t, onNotice, snapshot, checkpoint,
  });

  const loadLibraries = useCallback(async () => {
    try {
      const payload = await api.get<{ ok: boolean; libraries: LibraryEntry[]; busy?: boolean }>(
        "/api/libraries",
      );
      setLibraries(payload.libraries);
      /* V4.3.1-W43B：这里**不再**自动选中第一个库。目标库是"这次要下到哪儿"的
         决定，默认替用户选一个就等于替他决定了——而选错的后果是整批文献落到别的库。 */
    } catch {
      /* a Stage-2 run owns the DB; the websocket still shows progress */
    }
  }, []);

  const loadStatus = useCallback(async () => {
    try {
      setSnapshot(await api.get<PipelineSnapshot>("/api/pipeline/status"));
    } catch {
      /* ignore: the socket carries the authoritative stream */
    }
  }, []);

  const loadStage3 = useCallback(async () => {
    try {
      setStage3(await api.get<Stage3Payload>("/api/stage3/unresolved?job_id=latest"));
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t("读取未完成清单失败"));
    }
  }, []);

  /* V4.3-W40B：断点摘要。没有断点是正常状态（`has_checkpoint: false`），不是错误。 */
  const loadCheckpoint = useCallback(async () => {
    try {
      const payload = await getPipelineCheckpoint();
      setCheckpoint(payload.has_checkpoint ? payload.checkpoint : null);
    } catch {
      /* 读不到就当没有：横幅消失比显示一条假信息安全 */
    }
  }, []);

  useEffect(() => {
    void loadStatus();
    void loadStage3();
    void loadCheckpoint();
  }, [loadStatus, loadStage3, loadCheckpoint]);

  /* 文献库清单：首次挂载与库增删改（`librariesVersion` 变化）时重拉——页面全程
     挂载，只在首次拉一次会让新登记的库永远不出现在下拉框与闸门里。 */
  useEffect(() => {
    void loadLibraries();
  }, [librariesVersion, loadLibraries]);

  useEffect(() => {
    let alive = true;
    let socket: WebSocket | null = null;
    let timer: number | undefined;

    const connect = () => {
      if (!alive) return;
      socket = new WebSocket(wsUrl("/ws/pipeline"));
      socket.onmessage = (event) => {
        try {
          const message = JSON.parse(String(event.data)) as {
            type: string;
            snapshot?: PipelineSnapshot;
            progress?: PipelineSnapshot["progress"];
            counts?: Record<string, number>;
            state?: string;
            job_id?: number | null;
            /** V4.4-W48B：实时帧的人话详情（预取阶段就靠它）。 */
            detail?: string;
          };
          if (message.type === "snapshot" && message.snapshot) {
            setSnapshot(message.snapshot);
          } else if (message.type === "progress") {
            setSnapshot((current) =>
              current
                ? {
                    ...current,
                    state: (message.state as PipelineSnapshot["state"]) ?? current.state,
                    job_id: message.job_id ?? current.job_id,
                    progress: message.progress ?? current.progress,
                    counts: message.counts ?? current.counts,
                    /* 预取进度只走帧里的 `detail`；丢了它，界面就只会显示
                       "正在自动下载（0/500）"，看起来像卡死在首条。 */
                    stage: message.progress?.stage ?? current.stage,
                    detail: message.detail ?? current.detail,
                  }
                : current,
            );
          } else if ((message.type === "done" || message.type === "error") && message.snapshot) {
            setSnapshot(message.snapshot);
            void loadStage3();
            void loadLibraries();
            /* 这一轮结束了：断点要么被服务端清掉，要么正好是"还剩多少"的新答案。 */
            void loadCheckpoint();
            onOverviewRefresh();
          }
        } catch {
          /* ignore malformed frames */
        }
      };
      socket.onclose = () => {
        if (alive) timer = window.setTimeout(connect, 400);
      };
    };

    connect();
    return () => {
      alive = false;
      if (timer) clearTimeout(timer);
      socket?.close();
    };
  }, [loadLibraries, loadStage3, loadCheckpoint, onOverviewRefresh]);

  /* 状态一离开"在跑"，断点就是界面该说的话：暂停（配额用尽）、出错、跑完，
     三种都要立刻知道"还剩多少条"。 */
  useEffect(() => {
    if (running) return;
    void loadCheckpoint();
  }, [running, snapshot?.state, loadCheckpoint]);

  /**
   * V4.3.1-W43B：这一批跑完就把目标库清空。
   *
   * 下一批通常是另一件事——沿用上一批的库正是"下错库"最常见的路径。清空之后
   * 下拉框显示占位文案，用户必须自己再选一次，代价是一次点击。
   */
  useEffect(() => {
    if (snapshot?.state !== "DONE") return;
    onTargetLibraryChange("");
    setLibraryGate("");
  }, [snapshot?.state, onTargetLibraryChange]);


  /**
   * `override` 是给「引导闸门」用的：用户刚在闸门里点了某个库，此刻 state 还没
   * 重新渲染，直接读 `libraryId` 拿到的还是空串——那就又会被拦一次。
   */
  const start = useCallback(async (override?: string) => {
    if (!queuedCount) {
      setError(t("队列为空：先到「发现与导入」勾选已确认条目"));
      return;
    }
    const target = override ?? libraryId;
    if (!target) {
      /* 不直接报错完事：打开引导闸门，选好库之后一键续跑。 */
      setLibraryGate("start");
      setError("");
      // 兜底：库可能是经 CLI / MCP 在外部登记的，打开闸门时顺手重拉一次清单。
      void loadLibraries();
      return;
    }
    setLibraryGate("");
    setBusy("start");
    setError("");
    try {
      if (sessionQueue) {
        /* V4.3-W34：零 413 的主通道。请求体只有 `session_id + selection`（几百字节
         * 到几 KB），完整记录由 Stage-2 按选择集从 `sessions.sqlite3` 里取——
         * 1,590 条也好、10,000 条也好，都不会撞上请求体大小上限。 */
        await api.post("/api/pipeline/start", {
          library_id: target,
          session_id: sessionQueue.session_id,
          selection: sessionQueue.selection,
          allow_network: true,
        });
      } else {
        await api.post("/api/pipeline/start", {
          library_id: target,
          records: queue,
          allow_network: true,
        });
      }
      playSound("tap");
      onConsumed();
      await loadStatus();
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("启动失败"));
    } finally {
      setBusy("");
    }
  }, [queue, sessionQueue, queuedCount, libraryId, onConsumed, loadStatus, loadLibraries, t]);

  const stop = useCallback(async () => {
    setBusy("stop");
    playSound("tap");
    try {
      await api.post("/api/pipeline/stop");
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("暂停失败"));
    } finally {
      setBusy("");
    }
  }, []);

  const refreshAll = useCallback(async () => {
    setBusy("refresh");
    try {
      await Promise.all([loadLibraries(), loadStatus(), loadStage3(), loadCheckpoint()]);
      onOverviewRefresh();
    } finally {
      setBusy("");
    }
  }, [loadLibraries, loadStatus, loadStage3, loadCheckpoint, onOverviewRefresh]);

  /* V4.3-W40B：断点续跑的两个动作。续跑只重排**剩余**条目——已经跑完的结果
     一个字节都不会重跑；放弃也只删断点文件，不删任何记录。 */
  const resumeCheckpoint = useCallback(async () => {
    setCheckpointBusy("resume");
    setError("");
    try {
      await resumePipelineCheckpoint();
      playSound("tap");
      setCheckpoint(null);
      await loadStatus();
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("续跑失败"));
    } finally {
      setCheckpointBusy("");
    }
  }, [loadStatus]);

  const dropCheckpoint = useCallback(async () => {
    setCheckpointBusy("clear");
    setError("");
    try {
      await clearPipelineCheckpoint();
      playSound("tap");
      setCheckpoint(null);
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("放弃断点失败"));
    } finally {
      setCheckpointBusy("");
    }
  }, []);


  const launchChrome = useCallback(async (): Promise<boolean> => {
    setBusy("chrome");
    setError("");
    try {
      const payload = await api.post<{
        ok: boolean;
        already_running: boolean;
        port: number;
        mode?: string;
        browser_family?: string;
        waited_ms?: number;
      }>("/api/stage3/launch-chrome", {});
      const family = payload.browser_family === "edge" ? "Edge" : "Chrome";
      onNotice(
        payload.already_running
          ? t("{family} :{port} 在线", { family, port: payload.port })
          : t("{family} :{port} 已就绪", { family, port: payload.port }),
      );
      await loadStage3();
      return true;
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : t("启动 Chrome 失败");
      setError(message);
      onNotice(t("启动浏览器失败：{msg}", { msg: message }));
      return false;
    } finally {
      setBusy("");
    }
  }, [loadStage3, onNotice]);

  const exportManifest = useCallback(async (): Promise<Stage3ExportPayload | null> => {
    setBusy("export");
    try {
      const payload = await api.post<Stage3ExportPayload>("/api/stage3/export", {});
      setExported(payload);
      await loadStage3();
      return payload;
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t("导出失败"));
      return null;
    } finally {
      setBusy("");
    }
  }, [loadStage3]);

  const oneClick = useCallback(async () => {
    setBusy("oneclick");
    setError("");
    setOneStep(1);
    try {
      // No Chrome, no point writing a prompt that tells it to drive a port
      // nothing is listening on — stop here and say why.
      if (!(await launchChrome())) return;
      setOneStep(2);
      const payload = await exportManifest();
      if (!payload) return;
      setOneStep(3);
      setBusy("oneclick");
      onNotice(t("等待终端就绪…"));
      await onSendPrompt(payload.prompt);
      playSound("success");
      onNotice(t("提示词已送入终端 · {n} 条", { n: payload.unresolved_count }));
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : t("一键补齐失败");
      playSound("warn");
      setError(message);
      onNotice(t("一键补齐失败：{msg}", { msg: message }));
    } finally {
      setBusy("");
      setOneStep(0);
    }
  }, [launchChrome, exportManifest, onSendPrompt, onNotice]);

  const copyPrompt = useCallback(async () => {
    if (!exported?.prompt) return;
    const ok = await copyText(exported.prompt);
    if (ok) onNotice(t("提示词已复制"));
    else setError(t("剪贴板不可用"));
  }, [exported, onNotice]);

  /** 人工在 Chrome 里过完验证码/登录后，只要一句话就能让模型接着跑。
      这里不点 Chrome、不碰验证码——自动化到"再发一句提示词"为止。 */
  const runImport = useCallback(async (override?: string) => {
    const target = override ?? libraryId;
    if (!target) {
      setLibraryGate("import");
      setError("");
      void loadLibraries();
      return;
    }
    setLibraryGate("");
    setBusy("import");
    setError("");
    try {
      const payload = await api.post<Stage3ImportPayload>("/api/stage3/import", {
        library_id: target,
        move_processed: true,
        allow_single_page: allowSinglePage,
      });
      setImported(payload);
      const failures = failureRows(payload);
      playSound(failures.length ? "warn" : "success");
      onNotice(
        failures.length
          ? t("归档 {imported} 篇，{failed} 篇未通过（{codes}）", {
              imported: payload.imported, failed: failures.length, codes: failureCodes(failures, t),
            })
          : t("归档 {imported} 篇，全部通过", { imported: payload.imported }),
      );
      await Promise.all([loadStage3(), loadStatus()]);
      onOverviewRefresh();
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : t("批量归档失败");
      playSound("warn");
      setError(message);
      onNotice(t("批量校验归档失败：{msg}", { msg: message }));
    } finally {
      setBusy("");
    }
  }, [libraryId, allowSinglePage, loadStage3, loadStatus, loadLibraries, onOverviewRefresh, onNotice]);

  const focusChrome = useCallback(async () => {
    setBusy("focus");
    setError("");
    try {
      const payload = await api.post<{ ok: boolean; pid?: number; title?: string }>(
        "/api/stage3/focus-chrome",
        {},
      );
      onNotice(payload.title ? t("已置顶 · {title}", { title: payload.title }) : t("已置顶 Campus Chrome"));
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t("置顶失败"));
    } finally {
      setBusy("");
    }
  }, [onNotice]);

  const clearAttention = useCallback(async () => {
    try {
      await api.post("/api/stage3/attention/clear", {});
      await loadStage3();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t("清除提醒失败"));
    }
  }, [loadStage3]);

  /** 人工在 Chrome 里过完验证码/登录后，只要一句话就能让模型接着跑。
      这里不点 Chrome、不碰验证码——自动化到"再发一句提示词"为止。 */
  const resumePass2 = useCallback(async (publishers = "") => {
    setBusy("resume");
    setError("");
    try {
      const payload = await api.post<Stage3ResumePayload>("/api/stage3/resume", {
        publishers,
      });
      await onSendPrompt(payload.prompt);
      onNotice(t("已发送第二轮补齐提示词"));
      await clearAttention();
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : t("继续补齐失败");
      setError(message);
      onNotice(t("继续补齐失败：{msg}", { msg: message }));
    } finally {
      setBusy("");
    }
  }, [onSendPrompt, onNotice, clearAttention]);

  const {
    cnki,
    cnkiBusy,
    cnkiError,
    cnkiDiagOpen,
    setCnkiDiagOpen,
    cnkiState,
    startStage3Cnki,
    pauseStage3Cnki,
    resumeStage3Cnki,
    stopStage3Cnki,
  } = useStage3Cnki({
    t,
    setError,
    stage3JobId: stage3?.job_id ?? undefined,
    stage3LibraryId: stage3?.library_id ?? undefined,
    loadStage3,
  });

  const percent = snapshot?.progress.percent ?? 0;
  const counts = snapshot?.counts ?? {};
  const items = useMemo(() => (snapshot?.items ?? []).slice(-80).reverse(), [snapshot]);
  const stage3Items = stage3?.items ?? [];
  /** V4.4-W37B：待补齐清单里的知网候选——有它们（或任务正在跑）才给知网按钮。 */
  const cnkiCandidates = useMemo(
    () => stage3Items.filter((item) => isCnkiCandidateItem(item)),
    [stage3Items],
  );
  const publisherGroups = stage3?.publisher_groups ?? [];
  const attention = stage3?.attention ?? null;
  /* V4.3.1-W43B：知网控制面板的派生量。
     按钮可用性**严格**跟随后端的 `can_pause` / `can_resume` / `can_stop`——前端不自己
     推断状态机，否则"服务端说不能停、界面还能点"这种矛盾迟早出现。 */
  const cnkiCount = cnkiCandidates.length;
  const cnkiItems = cnki?.items ?? [];
  const cnkiTotal = cnki?.total ?? 0;
  const cnkiDone = cnki?.completed ?? 0;
  const cnkiPercent = cnkiTotal > 0
    ? Math.min(100, Math.round((cnkiDone / cnkiTotal) * 100))
    : 0;
  const cnkiStep = cnki?.current_step ?? "";
  const cnkiStepText = cnkiStep ? t(CNKI_STEP_LABEL[cnkiStep] ?? cnkiStep) : "";
  const cnkiCanPause = cnki?.can_pause === true;
  const cnkiCanResume = cnki?.can_resume === true;
  const cnkiCanStop = cnki?.can_stop === true;
  const cnkiRunning = cnkiState === "RUNNING";
  const cnkiFailedItems = cnkiItems.filter(
    (item) => item.status_key === "failed" || item.status_key === "paused_need_human",
  );
  /* V4.1-W29：主 CTA 的归属只看一个数——staging 里有没有已经落盘的 PDF。
     有就该归档，没有就该去补齐。放在这里而不是 JSX 里，是为了让它和上面几个
     派生值同处一屏，读者一眼看得见"这个按钮为什么是实心的"。 */
  const stagingPdfCount = stage3?.staging_pdf_count ?? 0;
  /* V4.2-W31B：整批败因分布。按数量降序——用户要的是"这批主要栽在哪"，不是
     字典序。空对象（后端恒定给 `{}`）时不渲染这一行。 */
  const failureBreakdown = useMemo(
    () =>
      Object.entries(snapshot?.failure_breakdown ?? {}).sort((a, b) => b[1] - a[1]),
    [snapshot],
  );
  const toggleDiag = useCallback((key: string) => {
    playSound("expand");
    setOpenDiag((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);
  /* 出版商过滤条：超过 5 个就把尾部的收进「更多来源 ▾」。平铺 12 个药丸会把
     Stage-3 的动作行挤成两行，而其中 8 个出版商用户一个季度也点不到一次。 */
  const PUBLISHER_INLINE = 4;
  const inlinePublishers = publisherGroups.slice(0, PUBLISHER_INLINE);
  const overflowPublishers = publisherGroups.slice(PUBLISHER_INLINE);
  const overflowActive = overflowPublishers.some(
    (group) => group.publisher_hint === publisherFilter,
  );
  const visibleItems = useMemo(
    () =>
      publisherFilter
        ? stage3Items.filter((item) => (item.publisher_hint ?? "unknown") === publisherFilter)
        : stage3Items,
    [stage3Items, publisherFilter],
  );

  /* ------------------------------------------------ V3.6-W25 放弃未完成 ---- */
  /* 口径只有一个：勾选/表头全选都作用在**当前筛选**上。表格为性能只渲染前 60
     行，所以表头复选框的 tooltip 会明确说出"当前筛选共 N 条"，避免"我明明只看到
     60 行却选了 300 条"这种意外。 */
  const selectableIds = useMemo(
    () =>
      visibleItems
        .map((item) => item.job_item_id)
        .filter((id): id is number => typeof id === "number" && Number.isFinite(id)),
    [visibleItems],
  );
  /* V4.3.1-W43B（Q5）：Stage-3 待补齐清单的多选统一走 `useMultiSelect`。
     Hook 用字符串 id（跨页通用），这里再转回数字——`job_item_id` 必须是数字才能
     发给 `dismiss`。 */
  const selectableKeys = useMemo(() => selectableIds.map((id) => String(id)), [selectableIds]);
  const stage3Select = useMultiSelect({ visibleIds: selectableKeys });
  const dismissSelected = useMemo(
    () => new Set(Array.from(stage3Select.selected, (key) => Number(key))),
    [stage3Select.selected],
  );
  const setDismissSelected = useCallback(
    (updater: Set<number> | ((current: Set<number>) => Set<number>)) => {
      const current = new Set(Array.from(stage3Select.selected, (key) => Number(key)));
      const next = typeof updater === "function" ? updater(current) : updater;
      stage3Select.setSelected(new Set(Array.from(next, (id) => String(id))));
    },
    [stage3Select],
  );
  const selectedVisible = useMemo(
    () => selectableIds.filter((id) => dismissSelected.has(id)),
    [selectableIds, dismissSelected],
  );
  const allVisibleSelected =
    selectableIds.length > 0 && selectedVisible.length === selectableIds.length;

  // 刷新/归档之后，已经不在这份清单里的 id 必须从选择里消失：留着一个不存在的
  // id，下一次点「移除已选」会得到一个"选中 3 条、只移除 1 条"的假数字。
  useEffect(() => {
    setDismissSelected((current) => {
      if (!current.size) return current;
      const live = new Set(selectableIds);
      const next = new Set(Array.from(current).filter((id) => live.has(id)));
      return next.size === current.size ? current : next;
    });
  }, [selectableIds]);

  const toggleDismissOne = useCallback((id: number, event?: { shiftKey: boolean }) => {
    setConfirmClear(false);
    stage3Select.handleItemClick(String(id), { shiftKey: Boolean(event?.shiftKey) });
  }, [stage3Select]);

  const toggleDismissAll = useCallback(() => {
    setConfirmClear(false);
    setDismissSelected((current) => {
      const next = new Set(current);
      if (selectableIds.every((id) => current.has(id))) {
        selectableIds.forEach((id) => next.delete(id));
      } else {
        selectableIds.forEach((id) => next.add(id));
      }
      return next;
    });
  }, [selectableIds]);

  /**
   * 放弃未完成条目。
   *
   * 只写 `job_items.state = 'SKIPPED'`——服务端不碰 `works`、不碰 `work_files`、
   * 不碰硬盘。列表与 `N 未完成` 徽章直接用响应里的新计数，所以界面上不会出现
   * "行没了但数字还没变"的中间态。
   */
  const dismissRows = useCallback(
    async (body: { job_item_ids?: number[]; dois?: string[]; dismiss_all?: boolean }) => {
      if (dismissBusy) return;
      setDismissBusy(true);
      setError("");
      try {
        const payload: Stage3DismissPayload = await api.dismissUnresolved({
          job_id: stage3?.job_id ?? "latest",
          ...body,
        });
        setStage3((current) =>
          current
            ? {
                ...current,
                job_id: payload.job_id ?? current.job_id,
                items: payload.items ?? current.items,
                unresolved_count: payload.unresolved_count,
                skipped_rows: payload.skipped_rows,
                total_items: payload.total_items ?? current.total_items,
                publisher_groups: payload.publisher_groups ?? current.publisher_groups,
              }
            : current,
        );
        // 被移除的行不可能还"选中"：不清空的话下一个动作会对着幽灵 id 发请求。
        const removed = new Set(payload.dismissed_ids ?? body.job_item_ids ?? []);
        setDismissSelected((current) =>
          new Set(Array.from(current).filter((id) => !removed.has(id))),
        );
        setConfirmClear(false);
        playSound("tap");
        onNotice(
          payload.dismissed
            ? t("已移除 {n} 条未完成 · 剩余 {m} 条", {
                n: payload.dismissed,
                m: payload.unresolved_count,
              })
            : t("没有可移除的条目（已归档或已移除的不受影响）"),
        );
      } catch (caught) {
        const message = caught instanceof Error ? caught.message : t("移除失败");
        playSound("warn");
        setError(message);
        onNotice(t("移除未完成条目失败：{msg}", { msg: message }));
      } finally {
        setDismissBusy(false);
      }
    },
    [dismissBusy, stage3?.job_id, onNotice, t],
  );

  const { unresolvedMenu } = useStage3Menus({
    t,
    onNotice,
    visibleItems,
    dismissSelected,
    selectedVisible,
    dismissRows,
  });

  const activityLabel =
    busy === "chrome"
      ? t("{step}启动 Chrome :{port} 并等待就绪…", {
              step: oneStep ? `${oneStep}/3 ` : "", port: stage3?.chrome_port ?? 9333,
            })
      : busy === "export"
        ? t("{step}导出未完成清单…", { step: oneStep ? `${oneStep}/3 ` : "" })
        : busy === "oneclick"
          ? t("3/3 等待 CodeBuddy 就绪并送入提示词…")
          : busy === "import"
            ? t("正在校验并归档 staging_browser 中的 PDF…")
            : busy === "resume"
              ? t("正在生成第二轮补齐提示词并送入终端…")
              : "";
  /**
   * V4.4-W48B：OpenAlex 预取窗口要**说人话**。
   *
   * 续跑大批量时后端先滑窗预取元数据，这一段时间 `progress.index` 停在断点处不动——
   * 界面如果还写"正在自动下载（0/500）"，用户只会以为卡死了。帧里的 `detail`
   * （"正在预取 OpenAlex 元数据（120/100）…"）优先；没有就退回一句固定文案。
   */
  const prefetching =
    snapshot?.state === "RUNNING"
    && (snapshot.stage === "PREFETCH"
      || snapshot.progress?.stage === "PREFETCH"
      || String(snapshot.detail ?? "").includes("预取"));
  const pipelineLabel =
    snapshot?.state === "STOPPING"
      ? t("正在停止 Stage-2…")
      : running
        ? prefetching
          ? snapshot?.detail || t("正在预取 OpenAlex 元数据…")
          : t("Stage-2 正在自动下载（{i}/{n}）…", {
              i: snapshot?.progress.index ?? 0, n: snapshot?.progress.total ?? 0,
            })
        : "";


  /* Wave 50B-1：两张队列预览卡由入口壳渲染、以 ReactNode 传给 Stage-2 面板。
     `test_v4_wave33b` 逐字断言入口文件里同时有
     `import VirtualRows from "../components/VirtualRows";` 与 `<VirtualRows`，
     而会话队列卡是这一页唯一的 VirtualRows 使用点。 */
  const queuePreview = sessionQueue ? (
    <SessionQueuePreviewCard
      handoff={sessionQueue}
      onCopyDois={() => void copyQueueDois()}
      onRemoveRow={onRemoveSessionRow}
      onClearQueue={onClearQueue}
      onLoadMore={() => void loadMorePreview()}
      loadingMore={previewBusy}
      canLoadMore={previewMore}
    />
  ) : queue.length ? (
    <QueuePreviewCard
      queue={queue}
      doisCount={queueDois.length}
      onCopyDois={() => void copyQueueDois()}
      onRemoveQueued={onRemoveQueued}
      onClearQueue={onClearQueue}
    />
  ) : null;

  /* Wave 50B-1：两条 ActivityBar 由入口壳渲染、以 ReactNode 传给子模块。
     `test_v30_polish3` 逐字断言入口文件里同时有 `from "../components/ActivityBar"`
     与 `<ActivityBar`，所以渲染点必须留在这一层。 */
  const pipelineBar = pipelineLabel ? <ActivityBar label={pipelineLabel} /> : null;
  const stage3Bar = activityLabel ? <ActivityBar label={activityLabel} stepKey={activityLabel} /> : null;
  return (
    <div className="page">
      {/* Single-Header Law：标题只在顶栏出现一次。这一页原来那句「下载与补齐」
          ＋ 三个徽章（队列条数 / 状态 / 作业号）全在页面里，等于把顶栏抄了一遍；
          现在它们各自回到该在的地方：条数进命令条，状态与作业号进进度卡。 */}
      <ModuleGrid
        ref={gridRef}
        page="download"
        hideBar
        presets={presets}
        onPresetChange={setGridPreset}
        modules={[
          {
            id: "control",
            title: t("目标库与控制"),
            minW: 4,
            minH: 1,
            node: (
              <ControlPanel
                t={t}
                libraryCount={libraryCount}
                libraries={libraries}
                libraryId={libraryId}
                setLibraryId={setLibraryId}
                libraryGate={libraryGate}
                setLibraryGate={setLibraryGate}
                sessionQueue={sessionQueue}
                queue={queue}
                queuedCount={queuedCount}
                error={error}
                running={running}
                busy={busy}
                start={start}
                stop={stop}
                refreshAll={refreshAll}
                runImport={runImport}
                onOpenLibrary={onOpenLibrary}
                onOpenHelp={onOpenHelp}
              />
            ),
          },
          {
            id: "stage2",
            title: t("自动下载进度"),
            minW: 4,
            minH: 1,
            /* V4.1-W29：空闲态的 Stage-2 只有一行进度条 + 一行统计，展开成
               240px 的空盒子纯属浪费。自适应高度让它按内容长：有队列表就长高，
               空闲就贴着 36px，Stage-3 直接跟上来。 */
            autoHeight: true,
            node: (
              <Stage2Panel
                t={t}
                snapshot={snapshot}
                running={running}
                percent={percent}
                counts={counts}
                items={items}
                pipelineBar={pipelineBar}
                queuePreview={queuePreview}
                openDiag={openDiag}
                toggleDiag={toggleDiag}
                checkpoint={checkpoint}
                checkpointBusy={checkpointBusy}
                resumeCheckpoint={resumeCheckpoint}
                dropCheckpoint={dropCheckpoint}
                tempStatus={tempStatus}
                cleaningTemp={cleaningTemp}
                cleanTemp={cleanTemp}
                failureBreakdown={failureBreakdown}
                setMigrateJobId={setMigrateJobId}
              />
            ),
          },
          {
            id: "stage3",
            title: t("校园网补齐"),
            minW: 4,
            minH: 2,
            node: (
              <Stage3Panel
                t={t}
                stage3={stage3}
                exported={exported}
                imported={imported}
                attention={attention}
                cnki={cnki}
                busy={busy}
                stage3Bar={stage3Bar}
                cnkiCandidates={cnkiCandidates}
                cnkiState={cnkiState}
                cnkiTotal={cnkiTotal}
                cnkiDone={cnkiDone}
                cnkiPercent={cnkiPercent}
                cnkiStepText={cnkiStepText}
                cnkiBusy={cnkiBusy}
                cnkiError={cnkiError}
                cnkiCanPause={cnkiCanPause}
                cnkiCanResume={cnkiCanResume}
                cnkiCanStop={cnkiCanStop}
                cnkiItems={cnkiItems}
                cnkiFailedItems={cnkiFailedItems}
                cnkiDiagOpen={cnkiDiagOpen}
                setCnkiDiagOpen={setCnkiDiagOpen}
                stagingPdfCount={stagingPdfCount}
                cnkiCount={cnkiCount}
                cnkiRunning={cnkiRunning}
                allowSinglePage={allowSinglePage}
                setAllowSinglePage={setAllowSinglePage}
                confirmClear={confirmClear}
                setConfirmClear={setConfirmClear}
                dismissBusy={dismissBusy}
                publisherFilter={publisherFilter}
                setPublisherFilter={setPublisherFilter}
                publisherGroups={publisherGroups}
                inlinePublishers={inlinePublishers}
                overflowPublishers={overflowPublishers}
                overflowActive={overflowActive}
                stage3Items={stage3Items}
                visibleItems={visibleItems}
                selectableIds={selectableIds}
                dismissSelected={dismissSelected}
                selectedVisible={selectedVisible}
                allVisibleSelected={allVisibleSelected}
                stage3Select={stage3Select}
                toggleDismissOne={toggleDismissOne}
                toggleDismissAll={toggleDismissAll}
                dismissRows={dismissRows}
                openMenu={openMenu}
                unresolvedMenu={unresolvedMenu}
                copyPrompt={copyPrompt}
                focusChrome={focusChrome}
                resumePass2={resumePass2}
                clearAttention={clearAttention}
                launchChrome={launchChrome}
                exportManifest={exportManifest}
                oneClick={oneClick}
                runImport={runImport}
                startStage3Cnki={startStage3Cnki}
                pauseStage3Cnki={pauseStage3Cnki}
                resumeStage3Cnki={resumeStage3Cnki}
                stopStage3Cnki={stopStage3Cnki}
              />
            ),
          },
        ]}
      />
      {/* V4.3.1-W43B：迁错库的事后补救（按本批 job_id 生成只读计划，再审批执行）。 */}
      {migrateJobId !== null ? (
        <MigrateLibraryModal
          libraries={libraries}
          jobId={migrateJobId}
          onClose={() => setMigrateJobId(null)}
          onNotice={onNotice}
          onDone={() => {
            setMigrateJobId(null);
            void loadLibraries();
            void loadStage3();
            onOverviewRefresh();
          }}
        />
      ) : null}
      {/* 右键菜单走 portal，放在页面根节点上：卡片被拖成任意尺寸都不会裁掉它。 */}
      <ContextMenu menu={menu} onClose={closeMenu} />
    </div>
  );
}

