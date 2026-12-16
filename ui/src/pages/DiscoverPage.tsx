import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Bot,
  CheckCheck,
  ChevronDown,
  Copy,
  Download,
  ExternalLink,
  Filter,
  Play,
  Search,
  SearchCheck,
  Square,
  Undo2,
} from "lucide-react";
import ActivityBar from "../components/ActivityBar";
import CollapsibleBar from "../components/CollapsibleBar";
import EmptyState from "../components/EmptyState";
import { useLayoutSlot } from "../components/LayoutRegistry";
import ModuleGrid, { type GridHandle } from "../components/ModuleGrid";
import PopoverMenu, { type PopoverEntry } from "../components/PopoverMenu";
import VirtualRows from "../components/VirtualRows";
import useMultiSelect from "../hooks/useMultiSelect";
import { playSound } from "../sound";
import type {
  BibRecordDict,
  DiscoverPayload,
  DiscoverTaskSnapshot,
  LookupPayload,
  SessionQueueHandoff,
  SettingsSection,
} from "../types";
import { useT } from "../i18n";
import { CNKI_PAUSE_LABEL } from "../lib/workKey";
import {
  PRESETS,
  REVIEW_ROW_HEIGHT,
  baseName,
  toPreviewRecord,
  toQueueRecord,
  type RowActions,
  type RowReviewState,
  type Status,
} from "./discover/constants";
import ResultRow from "./discover/ResultRow";
import ZoteroImportBar from "./discover/ZoteroImportBar";
import {
  DiscoverInputExpanded,
  DiscoverInputSummary,
  type DiscoverInputPanelProps,
} from "./discover/DiscoverInputPanel";
import { DiscoverSearchPanel } from "./discover/DiscoverSearchPanel";
import SearchPanoramaBar from "./discover/SearchPanoramaBar";
import { useDiscoverSearch } from "./discover/useDiscoverSearch";
import { useDiscoverGrobid } from "./discover/useDiscoverGrobid";
import { useDiscoverInput } from "./discover/useDiscoverInput";
import { useDiscoverSession } from "./discover/useDiscoverSession";
import { useDiscoverCnki } from "./discover/useDiscoverCnki";
import { useDiscoverZotero } from "./discover/useDiscoverZotero";
import { useDiscoverCandidates } from "./discover/useDiscoverCandidates";
import { useDiscoverAdjudication } from "./discover/useDiscoverAdjudication";
import { useDiscoverRows } from "./discover/useDiscoverRows";
import { useDiscoverTask } from "./discover/useDiscoverTask";

interface Props {
  onQueue: (records: BibRecordDict[]) => void;
  /**
   * V4.3-W34：会话态的「送入下载队列」。
   *
   * 与 `onQueue` 互斥：会话态只交一个 `session_id + selection`（几百字节），
   * 完整数据留在 `sessions.sqlite3` 里由 Stage-2 按需取——5,000 条也不会 413。
   */
  onQueueSession?: (handoff: SessionQueueHandoff) => void;
  onOpenHelp: (anchor: string) => void;
  /** 「配置启动途径」直接跳设置页的常规 tab（GROBID 卡就在那儿）。 */
  onOpenSettings: (section: SettingsSection) => void;
  /** Zotero 回流导入后直接跳到下载页：任务已经在库里，不需要再入队一遍。 */
  onOpenQueue: () => void;
  /**
   * V3.5-W24：把一段提示词送进侧栏 Agent。
   *
   * 裁决不是进程内 LLM：脚本只写批次文件，真正的判断发生在用户看得见的侧栏里，
   * 结论再由服务端复核。终端起不来时调用方会抛错，页面据此给出「手动粘贴」的提示。
   */
  onSendToTerminal: (prompt: string) => Promise<void>;
  /**
   * V3.6-W25：文献库交过来的一批本地 PDF 路径。
   *
   * `id` 是防重放令牌——同一个载荷只会被消费一次，消费完立刻回调清空。这样
   * 用户再次切回发现页时，看到的是自己上一次的暂存状态，而不是一份被"重放"的旧
   * 选择。
   */
  handoff?: { id: number; paths: string[] } | null;
  onHandoffConsumed?: () => void;
  /**
   * V4.3.1-W43B：下载目标文献库（由 App 统一持有，默认空串）。
   *
   * 「送入下载队列」之前必须选好——队列只是"要下哪些"，目标库才是"下到哪儿"。
   * 没选就不许提交，界面上直接给出选库入口。
   */
  targetLibraryId?: string;
  onTargetLibraryChange?: (id: string) => void;
  /** 文献库清单版本号：库增删改后由 App 递增，驱动库列表重拉。 */
  librariesVersion?: number;
}

export default function DiscoverPage({
  onQueue,
  onQueueSession,
  onOpenHelp,
  onOpenSettings,
  onOpenQueue,
  onSendToTerminal,
  handoff = null,
  onHandoffConsumed,
  targetLibraryId = "",
  onTargetLibraryChange,
  librariesVersion = 0,
}: Props) {
  const t = useT();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<DiscoverPayload | null>(null);
  /* V4.3.1-W43B：未选目标库时的引导闸门。库列表复用下面 Zotero 那块已经拉好的
     `libraries`（同一份 `/api/libraries`），这里不再多发一个请求。 */
  const [libraryGate, setLibraryGate] = useState(false);

  /* 长任务：task_id 非空 = 正在跑；快照来自 SSE，暂停/继续/中止都靠它渲染。 */
  const [taskId, setTaskId] = useState("");
  const [task, setTask] = useState<DiscoverTaskSnapshot | null>(null);
  const [aborting, setAborting] = useState(false);
  const [runNotice, setRunNotice] = useState("");
  const [runTone, setRunTone] = useState<"ok" | "warn">("ok");
  const [failures, setFailures] = useState<{ name: string; error: string }[]>([]);

  /* 结果行是可编辑的（人工确认 / 撤销 / 补 DOI），但原始快照要留着才撤销得回来。 */
  const [records, setRecords] = useState<BibRecordDict[]>([]);
  const [pristine, setPristine] = useState<BibRecordDict[]>([]);
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [tier, setTier] = useState("all");
  const [status, setStatus] = useState<"all" | Status>("all");
  const [query, setQuery] = useState("");
  /** 批量结果的「来源文件」筛选：`all` 或某个文件名。 */
  const [sourceFilter, setSourceFilter] = useState("all");

  const [dropping, setDropping] = useState(false);
  /**
   * V4.0-W26：「Agent 已拒 (N)」筛选。
   *
   * 被拒/被拦的行不再回到待裁决池，但它们**没有消失**——理由要能随时回看。这个
   * 开关是唯一的入口，所以它出现在「筛选 ▾」里而不是常驻（低频，且会改变口径）。
   */
  const [showRejected, setShowRejected] = useState(false);
  /**
   * 解析结果落地后，输入卡自动收成 36px 摘要条。
   *
   * 这是"结果表拿 65% 视口"的关键：552 条结果时，输入区再占 300px 就是纯浪费。
   * 用户点「展开输入」可以随时改文件重跑，`clearAll` 会复位。
   */
  const [inputCollapsed, setInputCollapsed] = useState(false);
  /** V4.5 Wave 55：主输入卡双模（文献检索 | 引文与文件解析），默认解析零回归。 */
  const [inputMode, setInputMode] = useState<"search" | "parse">("parse");
  /** 当前布局预设（网格条被藏起来后，由命令条里的图标负责切换）。 */
  const [gridPreset, setGridPreset] = useState("balanced");
  const gridRef = useRef<GridHandle>(null);

  const [autoAdjudicate, setAutoAdjudicate] = useState(false);

  /* 核对面板：一次只展开一条，草稿 DOI 与查询结果跟着它走。 */
  const [openIndex, setOpenIndex] = useState<number | null>(null);
  const [draftDoi, setDraftDoi] = useState("");
  const [lookupBusy, setLookupBusy] = useState(false);
  const [lookup, setLookup] = useState<LookupPayload | null>(null);
  const [note, setNote] = useState("");

  /* 解析选项的两个开关只在这一页用，状态留在壳里。 */
  const [useGrobid, setUseGrobid] = useState(true);
  const [offline, setOffline] = useState(false);

  const resetDerived = () => {
    setTier("all");
    setStatus("all");
    setQuery("");
    setSourceFilter("all");
    setShowRejected(false);
    setOpenIndex(null);
    setLookup(null);
    setNote("");
  };

  /* 预设只存中文键，渲染前过一遍 t()：语言一换布局菜单也跟着换。 */
  const presets = PRESETS.map((preset) => ({
    ...preset,
    label: t(preset.label),
    hint: preset.hint ? t(preset.hint) : undefined,
  }));

  /* ------------------------------------------- Wave 50B-2 领域 hooks ---- */

  const grobidApi = useDiscoverGrobid({ useGrobid, offline, setError });

  const inputApi = useDiscoverInput({
    t, setError, setRunTone, setRunNotice, handoff, onHandoffConsumed,
  });

  const sessionApi = useDiscoverSession({
    t, query, status, tier, sourceFilter, showRejected, records, setRecords, setPristine,
    setNote, setResult, setFailures, setInputCollapsed, setRunTone, setRunNotice,
    setTask, setTaskId, handoff, result, taskId,
  });

  /* V4.5 Wave 55：一框式文献全景检索控制器（结果会话落库后接管到本页结果表）。 */
  const searchApi = useDiscoverSearch({
    t, onAdoptSession: sessionApi.adoptSearchSession, onSendToTerminal,
  });
  /** 加载到检索会话（search / search_ai）时自动切到「文献检索」页签。 */
  const searchKind = sessionApi.session?.input_kind ?? result?.input_kind ?? "";
  const isSearchSession = searchKind === "search" || searchKind === "search_ai";
  useEffect(() => {
    if (isSearchSession) setInputMode("search");
  }, [isSearchSession]);

  const cnkiApi = useDiscoverCnki({
    t, sessionId: sessionApi.sessionId, records, payloadOfSession: sessionApi.payloadOfSession,
    setSession: sessionApi.setSession, setResult, setSessionId: sessionApi.setSessionId,
    setAllConfirmedSelected: sessionApi.setAllConfirmedSelected,
    setExcludedRowIds: sessionApi.setExcludedRowIds,
    setIncludedRowIds: sessionApi.setIncludedRowIds,
    setFailures, setInputCollapsed, setRunTone, setRunNotice, setNote,
    loadSessionPage: sessionApi.loadSessionPage, refreshSession: sessionApi.refreshSession,
    sessionOffsetRef: sessionApi.sessionOffsetRef,
    setServerCounts: sessionApi.setServerCounts,
    setServerTierCounts: sessionApi.setServerTierCounts,
  });

  const zoteroApi = useDiscoverZotero({ t, librariesVersion });

  const candidatesApi = useDiscoverCandidates({
    t, onQueue, setRecords, setPristine, setSelected, setTier, setStatus, setQuery, setNote,
  });

  const adjudicationApi = useDiscoverAdjudication({
    t, records, setRecords, setSelected, result, sessionId: sessionApi.sessionId,
    onSendToTerminal, loadSessionPage: sessionApi.loadSessionPage,
    refreshSession: sessionApi.refreshSession,
    setServerCounts: sessionApi.setServerCounts,
    setServerTierCounts: sessionApi.setServerTierCounts,
    setNote, setShowRejected, sessionOffsetRef: sessionApi.sessionOffsetRef, autoAdjudicate,
  });

  const rowsApi = useDiscoverRows({
    t, records, setRecords, pristine, selected, setSelected, tier, status, query,
    sourceFilter, showRejected, openIndex, setOpenIndex, draftDoi, setDraftDoi,
    setLookupBusy, setLookup, setNote, sessionId: sessionApi.sessionId,
    session: sessionApi.session, result, serverCounts: sessionApi.serverCounts,
    serverTierCounts: sessionApi.serverTierCounts, exportableTotal: sessionApi.exportableTotal,
    allConfirmedSelected: sessionApi.allConfirmedSelected,
    setAllConfirmedSelected: sessionApi.setAllConfirmedSelected,
    excludedRowIds: sessionApi.excludedRowIds, includedRowIds: sessionApi.includedRowIds,
    setExcludedRowIds: sessionApi.setExcludedRowIds,
    setIncludedRowIds: sessionApi.setIncludedRowIds, persistRow: sessionApi.persistRow,
  });

  const taskApi = useDiscoverTask({
    t, taskId, setTaskId, task, setTask, setBusy, aborting, setAborting, setRunTone,
    setRunNotice, setFailures, setError, files: inputApi.files, paths: inputApi.paths,
    folder: inputApi.folder, recursive: inputApi.recursive, text: inputApi.text,
    useGrobid, offline, setResult, setRecords, setPristine, setSelected,
    setSessionId: sessionApi.setSessionId, setSession: sessionApi.setSession,
    setAllConfirmedSelected: sessionApi.setAllConfirmedSelected,
    setExcludedRowIds: sessionApi.setExcludedRowIds,
    setIncludedRowIds: sessionApi.setIncludedRowIds,
    setServerCounts: sessionApi.setServerCounts,
    setServerTierCounts: sessionApi.setServerTierCounts,
    setExportableTotal: sessionApi.setExportableTotal,
    sessionOffsetRef: sessionApi.sessionOffsetRef, resetDerived,
    resetAdjudicationState: adjudicationApi.resetAdjudicationState,
    refreshSession: sessionApi.refreshSession,
    loadSessionPage: sessionApi.loadSessionPage,
    setInputCollapsed,
  });

  /* 拆回原来的名字：下面的 JSX 与契约测试读的仍是 Wave 50B-1 之前的字面量。 */
  const {
    grobidStatus, probeGrobid, startGrobidManually,
    grobidDot, grobidOffline, grobidWarming,
  } = grobidApi;
  const {
    text, setText, files, setFiles, paths, setPaths, folder, setFolder, recursive,
    setRecursive, pathDraft, setPathDraft, capNotice, setCapNotice, inputRef,
    stageFiles, stagePaths, removeFile, removePath, pickFolder, commitPathDraft,
    pasteClipboard, stagedCount, hasLocalInput,
  } = inputApi;
  const {
    sessionId, setSessionId, session, setSession, sessionBusy, sessionLoaded,
    setSessionLoaded, sessionTotal, setSessionTotal, setServerCounts,
    setServerTierCounts, setExportableTotal, setAllConfirmedSelected,
    setExcludedRowIds, setIncludedRowIds, sessionOffsetRef,
    loadSessionPage, resumeSession,
  } = sessionApi;
  const {
    cnkiPages, setCnkiPages, cnkiBusy, cnkiNotice, cnkiNeedHuman, enrich, enrichBusy,
    enrichState, captureCnki, focusChrome, startCnkiEnrich, resumeCnkiEnrich,
    stopCnkiEnrich, hasChineseRows,
  } = cnkiApi;
  const {
    zoteroMissing, zoteroCollectionList, zoteroCollection, setZoteroCollection,
    zoteroPicked, zoteroBusy, zoteroNotice, zoteroImported, libraries, targetLibrary,
    setTargetLibrary, refreshLibraries, scanZoteroMissing, toggleZoteroItem, zoteroAllPicked,
    pickAllZotero, openInZotero, importZoteroMissing,
  } = zoteroApi;
  const { candidates, candidateBusy, candidateNotice, checkCandidates, loadCandidates } =
    candidatesApi;
  const {
    adjudicateBusy, adjudicateNotice, adjudicateBatch, adjudication, adjudicateApplied,
    resetAdjudicationState, resetAdjudicationMarks, pendingCount,
    adjudicatedRejectedCount, startAdjudication, applyAdjudication, dismissAdjudication,
  } = adjudicationApi;
  const {
    counts, tierCounts, tiers, sourceNames, showSourceColumn, rows, selectable,
    isSelected, currentSelection, selectedCount, toggle, selectableRowKeys,
    selectedRowKeys, applyRowSelection, selectAllConfirmed, confirmRow, undoRow,
    toggleReview, copyDoi, lookupRow, markVerified, copyPickedDois,
  } = rowsApi;
  const {
    parse, togglePause, abortTask, live, metaNumber, fileIndex, fileTotal, refDone,
    refTotal, fileName, extracting, livePercent, paused, stopping,
  } = taskApi;

  const stageText = hasLocalInput
    ? offline
      ? t("正在离线本地解析文件…")
      : useGrobid
        ? t("正在解析文件（GROBID → 交叉核验）…")
        : t("正在解析文件…")
    : offline
      ? t("正在离线本地解析…")
      : t("正在解析 DOI / 引文…");

  const clearAll = () => {
    setText("");
    setPathDraft("");
    setFiles([]);
    setPaths([]);
    setFolder("");
    setRecursive(false);
    setCapNotice("");
    setResult(null);
    setRecords([]);
    setPristine([]);
    setSelected(new Set());
    // V4.3-W34：「清空」只清前端的展示态。磁盘上 `sessions.sqlite3` 里的历史一个
    // 字节都不动——它是用户的解析成果，不该被一个 UI 按钮抹掉。
    setSessionId(null);
    setSession(null);
    setAllConfirmedSelected(false);
    setExcludedRowIds(new Set());
    setIncludedRowIds(new Set());
    setServerCounts(null);
    setServerTierCounts(null);
    setExportableTotal(0);
    setSessionLoaded(0);
    setSessionTotal(0);
    sessionOffsetRef.current = 0;
    setFailures([]);
    setRunNotice("");
    setError("");
    setInputCollapsed(false);
    resetDerived();
    resetAdjudicationState();
  };

  /* V4.3.1-W43B（Q5）：结果行的多选统一走 `useMultiSelect`——**受控模式**。
   *  Hook 只负责锚点、区间连选与刷选收尾；容器仍由本页持有。 */
  const rowSelect = useMultiSelect({
    visibleIds: selectableRowKeys,
    controlled: { selected: selectedRowKeys, onChange: applyRowSelection },
  });

  /* ------------------------------------------- V4.3-W33B 虚拟滚动接线 ---- */

  const resultWrapRef = useRef<HTMLDivElement>(null);

  /** 行回调必须引用稳定，否则 `ResultRow` 的 `memo` 等于没写。
   *  做法：把最新闭包写进 ref，再给子组件一组只创建一次的转发函数。 */
  const rowActionsRef = useRef<RowActions | null>(null);
  rowActionsRef.current = {
    toggle,
    checkPointerDown: (index, event) =>
      rowSelect.handleCheckPointerDown(String(index), event),
    itemPointerEnter: (index) => rowSelect.handleItemPointerEnter(String(index)),
    rowShiftClick: (index, event) => rowSelect.handleItemClick(String(index), event),
    undoRow,
    confirmRow,
    toggleReview,
    markVerified,
    lookupRow,
    copyDoi,
    setDraftDoi,
    closeReview: () => setOpenIndex(null),
  };
  const rowActions = useMemo<RowActions>(() => ({
    toggle: (index) => rowActionsRef.current?.toggle(index),
    checkPointerDown: (index, event) => rowActionsRef.current?.checkPointerDown(index, event),
    itemPointerEnter: (index) => rowActionsRef.current?.itemPointerEnter(index),
    rowShiftClick: (index, event) => rowActionsRef.current?.rowShiftClick(index, event),
    undoRow: (index) => rowActionsRef.current?.undoRow(index),
    confirmRow: (index) => rowActionsRef.current?.confirmRow(index),
    toggleReview: (index) => rowActionsRef.current?.toggleReview(index),
    markVerified: (index) => rowActionsRef.current?.markVerified(index),
    lookupRow: async (index) => {
      await rowActionsRef.current?.lookupRow(index);
    },
    copyDoi: async (doi) => {
      await rowActionsRef.current?.copyDoi(doi);
    },
    setDraftDoi: (value) => rowActionsRef.current?.setDraftDoi(value),
    closeReview: () => rowActionsRef.current?.closeReview(),
  }), []);

  /** 只有展开的那一行拿到这个对象，其余行是 `null`——`memo` 的浅比较才能挡住。 */
  const reviewState = useMemo<RowReviewState>(
    () => ({ draftDoi, lookupBusy, lookup, note }),
    [draftDoi, lookupBusy, lookup, note],
  );

  /** 展开行在 `rows` 里的位置（不是记录下标）：虚拟滚动按位置算高度补偿。 */
  const openRowPosition = useMemo(
    () => (openIndex === null ? null : rows.findIndex((row) => row.index === openIndex)),
    [rows, openIndex],
  );

  const queue = useCallback((override?: string) => {
    const target = override ?? targetLibraryId;
    if (!target) {
      /* V4.3.1-W43B：没选目标库就不许提交——但也不把用户的选择丢掉：
         闸门里点一个库就直接续跑刚才这次入队。 */
      setLibraryGate(true);
      /* 兜底：库可能是经 CLI / MCP 在外部登记的，打开闸门时顺手重拉一次清单。 */
      void refreshLibraries();
      return;
    }
    setLibraryGate(false);
    if (sessionId) {
      // V4.3-W34：零 413 的主通道——只交一个 session_id + selection，
      // 请求体几百字节，5,000 条也不会超限。
      const selection = currentSelection();
      if (selection.mode !== "all_confirmed" && !(selection.row_ids ?? []).length) return;
      if (!selectedCount) return;
      const previewRows = records
        .filter((record, index) => isSelected(record, index) && selectable(record))
        .map(toPreviewRecord);
      onQueueSession?.({
        session_id: sessionId,
        selection,
        totalCount: selectedCount,
        previewRows,
        sourceName: session?.source_name,
      });
      return;
    }
    const picked = records
      .filter((record, index) => selected.has(index) && selectable(record))
      .map(toQueueRecord);
    if (!picked.length) return;
    onQueue(picked);
  }, [
    sessionId, currentSelection, selectedCount, records, isSelected,
    onQueueSession, session, selected, onQueue, targetLibraryId, refreshLibraries,
  ]);

  /**
   * V4.3-W34：会话态下「还有没有待裁决的」以服务端统计为准。
   *
   * 已加载的那一页可能恰好全是已确认，按本地数算按钮就会被误禁用；反过来，服务端
   * 也不会告诉我们"有多少行还没结论"（`counts` 只分三种状态），所以这里用
   * `review + not_found` 当上界——真正准确的数由 `adjudicate/prepare` 的 `total` 给。
   */
  const adjudicatePool = sessionId
    ? counts.review + counts.not_found
    : pendingCount;

  /* ------------------------------------------------------------- 菜单项 ---- */

  /* 「筛选 ▾」的全部二级条件。一级只留"状态分段 + 搜索"两件，其余收进弹层：
     档位、来源文件、被拒口径、重置标记——它们都是低频且会改变结果口径的操作。 */
  const filterItems: PopoverEntry[] = [
    {
      id: "tier-all",
      label: t("全档"),
      checked: tier === "all",
      onSelect: () => setTier("all"),
    },
    ...tiers.map((name) => ({
      id: `tier-${name}`,
      label: name,
      hint: String(tierCounts[name] ?? 0),
      checked: tier === name,
      onSelect: () => setTier(name),
    })),
    ...(sourceNames.length > 1
      ? [
          { id: "src-sep", divider: true } as PopoverEntry,
          {
            id: "src-all",
            label: t("全部来源"),
            checked: sourceFilter === "all",
            onSelect: () => setSourceFilter("all"),
          } as PopoverEntry,
          ...sourceNames.map((name) => ({
            id: `src-${name}`,
            label: baseName(name),
            hint: String(
              records.filter((record) => (record.sources ?? []).includes(name)).length,
            ),
            checked: sourceFilter === name,
            onSelect: () => setSourceFilter(name),
          } as PopoverEntry)),
        ]
      : []),
    { id: "reject-sep", divider: true } as PopoverEntry,
    {
      id: "rejected",
      label: t("Agent 已拒 ({n})", { n: adjudicatedRejectedCount }),
      checked: showRejected,
      disabled: !adjudicatedRejectedCount,
      onSelect: () => setShowRejected((current) => !current),
    },
    {
      id: "reset-marks",
      label: t("重置裁决标记"),
      icon: <Undo2 size={13} />,
      disabled: !adjudicatedRejectedCount,
      onSelect: resetAdjudicationMarks,
    },
  ];

  /* 布局预设：网格自带的工具条被藏起来，入口由顶栏的「⊞ 布局」统一提供
     （V4.0.1 Wave 28：四页同一个位置、同一个按钮，不再各藏各的）。 */
  useLayoutSlot({
    page: "discover",
    presets,
    presetId: gridPreset,
    choose: (id) => {
      const preset = presets.find((item) => item.id === id);
      if (preset) gridRef.current?.choosePreset(preset.id);
    },
    // V4.3.2-W47B：把编辑态入口交回顶栏——`hideBar` 之后它是唯一入口。
    edit: () => gridRef.current?.startEdit(),
  });

  /* 二级筛选是否生效：决定「筛选 ▾」右上角那个小圆点。 */
  const filterActive = tier !== "all" || sourceFilter !== "all" || showRejected;

  /* 解析选项里是否有非默认值：决定 ⚙ 上的小圆点（离线 / 关 GROBID / 自动裁决）。 */
  const optionsActive = offline || !useGrobid || autoAdjudicate;

  const statusOptions: Array<{ id: "all" | Status; label: string; n: number }> = [
    { id: "all", label: t("全部"), n: counts.total },
    { id: "confirmed", label: t("已确认"), n: counts.confirmed },
    { id: "review", label: t("待核实"), n: counts.review },
    { id: "not_found", label: t("未找到"), n: counts.not_found },
  ];

  /* Wave 50B-2：`ActivityBar` 由入口壳渲染、以 ReactNode 传给输入面板。
     `tests/test_v30_polish3.py` 逐字断言入口文件里同时有
     `from "../components/ActivityBar"` 与 `<ActivityBar`，所以渲染点必须留在这一层。 */
  const activityBar = !live && busy ? <ActivityBar label={stageText} /> : null;

  const inputPanelProps: DiscoverInputPanelProps = {
    t,
    activityBar,
    live,
    busy,
    hasLocalInput,
    stageText,
    stagedCount,
    files,
    paths,
    folder,
    recursive,
    setRecursive,
    pathDraft,
    setPathDraft,
    capNotice,
    text,
    setText,
    inputRef,
    stageFiles,
    stagePaths,
    removeFile,
    removePath,
    setFolder,
    pickFolder,
    commitPathDraft,
    pasteClipboard,
    parse,
    clearAll,
    setInputCollapsed,
    error,
    useGrobid,
    setUseGrobid,
    offline,
    setOffline,
    autoAdjudicate,
    setAutoAdjudicate,
    optionsActive,
    grobidStatus,
    grobidDot,
    grobidOffline,
    grobidWarming,
    probeGrobid,
    startGrobidManually,
    onOpenSettings,
    onOpenHelp,
    candidates,
    candidateBusy,
    candidateNotice,
    checkCandidates,
    loadCandidates,
    task,
    paused,
    stopping,
    extracting,
    fileIndex,
    fileTotal,
    fileName,
    refDone,
    refTotal,
    livePercent,
    metaNumber,
    togglePause,
    abortTask,
    runNotice,
    runTone,
    setRunNotice,
    failures,
    result,
    counts,
  };

  /* ---------------------------------------------------------- 结果表 ------ */

  /** 补查入口是否**该存在**：有中文行 / 有待裁决行 / 任务不在空闲态。
   *
   *  V4.3.1-W45B：这一条只是**必要条件**——具体画在哪里还要再过一遍状态：
   *  空闲且无报错 → 结果工具条右侧的紧凑按钮；运行 / 等人工 / 报错 → 状态条。
   *  以前空闲态也占一条 36px 的空 `.cmd-bar.cnki-bar`，左侧还挂着一个孤立的
   *  图标——没有任务在跑时那一行除了一个按钮什么都没有。 */
  const enrichEntryVisible = hasChineseRows || pendingCount > 0 || enrichState !== "IDLE";

  const resultBody = result ? (
    <div className="card grow discover-results">
      {/* 单行筛选条：状态分段 + 搜索 + 「筛选 ▾」。
          原来是四行（页头徽章 + 状态芯片 + 档位芯片 + 来源下拉 + 搜索框），
          光筛选就吃掉 160px 高度。 */}
      <div className="cmd-bar result-bar">
        <div className="seg-control" role="tablist" aria-label={t("按状态筛选")}>
          {statusOptions.map((option) => (
            <button
              key={option.id}
              role="tab"
              aria-selected={status === option.id}
              className={status === option.id ? "is-active" : ""}
              onClick={() => {
                if (status !== option.id) playSound("tap");
                setStatus(option.id);
              }}
            >
              {option.label}
              <span className="seg-n">{option.n}</span>
            </button>
          ))}
        </div>
        <label className="search">
          <Search size={13} />
          <input
            className="input bare"
            placeholder={t("过滤 DOI / 标题")}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
        </label>
        <span className="spacer" />
        {showRejected ? (
          <span className="stat-inline is-warn">{t("只看 Agent 已拒")}</span>
        ) : null}
        {/* V4.3-W34：还有文件没解析完（上次中途暂停/取消/重启）。续跑是会话独有的
            能力——上传临时文件的会话 `resumable` 为假，那时按钮不出现。 */}
        {sessionId && session && session.pending_files > 0 && session.resumable ? (
          <button
            className="btn tiny"
            disabled={sessionBusy || Boolean(taskId)}
            title={t("接着解析上次没跑完的文件，已完成的条目不会重来")}
            onClick={() => void resumeSession()}
          >
            <Play size={12} />{" "}
            {t("继续解析剩余文件（{n}）", { n: session.pending_files })}
          </button>
        ) : null}
        {result.file_count && result.file_count > 1 ? (
          <span className="stat-inline" title={(result.sources ?? []).join("\n")}>
            {t("{n} 个文件", { n: result.file_count })}
          </span>
        ) : null}
        {/* V4.3.1-W45B：空闲态的「补查知网元数据」收进结果工具条右侧。
            以前它独占一条 36px 高的空 `.cmd-bar.cnki-bar`，左侧还挂着一个孤立的
            图标——没有任务在跑时，那一行除了一个按钮什么都没有。运行/暂停/报错
            才需要那条状态条，空闲态不该为它留一行。 */}
        {sessionId && enrichEntryVisible && enrichState === "IDLE" && !enrich?.error ? (
          <button
            className="btn tiny"
            disabled={enrichBusy}
            title={t("逐条到知网补齐题名 / 作者 / 年份 / 学位信息（单标签页串行，带随机间隔）")}
            onClick={() => void startCnkiEnrich()}
          >
            <SearchCheck size={12} /> {t("补查知网元数据")}
          </button>
        ) : null}
        <PopoverMenu
          label={t("筛选")}
          trigger={<><Filter size={13} /> {t("筛选")}</>}
          active={filterActive}
          items={filterItems}
          width={260}
          align="end"
        />
      </div>

      {/* V4.5 Wave 55：检索全景概览条（仅检索会话有 search_meta 时渲染）。 */}
      {result.search_meta ? (
        <SearchPanoramaBar
          t={t}
          meta={result.search_meta}
          stance={sessionApi.stance}
          setStance={sessionApi.setStance}
          qualityFilter={sessionApi.qualityFilter}
          setQualityFilter={sessionApi.setQualityFilter}
          onOpenCnki={() => void searchApi.openCnkiSearch(result.search_meta?.cnki_query)}
          onCopyCnki={() => {
            void navigator.clipboard.writeText(result.search_meta?.cnki_query ?? "");
            playSound("tap");
          }}
        />
      ) : null}

      {/* V3.5-W24：Agent 交回结论后的摘要条。拦截数必须显示——
          它才是"模型给了 DOI 但没过门"的可见证据。 */}
      {adjudication?.summary ? (
        <div className="cmd-bar adjudicate-bar">
          <Bot size={13} className="muted" />
          <span
            className="badge accent"
            title={adjudication.path ? String(adjudication.path) : undefined}
          >
            {t("Agent 已裁决：确认 {ok} · 恢复 {recovered} · 拒绝 {rejected} · 拦截 {blocked}", {
              ok: adjudication.summary.confirmed,
              recovered: adjudication.summary.recovered,
              rejected: adjudication.summary.rejected,
              blocked: adjudication.summary.blocked,
            })}
          </span>
          {adjudication.auto_validated ? (
            <span
              className="badge warn"
              title={t("这份结果不是通过工具提交的，服务端已就地重新过了一遍 ADR-0002 硬门")}
            >
              {t("已自动复核")}
            </span>
          ) : null}
          <span className="spacer" />
          {adjudicateNotice ? <span className="hint-inline ellip">{adjudicateNotice}</span> : null}
          <button
            className="btn tiny primary"
            disabled={adjudicateApplied || adjudicateBusy}
            title={t("把 confirmed 的行写进列表并勾选；拦截与拒绝只留理由，状态不变")}
            onClick={() => void applyAdjudication()}
          >
            <CheckCheck size={12} /> {adjudicateApplied ? t("已应用") : t("应用到列表")}
          </button>
          <button className="btn tiny subtle" onClick={dismissAdjudication}>
            {t("忽略")}
          </button>
        </div>
      ) : adjudicateBatch || adjudicateNotice ? (
        <div className="cmd-bar adjudicate-bar">
          <Bot size={13} className="muted" />
          {adjudicateNotice ? (
            <span className="hint-inline ellip">{adjudicateNotice}</span>
          ) : null}
          <span className="spacer" />
          {adjudicateBatch && !adjudicateNotice ? (
            <span className="badge">{t("等待侧栏 Agent 提交裁决…")}</span>
          ) : null}
          {adjudicateBatch ? (
            <button className="btn tiny subtle" onClick={dismissAdjudication}>
              {t("停止等待")}
            </button>
          ) : null}
        </div>
      ) : null}

      {/* V4.4-W37B：按需补查知网元数据的状态条。
          V4.3.1-W45B：**只有**运行 / 等人工 / 报错时才画这一条——空闲态的启动按钮
          已经收进上方结果工具条，不再为它留一行 36px 的空条。暂停态仍然要**说人话**
          ——"该你上一步了"，而不是甩一个错误码。 */}
      {sessionId && enrichEntryVisible && (enrichState === "RUNNING"
        || enrichState === "PAUSED_NEED_HUMAN" || Boolean(enrich?.error)) ? (
        <div className="cmd-bar cnki-bar">
          <SearchCheck size={13} className="muted" />
          {enrichState === "PAUSED_NEED_HUMAN" ? (
            <span className="badge warn cnki-pause" title={enrich?.pause_detail ?? ""}>
              {t("需要人工处理：{reason}", {
                reason: t(CNKI_PAUSE_LABEL[enrich?.pause_reason ?? ""] ?? "登录"),
              })}
            </span>
          ) : null}
          {enrichState === "RUNNING" || enrichState === "PAUSED_NEED_HUMAN" ? (
            <span className="hint-inline ellip" title={enrich?.current_title ?? ""}>
              {t("补查 {done} / {total} · 已补齐 {ok}", {
                done: enrich?.completed ?? 0,
                total: enrich?.total ?? 0,
                ok: enrich?.enriched ?? 0,
              })}
            </span>
          ) : null}
          {enrichState === "PAUSED_NEED_HUMAN" ? (
            <span className="hint-inline">{t("请在 Chrome 完成验证后点击继续")}</span>
          ) : null}
          {enrich?.error ? (
            <span className="hint-inline is-warn" title={enrich.error.detail}>
              {enrich.error.code}
            </span>
          ) : null}
          <span className="spacer" />
          {enrichState === "PAUSED_NEED_HUMAN" ? (
            <>
              <button className="btn tiny" onClick={() => void focusChrome()}>
                <ExternalLink size={12} /> {t("切回 Chrome")}
              </button>
              <button
                className="btn tiny primary"
                disabled={enrichBusy}
                onClick={() => void resumeCnkiEnrich()}
              >
                <Play size={12} /> {t("继续")}
              </button>
              <button
                className="btn tiny subtle"
                disabled={enrichBusy}
                onClick={() => void stopCnkiEnrich()}
              >
                <Square size={12} /> {t("停止")}
              </button>
            </>
          ) : enrichState === "RUNNING" ? (
            <button
              className="btn tiny subtle"
              disabled={enrichBusy}
              onClick={() => void stopCnkiEnrich()}
            >
              <Square size={12} /> {t("停止")}
            </button>
          ) : null}
        </div>
      ) : null}

      <div className="table-wrap" ref={resultWrapRef}>
        <table className="table">
          <thead>
            <tr>
              <th className="c-check" />
              <th className="c-num">#</th>
              <th className="c-tier">{t("档")}</th>
              <th className="c-status">{t("状态")}</th>
              <th>{t("DOI / 标识")}</th>
              <th>{t("标题")}</th>
              {showSourceColumn ? <th className="c-source">{t("来源")}</th> : null}
              <th className="c-year">{t("年")}</th>
              <th className="c-ops">{t("操作")}</th>
            </tr>
          </thead>
          <tbody>
            <VirtualRows
              items={rows}
              scrollContainerRef={resultWrapRef}
              colSpan={showSourceColumn ? 9 : 8}
              rowHeight={36}
              expandedIndex={openRowPosition}
              expandedHeight={REVIEW_ROW_HEIGHT}
              renderRow={({ record, index }) => (
                <ResultRow
                  key={`row-${record.row_id ?? index}`}
                  record={record}
                  index={index}
                  isOpen={openIndex === index}
                  canPick={selectable(record)}
                  checked={isSelected(record, index)}
                  showSourceColumn={showSourceColumn}
                  review={openIndex === index ? reviewState : null}
                  actions={rowActions}
                  t={t}
                />
              )}
            />
          </tbody>
        </table>
        {rows.length === 0 ? (
          <EmptyState
            compact
            icon={<Filter size={15} />}
            title={t("无匹配条目")}
            hint={t("放宽筛选条件，或点「重置」回到全部条目")}
          />
        ) : null}
      </div>

      {/* V4.3-W34：会话态的分页续拉。表里只画了前 500 行，但选择集是
          「全部已确认」——所以「加载更多」只是为了看得全，不是为了选得全。 */}
      {sessionId && !showRejected && sessionLoaded < sessionTotal ? (
        <div className="cmd-bar session-more-bar">
          <span className="stat-inline">
            {t("已显示 {shown} / 共 {total} 条", {
              shown: sessionLoaded,
              total: sessionTotal,
            })}
          </span>
          <span className="spacer" />
          <button
            className="btn tiny"
            disabled={sessionBusy}
            onClick={() => void loadSessionPage(true)}
          >
            <ChevronDown size={12} /> {t("加载更多")}
          </button>
        </div>
      ) : null}

      {result.warnings.length ? (
        <p className="empty-note" title={result.warnings.join("\n")}>
          {result.warnings[0]}
        </p>
      ) : null}

      {/* 紧凑底栏：左边"选了多少"，右边三个动作。 */}
      <div className="cmd-bar result-foot">
        <span className="stat-inline">
          {t("已选")} <b>{selectedCount}</b>
        </span>
        <button className="cmd-trigger" onClick={selectAllConfirmed}>
          <CheckCheck size={13} /> {t("全选已确认")}
        </button>
        {note ? <span className="hint-inline ellip">{note}</span> : null}
        <span className="spacer" />
        <button
          className="btn tiny subtle"
          disabled={!selectedCount}
          onClick={() => void copyPickedDois()}
        >
          <Copy size={12} /> {t("复制 DOI 列表")}
        </button>
        <button
          className="btn tiny"
          disabled={adjudicateBusy || !adjudicatePool}
          title={adjudicatePool
            ? t("把这 {n} 条待核实引文写成裁决批次，并唤起侧栏 Agent（结论仍由服务端复核）", {
                n: adjudicatePool,
              })
            : t("没有待核实条目：全部已确认或未找到之外无需裁决")}
          onClick={() => void startAdjudication()}
        >
          <Bot size={12} />{" "}
          {adjudicateBusy
            ? t("正在写裁决批次…")
            : t("侧栏 Agent 裁决（{n} 条待核实）", { n: adjudicatePool })}
        </button>
        <button className="btn primary" disabled={!selectedCount} onClick={() => queue()}>
          <Download size={13} /> {t("送入下载队列 ({n})", { n: selectedCount })}
        </button>
      </div>

      {/* V4.3.1-W43B：目标文献库闸门。选完直接续跑，不用来回切页。 */}
      {libraryGate ? (
        <div className="library-gate" role="alert">
          <div className="library-gate-head">
            <span className="badge warn">{t("先选目标文献库")}</span>
            <span>{t("这批文献要下到哪个库？选好之后直接送入下载队列。")}</span>
            <span className="spacer" />
            <button className="btn tiny subtle" onClick={() => setLibraryGate(false)}>
              {t("取消")}
            </button>
          </div>
          <div className="library-gate-list">
            {libraries.map((library) => (
              <button
                key={library.id}
                className="btn tiny"
                onClick={() => {
                  onTargetLibraryChange?.(library.id);
                  setLibraryGate(false);
                  queue(library.id);
                }}
              >
                {library.name}
              </button>
            ))}
          </div>
        </div>
      ) : null}
    </div>
  ) : (
    <div className="card">
      <div className="card-head">
        <span className="card-title">{t("解析结果")}</span>
      </div>
      {/* V4.1-W29：角落里那句孤零零的灰字换成居中的空状态。文案一字未改——
          i18n 契约与既有断言要求它原样存在——变的只是形态。 */}
      <EmptyState
        icon={<Search size={18} />}
        title={t("解析结果会显示在这里")}
        hint={t("粘贴 DOI、引文或拖入文件后，这里会列出解析出的每一条书目")}
      />
    </div>
  );

  return (
    <div className="page discover-page">
      <ModuleGrid
        ref={gridRef}
        page="discover"
        hideBar
        presets={presets}
        onPresetChange={setGridPreset}
        modules={[
          {
            id: "input",
            title: t("导入与解析"),
            minW: 4,
            minH: 1,
            /* V4.1-W29：解析完成后输入条折叠成 36px 摘要行。折叠态必须**自然高度**，
               否则 `grid-row: span 2` 会给它留 240px，摘要行下面挂着一大块死空白。 */
            autoHeight: true,
            node: (
              <div
                className={`card discover-input${dropping ? " is-hot" : ""}${
                  inputMode === "parse" && inputCollapsed && result && !isSearchSession
                    ? " is-collapsed"
                    : ""
                }`}
                onDragOver={(event) => {
                  event.preventDefault();
                  setDropping(true);
                }}
                onDragLeave={() => setDropping(false)}
                onDrop={(event) => {
                  event.preventDefault();
                  setDropping(false);
                  const dropped = Array.from(event.dataTransfer.files ?? []);
                  if (dropped.length) stageFiles(dropped);
                }}
              >
                <div className="cmd-bar search-mode-bar" role="tablist" aria-label={t("检索或解析")}>
                  <div className="seg-control">
                    <button
                      type="button"
                      role="tab"
                      aria-selected={inputMode === "search"}
                      className={inputMode === "search" ? "is-active" : ""}
                      onClick={() => {
                        if (inputMode !== "search") playSound("tap");
                        setInputMode("search");
                      }}
                    >
                      {t("文献检索")}
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={inputMode === "parse"}
                      className={inputMode === "parse" ? "is-active" : ""}
                      onClick={() => {
                        if (inputMode !== "parse") playSound("tap");
                        setInputMode("parse");
                      }}
                    >
                      {t("引文与文件解析")}
                    </button>
                  </div>
                </div>
                {inputMode === "search" ? (
                  <DiscoverSearchPanel
                    t={t}
                    controller={searchApi}
                    collapsed={inputCollapsed && Boolean(result) && isSearchSession}
                    onExpand={() => setInputCollapsed(false)}
                  />
                ) : inputCollapsed && result && !isSearchSession ? (
                  <DiscoverInputSummary {...inputPanelProps} />
                ) : (
                  <DiscoverInputExpanded {...inputPanelProps} />
                )}
              </div>
            ),
          },
          {
            id: "zotero",
            title: t("Zotero 缺 PDF 回流"),
            minW: 4,
            minH: 2,
            autoHeight: true,
            node: (
              <ZoteroImportBar
                t={t}
                onOpenHelp={onOpenHelp}
                onOpenQueue={onOpenQueue}
                zoteroMissing={zoteroMissing}
                zoteroCollectionList={zoteroCollectionList}
                zoteroCollection={zoteroCollection}
                setZoteroCollection={setZoteroCollection}
                zoteroPicked={zoteroPicked}
                zoteroBusy={zoteroBusy}
                zoteroNotice={zoteroNotice}
                zoteroImported={zoteroImported}
                libraries={libraries}
                targetLibrary={targetLibrary}
                setTargetLibrary={setTargetLibrary}
                scanZoteroMissing={scanZoteroMissing}
                toggleZoteroItem={toggleZoteroItem}
                zoteroAllPicked={zoteroAllPicked}
                pickAllZotero={pickAllZotero}
                openInZotero={openInZotero}
                importZoteroMissing={importZoteroMissing}
              />
            ),
          },
          {
            /* V4.3.1-W45B：知网读取条拆成独立模块。
               以前它和 Zotero 条用裸 Fragment 拼在同一个格子里——两条之间零间距、
               挤在一起，用户也没法单独拖拽或隐藏。拆开之后各有自己的格子，
               布局编辑模式里能独立摆放。 */
            id: "cnki",
            title: t("知网页面读取"),
            minW: 4,
            minH: 2,
            autoHeight: true,
            /* V4.4-W37B：知网 CDP 读取条。与 Zotero 条同级、默认折叠、风格一致——
                它是**读取**用户已经打开的那一页，不是又一个爬虫入口。 */
            node: (
              <CollapsibleBar
                title={t("从浏览器知网页面读取（Chrome :9333）")}
                summary={cnkiNotice || t("只读你已经打开的那一页 · 不检索、不绕过人机验证")}
                badge={cnkiNeedHuman ? t("需人工") : undefined}
              >
                <div className="card">
                  <div className="card-head">
                    <span className="card-title">{t("读取范围")}</span>
                    <span className="spacer" />
                    <span className="hint-inline">
                      {t("只读当前标签页：登录与验证码仍由你在 Chrome 里完成")}
                    </span>
                  </div>
                  <div className="toolbar">
                    <span className="field-label">{t("页数")}</span>
                    <input
                      className="input number"
                      type="number"
                      min={1}
                      max={10}
                      value={cnkiPages}
                      onChange={(event) => setCnkiPages(
                        Math.min(10, Math.max(1, Number(event.target.value) || 1)),
                      )}
                    />
                    <span className="spacer" />
                    <button
                      className="btn primary"
                      disabled={cnkiBusy}
                      onClick={() => void captureCnki()}
                    >
                      <SearchCheck size={13} /> {cnkiBusy ? t("处理中…") : t("读取当前知网页")}
                    </button>
                  </div>
                  {cnkiNeedHuman ? (
                    <div className="cnki-pause">
                      <strong>
                        {t("需要人工处理：{reason}", {
                          reason: t(CNKI_PAUSE_LABEL[cnkiNeedHuman.reason] ?? "登录"),
                        })}
                      </strong>
                      <span className="hint-inline">
                        {cnkiNeedHuman.detail || t("请在校园网 Chrome 完成登录或验证后重试")}
                      </span>
                      <button className="btn tiny" onClick={() => void focusChrome()}>
                        <ExternalLink size={12} /> {t("切回 Chrome")}
                      </button>
                    </div>
                  ) : null}
                </div>
              </CollapsibleBar>
            ),
          },
          {
            id: "results",
            title: t("解析结果"),
            minW: 4,
            minH: 3,
            node: resultBody,
          },
        ]}
      />
    </div>
  );
}
