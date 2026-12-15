/**
 * Wave 50B-2：发现任务的发起、跟随与落地（V3.5-W23）。
 *
 * 双层进度：文件层（第几份 / 共几份）与条目层（当前文件里核验到第几条）。进度条按
 * "已完成文件数 + 当前文件内的比例"折算——引文总数要等每份 PDF 解析完才知道，拿不到
 * 就别假装有分母。解析（extract）阶段一律走不确定波纹。
 */
import { useCallback, useEffect, useRef } from "react";
import { ApiError, api, streamTask } from "../../api";
import { playSound } from "../../sound";
import type {
  BibRecordDict,
  DiscoverPayload,
  DiscoverTaskSnapshot,
  DiscoverySessionSummary,
} from "../../types";
import { TERMINAL_STATES, defaultSelection, type T } from "./constants";

export interface DiscoverTaskOptions {
  t: T;
  taskId: string;
  setTaskId: (value: string) => void;
  task: DiscoverTaskSnapshot | null;
  setTask: (value: DiscoverTaskSnapshot | null) => void;
  setBusy: (value: boolean) => void;
  aborting: boolean;
  setAborting: (value: boolean) => void;
  setRunTone: (tone: "ok" | "warn") => void;
  setRunNotice: (value: string) => void;
  setFailures: (value: { name: string; error: string }[]) => void;
  setError: (value: string) => void;
  files: File[];
  paths: string[];
  folder: string;
  recursive: boolean;
  text: string;
  useGrobid: boolean;
  offline: boolean;
  setResult: (value: DiscoverPayload | null) => void;
  setRecords: (value: BibRecordDict[]) => void;
  setPristine: (value: BibRecordDict[]) => void;
  setSelected: (value: Set<number>) => void;
  setSessionId: (value: string | null) => void;
  setSession: (value: DiscoverySessionSummary | null) => void;
  setAllConfirmedSelected: (value: boolean) => void;
  setExcludedRowIds: (value: Set<string>) => void;
  setIncludedRowIds: (value: Set<string>) => void;
  setServerCounts: (value: DiscoverPayload["counts"] | null) => void;
  setServerTierCounts: (value: Record<string, number> | null) => void;
  setExportableTotal: (value: number) => void;
  sessionOffsetRef: { current: number };
  resetDerived: () => void;
  resetAdjudicationState: () => void;
  refreshSession: (id: string) => Promise<void>;
  loadSessionPage: (append: boolean, overrideSessionId?: string) => Promise<void>;
  setInputCollapsed: (value: boolean) => void;
}

export function useDiscoverTask({
  t,
  taskId,
  setTaskId,
  task,
  setTask,
  setBusy,
  aborting,
  setAborting,
  setRunTone,
  setRunNotice,
  setFailures,
  setError,
  files,
  paths,
  folder,
  recursive,
  text,
  useGrobid,
  offline,
  setResult,
  setRecords,
  setPristine,
  setSelected,
  setSessionId,
  setSession,
  setAllConfirmedSelected,
  setExcludedRowIds,
  setIncludedRowIds,
  setServerCounts,
  setServerTierCounts,
  setExportableTotal,
  sessionOffsetRef,
  resetDerived,
  resetAdjudicationState,
  refreshSession,
  loadSessionPage,
  setInputCollapsed,
}: DiscoverTaskOptions) {
  /* `loadSessionPage` 的闭包跟着筛选条件变；走 ref 调用能让 `applyTerminal`
     保持稳定——否则它会带动 SSE 跟随 effect 反复重连。 */
  const loadSessionPageRef = useRef(loadSessionPage);
  loadSessionPageRef.current = loadSessionPage;

  /* 结果落地：一次把 result / records / pristine / selected 全部对齐。 */
  const applyTerminal = useCallback((snapshot: DiscoverTaskSnapshot) => {
    setTaskId("");
    setTask(snapshot);
    setBusy(false);
    setAborting(false);
    const payload = (snapshot.result ?? null) as DiscoverPayload | null;
    const metaSession = String((snapshot.meta ?? {})["session_id"] ?? "");
    const landedSession = String(payload?.session_id || metaSession || "");
    if (payload && Array.isArray(payload.records)) {
      setResult(payload);
      setRecords(payload.records);
      setPristine(payload.records);
      if (landedSession) {
        // V4.3-W34：会话态。`payload.records` 只是前 500 条内联垫场，真正完整的
        // 结果由 `loadSessionPage` 按页从会话库里取；选中态改成「全选全部已确认」
        // 的 row_id 集合，所以没加载到内存里的行也在选择集里。
        setSessionId(landedSession);
        sessionOffsetRef.current = 0;
        setAllConfirmedSelected(true);
        setExcludedRowIds(new Set());
        setIncludedRowIds(new Set());
        setSelected(new Set());
        // 终态 payload 自带统计：先同步预填，计数 0ms 落地，不会闪一下全 0。
        if (payload.counts) setServerCounts(payload.counts);
        if (payload.tier_counts) setServerTierCounts(payload.tier_counts);
        void refreshSession(landedSession);
        // 解析期间 `sessionId` 已指向同一会话（effect 不会重跑），这里显式重拉第 1 页，
        // 让行数据、总数与导出统计全部收敛为服务端最新真值（序号保护旧请求不反盖）。
        void loadSessionPageRef.current(false, landedSession);
      } else {
        setSelected(defaultSelection(payload.records));
      }
      resetDerived();
      // V4.0-W26：结果一落地就把输入卡收成摘要条——新的一批记录本身不带
      // `adjudication_verdict`，所以裁决标记在这里**自动**归零，不需要额外清理。
      setInputCollapsed(payload.records.length > 0);
      resetAdjudicationState();
    }
    setFailures(payload?.failed_files ?? []);
    if (snapshot.state === "error") {
      setRunTone("warn");
      setRunNotice(snapshot.message || t("解析失败"));
      playSound("warn");
      return;
    }
    const stopped = snapshot.state === "cancelled" || Boolean(payload?.cancelled);
    if (stopped) {
      setRunTone("warn");
      setRunNotice(t("已中止 · 已保留已完成条目（{n} 条）", {
        n: payload?.total_records ?? payload?.records?.length ?? 0,
      }));
      playSound("warn");
      return;
    }
    setRunTone("ok");
    setRunNotice(t("解析完成：{n} 条", {
      n: payload?.total_records ?? payload?.records?.length ?? 0,
    }));
    playSound("success");
  }, [t, resetAdjudicationState, refreshSession, setServerCounts, setServerTierCounts]);

  /* SSE 断线的兜底：先补一次快照，还没落地就按 1 秒轮询，直到终态或卸载。 */
  const refetchTask = useCallback(async (id: string) => {
    try {
      const payload = await api.get<{ ok: boolean; task: DiscoverTaskSnapshot }>(
        `/api/tasks/${encodeURIComponent(id)}`,
      );
      if (!payload?.task) throw new Error("missing task");
      setTask(payload.task);
      if (TERMINAL_STATES.has(payload.task.state)) applyTerminal(payload.task);
      return payload.task.state;
    } catch {
      return "";
    }
  }, [applyTerminal]);

  /**
   * 跟随一个发现任务到终态。
   *
   * 必须真的断开：`streamTask` 返回的是 abort 函数，卸载或换任务时调用它，
   * 否则服务端会一直轮询到任务结束，页面切走也停不下来。
   */
  useEffect(() => {
    if (!taskId) return undefined;
    let closed = false;
    let detach: (() => void) | null = null;
    let timer: number | null = null;

    const stop = () => {
      closed = true;
      if (timer !== null) window.clearTimeout(timer);
      detach?.();
    };

    const poll = async () => {
      if (closed) return;
      const state = await refetchTask(taskId);
      if (closed || TERMINAL_STATES.has(state)) return;
      timer = window.setTimeout(() => void poll(), 1000);
    };

    detach = streamTask(taskId, {
      onEvent: (event, raw) => {
        if (closed) return;
        const snapshot = raw as DiscoverTaskSnapshot;
        if (!snapshot || typeof snapshot.state !== "string") return;
        setTask(snapshot);
        const terminal = TERMINAL_STATES.has(snapshot.state)
          || event === "done" || event === "cancelled" || event === "error";
        if (terminal) {
          stop();
          applyTerminal(snapshot);
        }
      },
      onClose: () => {
        if (!closed) void poll();
      },
      onError: () => {
        if (!closed) void poll();
      },
    });

    return stop;
  }, [taskId, applyTerminal, refetchTask]);

  const parse = useCallback(async () => {
    const stagedCount = files.length + paths.length;
    if (!stagedCount && !folder && !text.trim()) {
      setError(t("请粘贴路径、选择文件或输入内容"));
      return;
    }
    setBusy(true);
    setError("");
    setRunNotice("");
    setFailures([]);
    setAborting(false);
    setResult(null);
    setRecords([]);
    setPristine([]);
    setSelected(new Set());
    // V4.3-W34：新的一轮解析要丢掉上一轮的会话态——否则 `sessionId` 还指着旧会话，
    // `loadSessionPage` 会把旧会话的行重新拉回新结果里。
    setSessionId(null);
    setSession(null);
    setAllConfirmedSelected(false);
    setExcludedRowIds(new Set());
    setIncludedRowIds(new Set());
    setServerCounts(null);
    setServerTierCounts(null);
    setExportableTotal(0);
    sessionOffsetRef.current = 0;
    resetDerived();
    try {
      let payload;
      if (files.length) {
        const form = new FormData();
        for (const item of files) form.append("file", item);
        form.append("use_grobid", useGrobid ? "1" : "0");
        form.append("offline", offline ? "1" : "0");
        payload = await api.discoverStartUpload(form);
      } else if (folder) {
        payload = await api.discoverStart({
          folder_path: folder,
          recursive,
          use_grobid: useGrobid,
          offline,
        });
      } else if (paths.length) {
        payload = await api.discoverStart({
          file_paths: paths,
          use_grobid: useGrobid,
          offline,
        });
      } else {
        payload = await api.discoverStart({
          text,
          use_grobid: useGrobid,
          offline,
        });
      }
      setTask(payload.task);
      setTaskId(payload.task_id);
      // V4.3-W34：202 的响应体就带 `session_id`——任务还在跑，行已经可以按会话
      // 分页读了，不必等它落地。
      const started = String(payload.session_id ?? "");
      if (started) {
        setSessionId(started);
        sessionOffsetRef.current = 0;
        setAllConfirmedSelected(true);
        setExcludedRowIds(new Set());
        setIncludedRowIds(new Set());
      }
      // 新的一轮解析：输入卡必须是展开的（用户刚点的就是它），裁决状态归零。
      setInputCollapsed(false);
      resetAdjudicationState();
    } catch (caught) {
      setBusy(false);
      setError(caught instanceof Error ? caught.message : t("解析失败"));
      playSound("warn");
    }
  }, [files, paths, folder, recursive, text, useGrobid, offline, t, resetAdjudicationState]);

  const togglePause = useCallback(async () => {
    if (!taskId) return;
    try {
      if (task?.paused) await api.resumeTask(taskId);
      else await api.pauseTask(taskId);
    } catch (caught) {
      setError(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("无法切换暂停状态"));
    }
  }, [taskId, task?.paused, t]);

  const abortTask = useCallback(async () => {
    if (!taskId || aborting) return;
    setAborting(true);
    try {
      await api.cancelTask(taskId);
    } catch (caught) {
      setAborting(false);
      setError(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("中止解析失败"));
    }
  }, [taskId, aborting, t]);

  /* --------------------------------------------------------- V3.5-W23 ----
   * 双层进度：文件层（第几份 / 共几份）与条目层（当前文件里核验到第几条）。
   */
  const live = Boolean(taskId);
  const meta = (task?.meta ?? {}) as Record<string, unknown>;
  const metaNumber = (key: string): number => {
    const value = Number(meta[key]);
    return Number.isFinite(value) ? value : 0;
  };
  const fileIndex = metaNumber("file_index");
  const fileTotal = metaNumber("file_total") || Number(task?.total) || 0;
  const refDone = metaNumber("ref_done");
  const refTotal = metaNumber("ref_total");
  const filePhase = String(meta["file_phase"] ?? "");
  const fileName = String(meta["file_name"] ?? "") || (task?.current_item ?? "");
  const extracting = live && (filePhase === "extract" || task?.state === "queued");
  const livePercent = (() => {
    if (!fileTotal) return 0;
    const fraction = refTotal > 0 ? Math.min(1, refDone / refTotal) : 0;
    const completed = Math.max(0, fileIndex - 1) + fraction;
    return Math.round(Math.min(1, completed / fileTotal) * 100);
  })();
  const paused = Boolean(task?.paused) || task?.state === "paused";
  const stopping = aborting || Boolean(task?.cancelled);

  return {
    applyTerminal,
    parse,
    togglePause,
    abortTask,
    live,
    metaNumber,
    fileIndex,
    fileTotal,
    refDone,
    refTotal,
    fileName,
    extracting,
    livePercent,
    paused,
    stopping,
  };
}
