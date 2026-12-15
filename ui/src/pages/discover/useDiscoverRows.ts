/**
 * Wave 50B-2：结果行的派生、选择集与行内动作。
 *
 * 统计口径有两条，本地态从 `records` 现算，会话态一律以服务端 `counts` 为准——
 * `records` 只是已加载的那一页，现算出来的数会和表里的行对不上。选择集同理：
 * 会话态按 `row_id` 判断（没加载到内存里的行也在选择集里），本地态按下标。
 */
import { useCallback, useMemo } from "react";
import { ApiError, api } from "../../api";
import { playSound } from "../../sound";
import { isQueueableRecord } from "../../lib/workKey";
import type {
  BibRecordDict,
  DiscoverPayload,
  DiscoverySessionSummary,
  LookupPayload,
  SessionSelection,
} from "../../types";
import {
  TIER_ORDER,
  defaultSelection,
  isAdjudicatedRejected,
  isDoiLike,
  stripDoiPrefix,
  type Status,
  type T,
} from "./constants";

export interface DiscoverRowsOptions {
  t: T;
  records: BibRecordDict[];
  setRecords: (updater: BibRecordDict[] | ((current: BibRecordDict[]) => BibRecordDict[])) => void;
  pristine: BibRecordDict[];
  selected: Set<number>;
  setSelected: (updater: Set<number> | ((current: Set<number>) => Set<number>)) => void;
  tier: string;
  status: "all" | Status;
  query: string;
  sourceFilter: string;
  showRejected: boolean;
  openIndex: number | null;
  setOpenIndex: (value: number | null) => void;
  draftDoi: string;
  setDraftDoi: (value: string) => void;
  setLookupBusy: (value: boolean) => void;
  setLookup: (value: LookupPayload | null) => void;
  setNote: (value: string) => void;
  sessionId: string | null;
  session: DiscoverySessionSummary | null;
  result: DiscoverPayload | null;
  serverCounts: DiscoverPayload["counts"] | null;
  serverTierCounts: Record<string, number> | null;
  exportableTotal: number;
  allConfirmedSelected: boolean;
  setAllConfirmedSelected: (value: boolean) => void;
  excludedRowIds: Set<string>;
  includedRowIds: Set<string>;
  setExcludedRowIds: (updater: Set<string> | ((current: Set<string>) => Set<string>)) => void;
  setIncludedRowIds: (updater: Set<string> | ((current: Set<string>) => Set<string>)) => void;
  persistRow: (index: number, patch: Record<string, unknown>) => Promise<void>;
}

export function useDiscoverRows({
  t,
  records,
  setRecords,
  pristine,
  selected,
  setSelected,
  tier,
  status,
  query,
  sourceFilter,
  showRejected,
  openIndex,
  setOpenIndex,
  draftDoi,
  setDraftDoi,
  setLookupBusy,
  setLookup,
  setNote,
  sessionId,
  session,
  result,
  serverCounts,
  serverTierCounts,
  exportableTotal,
  allConfirmedSelected,
  setAllConfirmedSelected,
  excludedRowIds,
  includedRowIds,
  setExcludedRowIds,
  setIncludedRowIds,
  persistRow,
}: DiscoverRowsOptions) {
  /* 统计一律从当前 records 现算：后端给的 counts/tier_counts 是解析那一刻的
     快照，人工确认后不跟着变，芯片上就会出现「已确认 7」但表里只有 6 行。
     V4.3-W34：会话态反过来——`records` 只是已加载的那一页，统计必须以服务端
     `counts` 为准，否则「已确认 1,590」会和表里那 500 行对不上。 */
  const counts = useMemo(() => {
    if (sessionId && serverCounts) return serverCounts;
    const out = { total: records.length, confirmed: 0, review: 0, not_found: 0 };
    for (const record of records) {
      if (record.confirmation_status === "review") out.review += 1;
      else if (record.confirmation_status === "not_found") out.not_found += 1;
      else out.confirmed += 1;
    }
    return out;
  }, [sessionId, serverCounts, records]);

  const tierCounts = useMemo(() => {
    if (sessionId && serverTierCounts) return serverTierCounts;
    const out: Record<string, number> = {};
    for (const record of records) {
      const key = record.tier ?? "C";
      out[key] = (out[key] ?? 0) + 1;
    }
    return out;
  }, [sessionId, serverTierCounts, records]);

  const tiers = useMemo(() => {
    const known = TIER_ORDER.filter((name) => tierCounts[name]);
    const extra = Object.keys(tierCounts).filter((name) => !TIER_ORDER.includes(name));
    return [...known, ...extra];
  }, [tierCounts]);

  /** 批量结果的来源清单：后端给的顺序就是合并顺序，不重排。 */
  const sourceNames = useMemo(
    () => session?.sources ?? result?.sources ?? [],
    [session, result],
  );

  /* 只有在"确实是批量"时才多画一列：单文件解析多一列空白纯属噪音。 */
  const showSourceColumn = useMemo(
    () => sourceNames.length > 1 || records.some((record) => (record.source_count ?? 0) >= 2),
    [sourceNames, records],
  );

  const rows = useMemo(() => {
    const out: Array<{ record: BibRecordDict; index: number }> = [];
    if (sessionId) {
      // 会话态：筛选已经由服务端做完（`loadSessionPage` 带着 status/tier/source/q
      // 去查的），这里原样输出——再过一遍本地过滤器只会把已经对的结果筛掉。
      records.forEach((record, index) => out.push({ record, index }));
      return out;
    }
    const needle = query.trim().toLowerCase();
    records.forEach((record, index) => {
      // V4.0-W26：「Agent 已拒」是一个**口径**，不是叠加的第三层芯片。开启时只
      // 看被拒/被拦的行，其余筛选条件照常生效（用户可以再按档位收窄）。
      if (showRejected && !isAdjudicatedRejected(record)) return;
      if (tier !== "all" && (record.tier ?? "C") !== tier) return;
      if (status !== "all" && record.confirmation_status !== status) return;
      if (sourceFilter !== "all" && !(record.sources ?? []).includes(sourceFilter)) return;
      if (needle) {
        const hay = `${record.doi ?? ""} ${record.title ?? ""} ${record.raw_citation ?? ""}`
          .toLowerCase();
        if (!hay.includes(needle)) return;
      }
      out.push({ record, index });
    });
    return out;
  }, [sessionId, records, tier, status, query, sourceFilter, showRejected]);

  /** V4.4-W35B：口径与后端 `is_queueable` 一致——带 DOI 的老文献一条不丢，
   *  无 DOI 但已确认的中文文献也能勾选、全选、送入下载队列。 */
  const selectable = (record: BibRecordDict) => isQueueableRecord(record);

  /**
   * V4.3-W34：一行到底勾没勾。
   *
   * 会话态按 `row_id` 判断（所以未加载的行也在选择集里），本地态按下标判断。
   * `allConfirmedSelected` 为真时，未被排除的已确认行全部算选中——这正是
   * `defaultSelection` 的语义，只是它不再需要把 10,000 行都读进内存。
   */
  const isSelected = useCallback((record: BibRecordDict, index: number): boolean => {
    const rowId = record.row_id;
    if (sessionId && rowId) {
      if (allConfirmedSelected) return !excludedRowIds.has(rowId);
      return includedRowIds.has(rowId);
    }
    return selected.has(index);
  }, [sessionId, allConfirmedSelected, excludedRowIds, includedRowIds, selected]);

  /** 当前选择集的服务端表达：`all_confirmed` / `exclude_row_ids` / `include_row_ids`。 */
  const currentSelection = useCallback((): SessionSelection => {
    if (allConfirmedSelected) {
      return excludedRowIds.size
        ? { mode: "exclude_row_ids", row_ids: Array.from(excludedRowIds) }
        : { mode: "all_confirmed" };
    }
    return { mode: "include_row_ids", row_ids: Array.from(includedRowIds) };
  }, [allConfirmedSelected, excludedRowIds, includedRowIds]);

  /** 送进 Stage-2 的条数：会话态用服务端口径，本地态就是勾了几个。 */
  const selectedCount = useMemo(() => {
    if (!sessionId) return selected.size;
    return allConfirmedSelected
      ? Math.max(0, exportableTotal - excludedRowIds.size)
      : includedRowIds.size;
  }, [sessionId, allConfirmedSelected, exportableTotal, excludedRowIds, includedRowIds, selected]);

  /** 把一行设成"勾上 / 不勾"——不配音，音效由调用方按一次手势决定。 */
  const setRowChecked = (index: number, want: boolean) => {
    const record = records[index];
    const rowId = sessionId ? record?.row_id : undefined;
    if (sessionId && rowId) {
      if (allConfirmedSelected) {
        setExcludedRowIds((current) => {
          const next = new Set(current);
          if (want) next.delete(rowId);
          else next.add(rowId);
          return next;
        });
      } else {
        setIncludedRowIds((current) => {
          const next = new Set(current);
          if (want) next.add(rowId);
          else next.delete(rowId);
          return next;
        });
      }
      return;
    }
    setSelected((current) => {
      if (want === current.has(index)) return current;
      const next = new Set(current);
      if (want) next.add(index);
      else next.delete(index);
      return next;
    });
  };

  const toggle = (index: number) => {
    playSound("toggle");
    setRowChecked(index, !isSelected(records[index], index));
  };

  /* V4.3.1-W43B（Q5）：结果行的多选统一走 `useMultiSelect`——**受控模式**。
   *
   * Hook 只负责锚点、区间连选与刷选收尾；状态仍由本页持有：本地态是
   * `Set<number>` 下标，会话态是 `excludedRowIds` / `includedRowIds` 两套
   * `row_id` 集合，三者都经 `isSelected()` 归一，Hook 不需要知道它们的存在。
   *
   * `visibleIds` 只收**可选**的行：不可入队的行（未确认 / 缺书目信息）复选框是
   * 灰的，区间连选与刷选都不该顺手把它们带上。 */
  const selectableRowKeys = useMemo(
    () => rows.filter((row) => selectable(row.record)).map((row) => String(row.index)),
    [rows],
  );
  const selectedRowKeys = useMemo(() => {
    const out = new Set<string>();
    rows.forEach(({ record, index }) => {
      if (selectable(record) && isSelected(record, index)) out.add(String(index));
    });
    return out;
  }, [rows, isSelected]);
  const applyRowSelection = (next: Set<string>) => {
    /* 逐行**幂等**落地，而不是只写"变了的行"：连续两个 pointer 事件可能落在
       同一次渲染之前，第二个 `next` 是基于旧状态算的——只补差集会把前一个
       事件刚做的改动冲掉。`setRowChecked` 自己会在状态已对时直接返回。 */
    let changed = false;
    rows.forEach(({ record, index }) => {
      if (!selectable(record)) return;
      const want = next.has(String(index));
      if (want !== isSelected(record, index)) changed = true;
      setRowChecked(index, want);
    });
    // 一次手势只响一次：刷选逐行经过时不能变成一串噪音。
    if (changed) playSound("toggle");
  };

  const selectAllConfirmed = () => {
    playSound("tap");
    if (sessionId) {
      // 会话态的「全选已确认」不依赖已加载的行：一条 `all_confirmed` 就够了。
      setAllConfirmedSelected(true);
      setExcludedRowIds(new Set());
      setIncludedRowIds(new Set());
      return;
    }
    setSelected(defaultSelection(records));
  };

  /** 人工判定：状态→confirmed、来源→human、档位→B，并顺手勾上（下一步就是入队）。
   *  V4.3-W34：会话态同步 PATCH 回 `sessions.sqlite3`——刷新页面或送 Stage-2 时
   *  人工确认绝不丢失。 */
  const confirmRow = (index: number) => {
    setRecords((current) => current.map((record, i) => (i === index
      ? { ...record, confirmation_status: "confirmed", decided_by: "human", tier: "B" }
      : record)));
    if (sessionId) {
      const rowId = records[index]?.row_id;
      if (rowId) {
        if (allConfirmedSelected) {
          setExcludedRowIds((current) => {
            const next = new Set(current);
            next.delete(rowId);
            return next;
          });
        } else {
          setIncludedRowIds((current) => new Set(current).add(rowId));
        }
      }
    } else {
      setSelected((current) => new Set(current).add(index));
    }
    void persistRow(index, {
      confirmation_status: "confirmed", decided_by: "human", tier: "B",
    });
    setNote(t("已标记为人工确认"));
  };

  /** 撤销＝回滚到解析那一刻的这条原始记录，不猜「上一版」。 */
  const undoRow = (index: number) => {
    const source = pristine[index];
    if (!source) return;
    setRecords((current) => current.map((record, i) => (i === index ? { ...source } : record)));
    if (sessionId) {
      const rowId = source.row_id;
      if (rowId) {
        if (allConfirmedSelected) {
          setExcludedRowIds((current) => {
            const next = new Set(current);
            if (selectable(source)) next.delete(rowId);
            else next.add(rowId);
            return next;
          });
        } else {
          setIncludedRowIds((current) => {
            const next = new Set(current);
            if (selectable(source)) next.add(rowId);
            else next.delete(rowId);
            return next;
          });
        }
      }
    } else {
      setSelected((current) => {
        const next = new Set(current);
        if (selectable(source)) next.add(index);
        else next.delete(index);
        return next;
      });
    }
    void persistRow(index, { ...source });
    setLookup(null);
    setDraftDoi(stripDoiPrefix(source.doi ?? ""));
    setNote(t("已撤销人工确认"));
  };

  const toggleReview = (index: number) => {
    if (openIndex === index) {
      setOpenIndex(null);
      setNote("");
      return;
    }
    setOpenIndex(index);
    setDraftDoi(stripDoiPrefix(records[index]?.doi ?? ""));
    setLookup(null);
    setNote("");
  };

  const copyDoi = async (doi: string) => {
    try {
      await navigator.clipboard.writeText(doi);
      setNote(t("已复制 DOI"));
    } catch {
      setNote(t("无法写入剪贴板，请手动选中复制"));
    }
  };

  /** 联网只查注册接口（Crossref→OpenAlex），查到什么就填什么，查不到留白。 */
  const lookupRow = async (index: number) => {
    const doi = stripDoiPrefix(draftDoi);
    if (!isDoiLike(doi)) {
      setNote(t("DOI 形状不合法：应以 10.xxxx/ 开头"));
      return;
    }
    setLookupBusy(true);
    setNote("");
    try {
      const payload = await api.post<LookupPayload>("/api/discover/lookup-doi", { doi });
      setLookup(payload);
      if (!payload.found) {
        setNote(t("注册接口没有返回书目，仍需人工核对"));
        return;
      }
      const meta = payload.metadata;
      const patched: BibRecordDict = { ...records[index], doi: payload.doi };
      if (meta.title) patched.title = meta.title;
      if (meta.first_author_family) patched.first_author_family = meta.first_author_family;
      if (meta.authors.length) patched.authors = meta.authors;
      if (typeof meta.year === "number") patched.year = meta.year;
      if (meta.journal) patched.journal = meta.journal;
      if (meta.volume) patched.volume = meta.volume;
      if (meta.pages) patched.pages = meta.pages;
      if (meta.kind) patched.kind = meta.kind;
      setRecords((current) => current.map((item, i) => (i === index ? patched : item)));
      // V4.3-W34：补出来的书目也要落库，否则刷新一次就白查了。
      void persistRow(index, {
        doi: payload.doi,
        title: patched.title,
        first_author_family: patched.first_author_family,
        authors: patched.authors,
        year: patched.year,
        journal: patched.journal,
        volume: patched.volume,
        pages: patched.pages,
        kind: patched.kind,
      });
      setNote(t("已按注册接口补全书目"));
    } catch (caught) {
      setLookup(null);
      setNote(caught instanceof ApiError
        ? t("查询失败：{msg}", { msg: caught.message })
        : t("查询失败：网络不可用"));
    } finally {
      setLookupBusy(false);
    }
  };

  /** 人工核实落定：合法 DOI 就顺手写回去，然后确认＋勾选。 */
  const markVerified = (index: number) => {
    const doi = stripDoiPrefix(draftDoi);
    setRecords((current) => current.map((record, i) => {
      if (i !== index) return record;
      return {
        ...record,
        ...(isDoiLike(doi) ? { doi } : {}),
        confirmation_status: "confirmed",
        decided_by: "human",
        tier: "B",
      };
    }));
    if (sessionId) {
      const rowId = records[index]?.row_id;
      if (rowId) {
        if (allConfirmedSelected) {
          setExcludedRowIds((current) => {
            const next = new Set(current);
            next.delete(rowId);
            return next;
          });
        } else {
          setIncludedRowIds((current) => new Set(current).add(rowId));
        }
      }
    } else {
      setSelected((current) => new Set(current).add(index));
    }
    void persistRow(index, {
      ...(isDoiLike(doi) ? { doi } : {}),
      confirmation_status: "confirmed",
      decided_by: "human",
      tier: "B",
    });
    setNote(t("已核实并勾选"));
  };

  /** 已勾选条目里的裸 DOI，去重后按行输出：丢进别的工具一次粘完。
   *  V4.3-W34：会话态下这只是**已加载那几页**的 DOI，真正的完整列表由
   *  `copyPickedDois` 走 `/export-dois` 在服务端算。 */
  const pickedDois = useMemo(() => {
    const out: string[] = [];
    records.forEach((record, index) => {
      if (!isSelected(record, index) || !selectable(record)) return;
      const doi = stripDoiPrefix(record.doi ?? "");
      if (doi && !out.includes(doi)) out.push(doi);
    });
    return out;
  }, [records, isSelected]);

  const copyPickedDois = async () => {
    try {
      let dois = pickedDois;
      if (sessionId) {
        // 会话态：即使只预览了前 500 行，复制出来的也必须是完整的 5,000 条——
        // 筛选与去重都在库里做，前端一个字节都不多拉。
        const payload = await api.exportSessionDois(sessionId, currentSelection());
        dois = payload.dois;
      }
      if (!dois.length) return;
      await navigator.clipboard.writeText(dois.join("\n"));
      setNote(t("已复制 {n} 条 DOI", { n: dois.length }));
    } catch {
      setNote(t("无法写入剪贴板，请手动选中复制"));
    }
  };

  return {
    counts,
    tierCounts,
    tiers,
    sourceNames,
    showSourceColumn,
    rows,
    selectable,
    isSelected,
    currentSelection,
    selectedCount,
    setRowChecked,
    toggle,
    selectableRowKeys,
    selectedRowKeys,
    applyRowSelection,
    selectAllConfirmed,
    confirmRow,
    undoRow,
    toggleReview,
    copyDoi,
    lookupRow,
    markVerified,
    pickedDois,
    copyPickedDois,
  };
}
