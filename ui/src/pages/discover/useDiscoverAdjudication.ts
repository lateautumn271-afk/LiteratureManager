/**
 * Wave 50B-2：侧栏 Agent 裁决（V3.5-W24 / V4.0-W26）。
 *
 * 脚本只写一个批次文件，真正的判断发生在用户看得见的侧栏里，结论回来还要过服务端的
 * ADR-0002 硬门。这一层只做三件事：送提示词、轮询结果、把 confirmed 的行应用到列表
 * （`pristine` 一个字节都不动，撤销随时能回滚）。
 *
 * 没有这一层时，"模型说这篇是它"就等于"入库"，那是 v7.2–v7.7 那条子进程链路的
 * 老毛病；现在 blocked / rejected 也是正式结论，页面上必须如实显示。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, api } from "../../api";
import { playSound } from "../../sound";
import type {
  AdjudicationResultPayload,
  BibRecordDict,
  DiscoverPayload,
} from "../../types";
import { isAdjudicatedRejected, isUnadjudicated, type T } from "./constants";

export interface DiscoverAdjudicationOptions {
  t: T;
  records: BibRecordDict[];
  setRecords: (updater: BibRecordDict[] | ((current: BibRecordDict[]) => BibRecordDict[])) => void;
  setSelected: (updater: Set<number> | ((current: Set<number>) => Set<number>)) => void;
  result: DiscoverPayload | null;
  sessionId: string | null;
  onSendToTerminal: (prompt: string) => Promise<void>;
  loadSessionPage: (append: boolean) => Promise<void>;
  refreshSession: (id: string) => Promise<void>;
  setServerCounts: (value: DiscoverPayload["counts"] | null) => void;
  setServerTierCounts: (value: Record<string, number> | null) => void;
  setNote: (value: string) => void;
  setShowRejected: (value: boolean) => void;
  sessionOffsetRef: { current: number };
  autoAdjudicate: boolean;
}

export function useDiscoverAdjudication({
  t,
  records,
  setRecords,
  setSelected,
  result,
  sessionId,
  onSendToTerminal,
  loadSessionPage,
  refreshSession,
  setServerCounts,
  setServerTierCounts,
  setNote,
  setShowRejected,
  sessionOffsetRef,
  autoAdjudicate,
}: DiscoverAdjudicationOptions) {
  /* ---------------------------------------------- V3.5-W24 / V4.0-W26 ----
   * 侧栏 Agent 裁决的全部状态。声明放在这里（而不是裁决代码块旁边）是因为
   * `applyTerminal` 需要调用 `resetAdjudicationState()`，而它定义得更早——
   * `useCallback` 的依赖数组在渲染期求值，后声明的 `const` 会撞上 TDZ。
   */
  const [adjudicateBusy, setAdjudicateBusy] = useState(false);
  const [adjudicateNotice, setAdjudicateNotice] = useState("");
  const [adjudicateBatch, setAdjudicateBatch] = useState("");
  const [adjudication, setAdjudication] = useState<AdjudicationResultPayload | null>(null);
  const [adjudicateApplied, setAdjudicateApplied] = useState(false);
  const autoAdjudicatedRef = useRef<DiscoverPayload | null>(null);

  /** 一批新结果落地 / 清空时归零：批次、结果、提示语、自动裁决闸门全部复位。 */
  const resetAdjudicationState = useCallback(() => {
    setAdjudicateBatch("");
    setAdjudication(null);
    setAdjudicateApplied(false);
    setAdjudicateNotice("");
    autoAdjudicatedRef.current = null;
  }, []);

  /**
   * V4.0-W26：清掉**非 confirmed** 行上的裁决标记。
   *
   * 只给"我想把被拒的再送一遍"这种显式选择用。confirmed 的行不动：它们的
   * `adjudication_verdict === "confirmed"` 与 `confirmation_status` 是同一件事，
   * 清掉就等于把已确认的条目重新变成待核实。
   */
  const resetAdjudicationMarks = useCallback(() => {
    let cleared = 0;
    setRecords((current) => current.map((record) => {
      if (record.confirmation_status === "confirmed" || !record.adjudication_verdict) {
        return record;
      }
      cleared += 1;
      const { adjudication_verdict: _verdict, adjudication_reason: _reason, ...rest } = record;
      return rest;
    }));
    setShowRejected(false);
    resetAdjudicationState();
    setNote(t("已重置 {n} 条裁决标记", { n: cleared }));
    playSound("tap");
  }, [resetAdjudicationState, t]);

  /** V4.0-W26：只数**还没有结论**的行。被拒/被拦的行不再回到池子里。 */
  const pendingCount = useMemo(() => records.filter(isUnadjudicated).length, [records]);

  /** 被拒 + 被拦的总数：「筛选 ▾」里的入口与徽章都用它。 */
  const adjudicatedRejectedCount = useMemo(
    () => records.filter(isAdjudicatedRejected).length,
    [records],
  );

  const startAdjudication = useCallback(async () => {
    if (adjudicateBusy) return;
    let body: Parameters<typeof api.adjudicatePrepare>[0];
    if (sessionId) {
      // V4.3-W34：零 413——请求体只有一个 `session_id`（< 1 KiB）。待裁决行、锚点、
      // 来源名全由服务端从会话库里取，前端不再回传几百 KB 到几 MB 的 records。
      // 「有没有待裁决条目」也交给服务端回答：本地那几百行算出来的数不准。
      body = { session_id: sessionId };
    } else {
      if (!records.length) return;
      // `row_id` 是这一轮唯一的对账键。缺了就先补一个（后端对缺省值用同一个公式），
      // 否则 Agent 提交回来的结论无法安全落回某一行——宁可当场补齐，不做模糊匹配。
      const staged = records.map((record, index) => (
        record.row_id
          ? record
          : { ...record, row_id: `r${String(index + 1).padStart(4, "0")}` }
      ));
      if (staged.some((record, index) => record !== records[index])) setRecords(staged);
      // V4.0-W26：**只发还没有结论的行**。这是"同一批被拒条目被无限重发"的正面修复：
      // 游标必须真的前进（378 → 278 → 178 → 78 → 0），否则第二次点击就是在重放。
      const pending = staged.filter(isUnadjudicated);
      // 锚点仍然取**全部**已确认标题：它们提供"同一份参考目录里已确认的著作"上下文，
      // 与被裁决的行是不是同一批无关。
      const anchors = staged
        .filter((record) => record.confirmation_status === "confirmed" && record.title)
        .map((record) => String(record.title));
      const excludeRowIds = staged
        .filter((record) => Boolean(record.adjudication_verdict) && record.row_id)
        .map((record) => String(record.row_id));
      if (!pending.length) {
        setAdjudicateNotice(t("没有待裁决条目：全部都有结论了"));
        return;
      }
      body = {
        records: pending,
        source_name: result?.source_name ?? "",
        anchors,
        exclude_row_ids: excludeRowIds,
      };
    }

    setAdjudicateBusy(true);
    setAdjudicateNotice("");
    setAdjudication(null);
    setAdjudicateApplied(false);
    try {
      const payload = await api.adjudicatePrepare(body);
      if (!payload.total) {
        setAdjudicateNotice(t("没有待裁决条目：全部都有结论了"));
        return;
      }
      setAdjudicateBatch(payload.batch_id);
      setAdjudicateNotice(
        t("裁决批次已就绪：{n} 条（择一 {d} / 补 DOI {r}）", {
          n: payload.total,
          d: payload.decide_count,
          r: payload.recover_count,
        }),
      );
      try {
        await onSendToTerminal(payload.prompt);
      } catch {
        // 批次已经落盘了：终端起不来不影响 Agent 自己按技能去读。
        setAdjudicateNotice(t("批次已写好，但侧栏终端不可用：请手动把提示词粘贴进终端"));
      }
    } catch (caught) {
      setAdjudicateNotice(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("写裁决批次失败"));
      playSound("warn");
    } finally {
      setAdjudicateBusy(false);
    }
  }, [sessionId, records, result, onSendToTerminal, adjudicateBusy, t]);

  /* 2.5 秒一轮：Agent 提交是个外部事件，除了轮询没有别的信号。
     found 一次就停——结果不会原地改写，用户还没点「应用到列表」时更不该再拉。 */
  useEffect(() => {
    if (!adjudicateBatch) return undefined;
    let closed = false;
    let timer: number | null = null;
    const tick = async () => {
      if (closed) return;
      let landed = false;
      try {
        const payload = await api.adjudicateResult(adjudicateBatch);
        if (closed) return;
        if (payload.found && (payload.decisions?.length ?? 0) > 0) {
          setAdjudication(payload);
          setAdjudicateNotice("");
          landed = true;
        }
      } catch {
        // 轮询失败不打扰：Agent 可能正写到一半，下一轮再试。
      }
      if (closed || landed) return;
      timer = window.setTimeout(() => void tick(), 2500);
    };
    void tick();
    return () => {
      closed = true;
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [adjudicateBatch]);

  /* 打开「解析后自动唤起侧栏裁决」时，一次解析只自动发起一次（ref 闸门防重入）。 */
  useEffect(() => {
    if (!autoAdjudicate || !result) return;
    if (autoAdjudicatedRef.current === result) return;
    autoAdjudicatedRef.current = result;
    if (records.some(isUnadjudicated)) {
      void startAdjudication();
    }
  }, [autoAdjudicate, result, records, startAdjudication]);

  const applyAdjudication = useCallback(async () => {
    const decisions = adjudication?.decisions ?? [];
    if (!decisions.length) return;
    if (sessionId) {
      // V4.3-W34：会话态不在前端"应用到列表"——结论由服务端原子写回
      // `sessions.sqlite3`，然后刷新当前可见页与统计。这样刷新页面、或者送 Stage-2
      // 拿到的都是库里的那份，不依赖一次内存里的 apply。
      setAdjudicateBusy(true);
      try {
        const payload = await api.adjudicateApply(sessionId, adjudicateBatch || undefined);
        if (!payload.found) {
          setAdjudicateNotice(t("Agent 还没提交这一批裁决"));
          return;
        }
        setServerCounts(payload.counts);
        setServerTierCounts(payload.tier_counts);
        setAdjudicateApplied(true);
        setAdjudicateNotice(t("已应用 Agent 裁决：确认 {n} 条，其余保留原状态", {
          n: payload.confirmed ?? 0,
        }));
        playSound("success");
        setAdjudicateBatch("");
        sessionOffsetRef.current = 0;
        await loadSessionPage(false);
        await refreshSession(sessionId);
      } catch (caught) {
        setAdjudicateNotice(caught instanceof ApiError
          ? `${caught.code} ${caught.message}`
          : t("应用裁决失败"));
        playSound("warn");
      } finally {
        setAdjudicateBusy(false);
      }
      return;
    }
    const byRow = new Map(decisions.map((decision) => [decision.row_id, decision]));
    // 先算清楚"哪几行真的会变成 confirmed"：setState 的 updater 是延迟执行的，
    // 在里面累加计数会在 StrictMode 下重复，也会让提示语永远是 0。
    const acceptedIndexes = new Set<number>();
    records.forEach((record, index) => {
      const decision = record.row_id ? byRow.get(record.row_id) : undefined;
      if (decision?.verdict === "confirmed" && decision.doi) acceptedIndexes.add(index);
    });
    setRecords((current) => current.map((record) => {
      const decision = record.row_id ? byRow.get(record.row_id) : undefined;
      if (!decision) return record;
      // V4.0-W26：**三种结论都要落标记**。`rejected` / `blocked` 也是结论——只记
      // 理由而不记 verdict，下一批就会把它们重新算进"待裁决"，这正是游标卡死的
      // 原因。`adjudication_verdict` 是游标，`adjudication_reason` 是给人看的说明。
      const verdict = decision.verdict;
      const reason = decision.reason;
      if (verdict !== "confirmed" || !decision.doi) {
        return { ...record, adjudication_verdict: verdict, adjudication_reason: reason };
      }
      const meta = decision.metadata ?? {};
      const patched: BibRecordDict = {
        ...record,
        doi: decision.doi,
        confirmation_status: "confirmed",
        decided_by: "llm",
        tier: "B",
        adjudication_verdict: "confirmed",
        adjudication_reason: reason,
      };
      if (meta.title) patched.title = meta.title;
      if (meta.first_author_family) patched.first_author_family = meta.first_author_family;
      if (meta.authors?.length) patched.authors = meta.authors;
      if (typeof meta.year === "number") patched.year = meta.year;
      if (meta.journal) patched.journal = meta.journal;
      if (meta.volume) patched.volume = meta.volume;
      if (meta.pages) patched.pages = meta.pages;
      if (meta.kind) patched.kind = meta.kind;
      return patched;
    }));
    setSelected((current) => {
      const next = new Set(current);
      acceptedIndexes.forEach((index) => next.add(index));
      return next;
    });
    setAdjudicateApplied(true);
    setAdjudicateNotice(t("已应用 Agent 裁决：确认 {n} 条，其余保留原状态", {
      n: acceptedIndexes.size,
    }));
    playSound("success");
    // 这一批的结论已经落回列表：批次文件不再需要轮询，避免下一次解析被旧批次干扰。
    setAdjudicateBatch("");
  }, [adjudication, records, t, sessionId, adjudicateBatch, loadSessionPage, refreshSession]);

  const dismissAdjudication = useCallback(() => {
    setAdjudication(null);
    setAdjudicateBatch("");
    setAdjudicateApplied(false);
    setAdjudicateNotice(t("已忽略这批裁决"));
  }, [t]);

  return {
    adjudicateBusy,
    adjudicateNotice,
    adjudicateBatch,
    adjudication,
    adjudicateApplied,
    resetAdjudicationState,
    resetAdjudicationMarks,
    pendingCount,
    adjudicatedRejectedCount,
    startAdjudication,
    applyAdjudication,
    dismissAdjudication,
  };
}
