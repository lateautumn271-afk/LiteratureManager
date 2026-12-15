/**
 * Wave 50B-1：从 `LibraryPage.tsx` 抽出的「去重与整理」计划 / 执行。
 *
 * ADR-0003 的两道人工闸门（`plan_sha256` + 非空 `confirm_summary`）一字未改；
 * 异步化只改了"谁来等"。卸载时必须真的断开 SSE，否则服务端会为一个已经消失的
 * 页面一直轮询。
 */
import { useCallback, useEffect, useRef, useState } from "react";
import type { Dispatch, SetStateAction } from "react";
import { ApiError, api } from "../../api";
import { followTask } from "../../tasks";
import type {
  ApplyResultPayload,
  PlanPayload,
  TaskSnapshot,
  TaskStartPayload,
} from "../../types";
import { friendlyError, KIND_LABEL, sha12, type T } from "./constants";

export interface UseLibraryPlanParams {
  libId: string;
  t: T;
  onNotice: (text: string) => void;
  onChanged: () => void;
  loadWorks: () => Promise<void>;
  loadBrowse: () => Promise<void>;
  mode: "works" | "browse";
  recursive: boolean;
  strictRename: boolean;
  setBusy: Dispatch<SetStateAction<boolean>>;
  setError: Dispatch<SetStateAction<string>>;
}

export function useLibraryPlan({
  libId, t, onNotice, onChanged, loadWorks, loadBrowse, mode,
  recursive, strictRename, setBusy, setError,
}: UseLibraryPlanParams) {
  const [plan, setPlan] = useState<PlanPayload | null>(null);
  const [planBusy, setPlanBusy] = useState(false);
  const [planStep, setPlanStep] = useState("");
  // 生成计划与执行计划共用一条后台任务通道：同一时刻只有一个能持有数据库。
  const [planTask, setPlanTask] = useState<TaskSnapshot | null>(null);
  const [applyTask, setApplyTask] = useState<TaskSnapshot | null>(null);
  const [aborting, setAborting] = useState(false);
  const detachRef = useRef<(() => void) | null>(null);
  const [applyOpen, setApplyOpen] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  // V3.1-W9：执行失败的原因必须留在对话框里；成功则必须在维护卡里留一条
  // 不可忽视的绿条——顶栏提示 4 秒就淡出，用户往往正好错过。
  const [applyError, setApplyError] = useState("");
  const [applyResult, setApplyResult] = useState<
    {
      kind: string;
      count: number;
      skippedUnchanged: number;
      total?: number;
      cancelled?: boolean;
      remaining?: number;
    } | null
  >(null);

  // 组件卸载必须真的断开 SSE：否则服务端会为了一个已经消失的页面一直轮询。
  useEffect(() => () => detachRef.current?.(), []);

  /** 把「跟着这个任务」这件事收在一处：同一时刻只跟一条流。 */
  const follow = useCallback((taskId: string, onSettled: (snapshot: TaskSnapshot | null) => void) => {
    detachRef.current?.();
    detachRef.current = followTask(taskId, {
      onSnapshot: (snapshot) => {
        if (snapshot.kind === "plan") setPlanTask(snapshot);
        else setApplyTask(snapshot);
      },
      onSettled: (snapshot) => {
        detachRef.current = null;
        setAborting(false);
        onSettled(snapshot);
      },
    });
  }, []);

  /** 中止：后端逐动作检查取消标志，已落盘的不回滚、未开始的不动。 */
  const abortTask = useCallback(
    async (taskId: string | undefined) => {
      if (!taskId) return;
      setAborting(true);
      try {
        await api.post(`/api/tasks/${encodeURIComponent(taskId)}/cancel`, {});
      } catch (caught) {
        setAborting(false);
        onNotice(friendlyError(caught, t));
      }
    },
    [onNotice, t],
  );

  const makePlan = useCallback(
    async (kind: "dedup" | "organize") => {
      if (!libId) return;
      setPlanBusy(true);
      setPlanStep(t("正在扫描并生成{kind}计划（只读，不改动文件）…", { kind: t(KIND_LABEL[kind]) }));
      setError("");
      // 新计划让上一次的完成横幅失效：它描述的是另一批动作。
      setApplyResult(null);
      setApplyError("");
      setApplyTask(null);
      setPlanTask(null);
      setAborting(false);
      const settle = (payload: PlanPayload | null, why?: string) => {
        setPlanBusy(false);
        setPlanStep("");
        setPlanTask(null);
        if (!payload) {
          setPlan(null);
          if (why) setError(why);
          return;
        }
        setPlan(payload);
        setApplyOpen(false);
        setConfirmed(false);
        const skipped = payload.summary.skipped_unchanged ?? 0;
        onNotice(
          payload.summary.total
            ? t("{kind} · {n} 项", { kind: t(KIND_LABEL[kind]), n: payload.summary.total })
            : skipped > 0
              ? t("全部 {n} 个文件已按规范归位，无需移动", { n: skipped })
              : t("无动作"),
        );
      };
      try {
        // 走 /plan/start：规划要走完 15k 文件的目录树，同步接口会让页面
        // 在几分钟里既看不到进度、也没法中止。
        const start = await api.post<TaskStartPayload>(
          `/api/libraries/${encodeURIComponent(libId)}/plan/start`,
          { kind, recursive, strict_rename: strictRename },
        );
        setPlanTask(start.task);
        follow(start.task.task_id, (snapshot) => {
          if (!snapshot) return settle(null, t("生成计划失败"));
          if (snapshot.state === "error") {
            return settle(null, snapshot.message || t("生成计划失败"));
          }
          if (snapshot.state === "cancelled") {
            setPlan(null);
            setPlanBusy(false);
            setPlanStep("");
            onNotice(t("已中止生成计划"));
            return;
          }
          settle((snapshot.result ?? null) as PlanPayload | null, t("生成计划失败"));
        });
      } catch (caught) {
        settle(null, friendlyError(caught, t));
      }
    },
    [libId, recursive, strictRename, follow, onNotice, t],
  );

  const applyPlan = useCallback(async () => {
    if (!plan || !confirmed) return;
    setBusy(true);
    setPlanStep(t("正在执行{kind} · {n} 项…", {
      kind: t(KIND_LABEL[plan.kind] ?? plan.kind), n: plan.summary.total,
    }));
    setError("");
    setApplyError("");
    setAborting(false);
    const finishedKind = plan.kind;
    const skippedUnchanged = plan.summary.skipped_unchanged ?? 0;
    const expectedTotal = plan.summary.total;
    try {
      // ADR-0003 的两个门槛（plan_sha256 + 非空 confirm_summary）原样保留：
      // 异步化只改了"谁来等"，没有松掉任何一道人工闸门。
      const summary = t("{kind} · {n} 项 · {sha}", {
        kind: t(KIND_LABEL[plan.kind] ?? plan.kind),
        n: plan.summary.total,
        sha: sha12(plan.plan_sha256),
      });
      const start = await api.post<TaskStartPayload>(
        `/api/libraries/${encodeURIComponent(libId)}/apply/start`,
        { plan_sha256: plan.plan_sha256, confirm_summary: summary },
      );
      setApplyTask(start.task);
      follow(start.task.task_id, (snapshot) => {
        setBusy(false);
        setPlanStep("");
        if (!snapshot) {
          setApplyTask(null);
          setApplyError(t("执行失败：连接中断，请刷新后核对文件"));
          return;
        }
        if (snapshot.state === "error") {
          // 弹窗还开着，原因就显示在弹窗里（红条 + 进度条变红）。
          setApplyError(friendlyError(new ApiError(snapshot.error ?? "E_APPLY_FAILED",
            snapshot.message || t("执行失败"), 500), t));
          return;
        }
        const result = (snapshot.result ?? null) as ApplyResultPayload | null;
        const executed = result?.count ?? 0;
        const total = result?.total ?? expectedTotal;
        const remaining = result?.remaining ?? Math.max(0, total - executed);
        // 无论完成还是中止，审批已经核销、磁盘与数据库已经对齐，弹窗都必须关掉：
        // 那张动作表描述的是"计划时"的状态，再看下去只会误导。
        setPlan(null);
        setApplyOpen(false);
        setConfirmed(false);
        setApplyTask(null);
        setApplyResult({
          kind: finishedKind,
          count: executed,
          skippedUnchanged,
          total,
          cancelled: snapshot.state === "cancelled",
          remaining,
        });
        onNotice(
          snapshot.state === "cancelled"
            ? t("已中止 · 已完成 {done} / {total} 项", { done: executed, total })
            : t("{kind}动作已完成 · 共执行 {n} 项", {
                kind: t(KIND_LABEL[finishedKind] ?? finishedKind), n: executed,
              }),
        );
        void loadWorks();
        if (mode === "browse") void loadBrowse();
        onChanged();
      });
    } catch (caught) {
      const message = friendlyError(caught, t);
      setApplyError(message);
      setError(message);
      setBusy(false);
      setPlanStep("");
    }
  }, [
    plan, confirmed, libId, follow, loadWorks, loadBrowse, mode, onChanged, onNotice, t,
  ]);

  return {
    plan, setPlan, planBusy, planStep, planTask, applyTask, aborting,
    applyOpen, setApplyOpen, confirmed, setConfirmed,
    applyError, setApplyError, applyResult, setApplyResult,
    makePlan, applyPlan, abortTask,
  };
}
