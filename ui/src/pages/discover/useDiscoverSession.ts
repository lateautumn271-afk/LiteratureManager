/**
 * Wave 50B-2：持久化发现会话（V4.3-W34）。
 *
 * `sessionId !== null` 即"会话态"：结果行按页从
 * `GET /api/discover/sessions/{id}/rows` 取，统计以服务端 `counts` 为准，
 * 选择集按 `row_id` 走——这样 10,000 行也不需要全塞进浏览器。
 *
 * 无 `sessionId` 时全部退回本地态（单条粘贴 / 旧入口），行为与 Wave 33B 一致。
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, api } from "../../api";
import { playSound } from "../../sound";
import type {
  BibRecordDict,
  DiscoverPayload,
  DiscoverSessionRowsQuery,
  DiscoverTaskSnapshot,
  DiscoverySessionSummary,
} from "../../types";
import { isQueueableRecord } from "../../lib/workKey";
import { SESSION_PAGE_SIZE, SESSION_REJECTED_PAGE, type T } from "./constants";

export interface DiscoverSessionOptions {
  t: T;
  /** 搜索框的原始值：这里只负责 300ms 防抖。 */
  query: string;
  status: string;
  tier: string;
  sourceFilter: string;
  showRejected: boolean;
  records: BibRecordDict[];
  setRecords: (updater: BibRecordDict[] | ((current: BibRecordDict[]) => BibRecordDict[])) => void;
  setPristine: (updater: BibRecordDict[] | ((current: BibRecordDict[]) => BibRecordDict[])) => void;
  setNote: (value: string) => void;
  setResult: (value: DiscoverPayload | null) => void;
  setFailures: (value: { name: string; error: string }[]) => void;
  setInputCollapsed: (value: boolean) => void;
  setRunTone: (tone: "ok" | "warn") => void;
  setRunNotice: (value: string) => void;
  setTask: (value: DiscoverTaskSnapshot | null) => void;
  setTaskId: (value: string) => void;
  handoff: { id: number; paths: string[] } | null;
  result: DiscoverPayload | null;
  taskId: string;
}

export function useDiscoverSession({
  t,
  query,
  status,
  tier,
  sourceFilter,
  showRejected,
  records,
  setRecords,
  setPristine,
  setNote,
  setResult,
  setFailures,
  setInputCollapsed,
  setRunTone,
  setRunNotice,
  setTask,
  setTaskId,
  handoff,
  result,
  taskId,
}: DiscoverSessionOptions) {
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [session, setSession] = useState<DiscoverySessionSummary | null>(null);
  const [sessionBusy, setSessionBusy] = useState(false);
  /** 当前筛选条件下已加载的行数 / 服务端总数：驱动「加载更多（已显示 X / 共 Y 条）」。 */
  const [sessionLoaded, setSessionLoaded] = useState(0);
  const [sessionTotal, setSessionTotal] = useState(0);
  /** 会话态的统计一律以服务端为准：人工确认写回后 `counts` 跟着变。 */
  const [serverCounts, setServerCounts] = useState<DiscoverPayload["counts"] | null>(null);
  const [serverTierCounts, setServerTierCounts] = useState<Record<string, number> | null>(null);
  /** `all_confirmed` 模式下服务端真正会导出的条数（已确认**且**有 DOI）。 */
  const [exportableTotal, setExportableTotal] = useState(0);
  /**
   * 会话态的选择集：只有两种形态，没有第三种。
   *
   * * `allConfirmedSelected = true` → `all_confirmed`，被排除的行进 `excludedRowIds`；
   * * `false` → `include_row_ids`，点名的行进 `includedRowIds`。
   *
   * 默认是前者：它与旧的 `defaultSelection`（已确认且带 DOI 的默认勾上）同义，
   * 而且**不需要知道每一行的 row_id**——没加载到内存里的行也在选择集里。
   */
  const [allConfirmedSelected, setAllConfirmedSelected] = useState(false);
  const [excludedRowIds, setExcludedRowIds] = useState<Set<string>>(new Set());
  const [includedRowIds, setIncludedRowIds] = useState<Set<string>>(new Set());
  /** 分页游标放 ref：`loadSessionPage` 不能依赖 `records`，否则会自激。 */
  const sessionOffsetRef = useRef(0);
  /** 单调递增请求序号：解析进行中发出的旧请求晚于终态刷新返回时，不许覆盖新数据。 */
  const loadSeqRef = useRef(0);
  const restoreTriedRef = useRef(false);
  /** 搜索框的防抖值：每敲一个字母就查一次服务端是纯粹的浪费。 */
  const [debouncedQuery, setDebouncedQuery] = useState("");
  /* V4.5 Wave 55：检索全景概览条的立场 / 质量分组筛选（空串 = 不过滤）。 */
  const [stance, setStance] = useState("");
  const [qualityFilter, setQualityFilter] = useState("");
  /** 已经自动排除过的软过滤 row_id：用户捞回后重载不再重复排除。 */
  const softExcludedRef = useRef<Set<string>>(new Set());

  /** 会话摘要 → 一个够 `resultBody` 渲染的 `DiscoverPayload` 形状。 */
  const payloadOfSession = useCallback((summary: DiscoverySessionSummary): DiscoverPayload => ({
    ok: true,
    input_kind: summary.input_kind,
    source_name: summary.source_name,
    // 真实行在 `records` 里按页装载；这里的 `records` 只是一个占位。
    records: [],
    counts: summary.counts,
    tier_counts: summary.tier_counts,
    grobid_used: summary.grobid_used,
    llm_summary: {},
    warnings: summary.warnings ?? [],
    sources: summary.sources ?? [],
    file_count: summary.total_files,
    completed_files: summary.completed_files,
    failed_files: (summary.failed_files ?? []).map((item) => ({
      name: item.display_name || item.path,
      error: item.error ?? "",
    })),
    session_id: summary.session_id,
    records_truncated: true,
    total_records: summary.counts.total,
    session_status: summary.status,
    pending_files: summary.pending_files,
    resumable: summary.resumable,
    // V4.5 Wave 55：检索会话自带全景摘要；老会话为 null，概览条不渲染。
    search_meta: summary.search_meta ?? null,
  }), []);

  /** 搜索框 → 防抖值：300ms 之后才拿去查服务端。 */
  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedQuery(query.trim()), 300);
    return () => window.clearTimeout(timer);
  }, [query]);

  /**
   * 按当前筛选条件装载一页会话行。
   *
   * `append = false` 是"换筛选/刷新"，游标归零；`append = true` 是「加载更多」，
   * 游标接着上一次。两条路都以服务端的 `counts` / `tier_counts` 为准——前端不再
   * 从"已加载的那几百行"现算，否则「已确认 1,590」会和表里的 500 行对不上。
   */
  const loadSessionPage = useCallback(async (append: boolean, overrideSessionId?: string) => {
    const activeId = overrideSessionId ?? sessionId;
    if (!activeId) return;
    const seq = ++loadSeqRef.current;
    const offset = append ? sessionOffsetRef.current : 0;
    setSessionBusy(true);
    try {
      const base: DiscoverSessionRowsQuery = {
        status: status === "all" ? "" : status,
        tier: tier === "all" ? "" : tier,
        source: sourceFilter === "all" ? "" : sourceFilter,
        q: debouncedQuery,
        offset,
        limit: SESSION_PAGE_SIZE,
      };
      // V4.5 Wave 55：立场 / 质量分组只在非空时传给服务端（旧会话零影响）。
      if (stance) base.stance = stance;
      if (qualityFilter) base.quality_filter = qualityFilter;
      let pageRows: BibRecordDict[];
      let total: number;
      let counts: DiscoverPayload["counts"];
      let tierCounts: Record<string, number>;
      if (showRejected) {
        // 「Agent 已拒」是 rejected ∪ blocked 两个 verdict，而 rows 接口一次只收
        // 一个值。分两次查再按 `row_seq` 合回原顺序；这一档不做「加载更多」，
        // 两边各取服务端上限就是这一档的全部。
        const [rejected, blocked] = await Promise.all([
          api.discoverSessionRows(activeId, {
            ...base, adjudication: "rejected", offset: 0, limit: SESSION_REJECTED_PAGE,
          }),
          api.discoverSessionRows(activeId, {
            ...base, adjudication: "blocked", offset: 0, limit: SESSION_REJECTED_PAGE,
          }),
        ]);
        if (seq !== loadSeqRef.current) return;
        pageRows = [...rejected.rows, ...blocked.rows].sort(
          (left, right) => Number(left.row_seq ?? 0) - Number(right.row_seq ?? 0),
        );
        total = rejected.total + blocked.total;
        counts = rejected.counts;
        tierCounts = rejected.tier_counts;
      } else {
        const page = await api.discoverSessionRows(activeId, base);
        if (seq !== loadSeqRef.current) return;
        pageRows = page.rows;
        total = page.total;
        counts = page.counts;
        tierCounts = page.tier_counts;
      }
      setServerCounts(counts);
      setServerTierCounts(tierCounts);
      setSessionTotal(total);
      setRecords((current) => (append ? [...current, ...pageRows] : pageRows));
      setPristine((current) => (append ? [...current, ...pageRows] : pageRows));
      sessionOffsetRef.current = offset + pageRows.length;
      setSessionLoaded(sessionOffsetRef.current);
      // V4.5 Wave 55：检索会话里被软过滤的低质行默认不勾选——放进 excludedRowIds，
      // 用户勾选复选框即可一键捞回入队；同一 row_id 只自动排除一次。
      const softRows = pageRows.filter((row) => (
        Boolean(row.row_id) && isQueueableRecord(row)
        && row.search_info?.quality_filtered === true
        && !softExcludedRef.current.has(String(row.row_id))
      ));
      if (softRows.length) {
        const freshIds = softRows.map((row) => String(row.row_id));
        freshIds.forEach((id) => softExcludedRef.current.add(id));
        setExcludedRowIds((current) => {
          const next = new Set(current);
          freshIds.forEach((id) => next.add(id));
          return next;
        });
        setIncludedRowIds((current) => {
          if (!current.size) return current;
          const next = new Set(current);
          freshIds.forEach((id) => next.delete(id));
          return next;
        });
      }
      // 只有「换筛选」才需要重新数一遍导出条数；加载更多不改变它。
      if (!append && !showRejected) {
        const exportable = await api.discoverSessionRows(activeId, {
          status: "confirmed", only_queueable: true, limit: 1,
        });
        if (seq !== loadSeqRef.current) return;
        setExportableTotal(exportable.total);
      }
    } catch (caught) {
      if (seq !== loadSeqRef.current) return;
      setNote(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("读取会话失败"));
    } finally {
      if (seq === loadSeqRef.current) setSessionBusy(false);
    }
  }, [sessionId, status, tier, sourceFilter, debouncedQuery, showRejected, stance, qualityFilter, t]);

  /** 拉一次会话详情：`pending_files` / `failed_files` 只在这里有。 */
  const refreshSession = useCallback(async (id: string) => {
    try {
      const payload = await api.discoverSession(id);
      setSession(payload.session);
      setResult(payloadOfSession(payload.session));
      /* 任何走 `refreshSession` 的路径（终态落地、裁决应用、续跑）都必须把服务端
         统计一起收敛，否则 `serverCounts` 会残留上一轮的旧值或全 0。 */
      setServerCounts(payload.session.counts);
      setServerTierCounts(payload.session.tier_counts);
      setFailures((payload.session.failed_files ?? []).map((item) => ({
        name: item.display_name || item.path,
        error: item.error ?? "",
      })));
    } catch {
      /* 会话详情拿不到不影响已经加载出来的行 */
    }
  }, [payloadOfSession]);

  /** 换会话时清空检索立场 / 质量筛选与软过滤排除记录（解析会话不受影响）。 */
  useEffect(() => {
    softExcludedRef.current = new Set();
    setStance("");
    setQualityFilter("");
  }, [sessionId]);

  /** 筛选条件一变就回服务端重新查——会话态不做"在已加载的 500 行里过滤"，
   *  那样筛出来的结果永远是残缺的。 */
  useEffect(() => {
    if (!sessionId) return;
    sessionOffsetRef.current = 0;
    void loadSessionPage(false);
  }, [sessionId, loadSessionPage]);

  /**
   * V4.5 Wave 55：检索结果会话落库后接管到结果表。
   *
   * 与解析会话不同，检索结果要按「已确认可入队」口径默认全选（`all_confirmed`），
   * 软过滤行由 `loadSessionPage` 自动排除；同时重置筛选、折叠输入卡并刷新统计。
   * 没带摘要时先拉一次会话详情补 `search_meta` / `pending_files`。
   */
  const adoptSearchSession = useCallback(async (
    nextSessionId: string, summary: DiscoverySessionSummary | null,
  ) => {
    if (!nextSessionId) return;
    let effective = summary;
    if (!effective) {
      try {
        const payload = await api.discoverSession(nextSessionId);
        effective = payload.session;
      } catch {
        effective = null;
      }
    }
    softExcludedRef.current = new Set();
    setStance("");
    setQualityFilter("");
    sessionOffsetRef.current = 0;
    setSessionId(nextSessionId);
    setAllConfirmedSelected(true);
    setExcludedRowIds(new Set());
    setIncludedRowIds(new Set());
    setInputCollapsed(true);
    setRunTone("ok");
    if (effective) {
      setSession(effective);
      setResult(payloadOfSession(effective));
      setServerCounts(effective.counts);
      setServerTierCounts(effective.tier_counts);
      setFailures((effective.failed_files ?? []).map((item) => ({
        name: item.display_name || item.path,
        error: item.error ?? "",
      })));
      setRunNotice(t("已加载检索结果：{n} 条", { n: effective.counts.total }));
    } else {
      void refreshSession(nextSessionId);
    }
  }, [payloadOfSession, refreshSession, t]);

  /** 续跑：只跑剩下的 `pending` 文件，完成后由 `applyTerminal` 统一刷新。 */
  const resumeSession = useCallback(async () => {
    if (!sessionId || sessionBusy) return;
    setSessionBusy(true);
    try {
      const payload = await api.resumeSession(sessionId);
      setTask(payload.task);
      setTaskId(payload.task_id);
      setRunTone("ok");
      setRunNotice(t("继续解析剩余 {n} 个文件", { n: payload.resumed_files }));
      playSound("tap");
    } catch (caught) {
      setRunTone("warn");
      setRunNotice(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("续跑失败"));
      playSound("warn");
    } finally {
      setSessionBusy(false);
    }
  }, [sessionId, sessionBusy, t]);

  /** 把一行的人工改动写回 `sessions.sqlite3`，并用服务端重算的统计覆盖本地。 */
  const persistRow = useCallback(async (index: number, patch: Record<string, unknown>) => {
    if (!sessionId) return;
    const rowId = records[index]?.row_id;
    if (!rowId) return;
    try {
      const payload = await api.patchSessionRow(sessionId, rowId, patch);
      setServerCounts(payload.counts);
      setServerTierCounts(payload.tier_counts);
      // 用服务端归一化后的行覆盖本地：`BibRecord.from_dict` 会把非法字段丢掉，
      // 本地乐观值与库里真正存下的可能不一样。
      setRecords((current) => current.map((item, position) => (
        position === index ? payload.row : item
      )));
    } catch (caught) {
      setNote(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("写回会话失败"));
    }
  }, [sessionId, records, t]);

  /**
   * V4.3-W34：刷新页面后自动恢复上次会话。
   *
   * 只在"这一页真的空着"时做：没有结果、没有正在跑的任务、也没有文献库交接正在
   * 接管。`found: false`（从来没跑过批量）是正常状态，静默什么也不做。
   * 结果在 `sessions.sqlite3` 里，浏览器内存丢了它也还在——用户解析了半小时的
   * 200 篇 PDF 不该因为一次 F5 就没了。
   */
  useEffect(() => {
    if (restoreTriedRef.current) return;
    if (sessionId || result || taskId || handoff) return;
    restoreTriedRef.current = true;
    let alive = true;
    void (async () => {
      try {
        const payload = await api.discoverSessionLatest();
        if (!alive || !payload.found || !payload.session) return;
        const summary = payload.session;
        if (!(summary.counts.total > 0 || summary.pending_files > 0)) return;
        setSession(summary);
        setResult(payloadOfSession(summary));
        setSessionId(summary.session_id);
        setAllConfirmedSelected(true);
        setExcludedRowIds(new Set());
        setIncludedRowIds(new Set());
        setFailures((summary.failed_files ?? []).map((item) => ({
          name: item.display_name || item.path,
          error: item.error ?? "",
        })));
        setInputCollapsed(true);
        setRunTone("ok");
        setRunNotice(t("已恢复上次会话：{n} 条", { n: summary.counts.total }));
      } catch {
        /* 没有会话是正常状态；拿不到也不该打扰用户 */
      }
    })();
    return () => {
      alive = false;
    };
  }, [sessionId, result, taskId, handoff, payloadOfSession, t]);

  return {
    sessionId,
    setSessionId,
    session,
    setSession,
    sessionBusy,
    sessionLoaded,
    setSessionLoaded,
    sessionTotal,
    setSessionTotal,
    serverCounts,
    setServerCounts,
    serverTierCounts,
    setServerTierCounts,
    exportableTotal,
    setExportableTotal,
    allConfirmedSelected,
    setAllConfirmedSelected,
    excludedRowIds,
    setExcludedRowIds,
    includedRowIds,
    setIncludedRowIds,
    sessionOffsetRef,
    payloadOfSession,
    stance,
    setStance,
    qualityFilter,
    setQualityFilter,
    loadSessionPage,
    refreshSession,
    adoptSearchSession,
    resumeSession,
    persistRow,
  };
}
