/**
 * Wave 50B-1：「去重与整理」模块节点（库维护折叠条）。
 *
 * `planBar` 由入口壳渲染后以 ReactNode 传入：`test_v30_polish3` 逐字断言入口文件里
 * 同时有 `from "../components/ActivityBar"` 与 `<ActivityBar`。
 */
import type { Dispatch, ReactNode, SetStateAction } from "react";
import { FileSearch, ListChecks, Trash2, X } from "lucide-react";
import CollapsibleBar from "../../components/CollapsibleBar";
import { TaskProgressBar } from "../../components/TaskProgressBar";
import type { PlanPayload, TaskSnapshot } from "../../types";
import { KIND_LABEL, sha12, type T } from "./constants";

export interface ApplyResult {
  kind: string;
  count: number;
  skippedUnchanged: number;
  total?: number;
  cancelled?: boolean;
  remaining?: number;
}

export interface LibraryMaintenanceBarProps {
  t: T;
  libId: string;
  maintenanceOpen: boolean;
  setMaintenanceOpen: Dispatch<SetStateAction<boolean>>;
  recursive: boolean;
  setRecursive: Dispatch<SetStateAction<boolean>>;
  strictRename: boolean;
  setStrictRename: Dispatch<SetStateAction<boolean>>;
  makePlan: (kind: "dedup" | "organize") => Promise<unknown>;
  plan: PlanPayload | null;
  setPlan: Dispatch<SetStateAction<PlanPayload | null>>;
  planBusy: boolean;
  planStep: string;
  planTask: TaskSnapshot | null;
  planBar: ReactNode;
  abortTask: (taskId: string | undefined) => Promise<unknown>;
  aborting: boolean;
  applyOpen: boolean;
  setApplyOpen: Dispatch<SetStateAction<boolean>>;
  applyResult: ApplyResult | null;
  setApplyResult: Dispatch<SetStateAction<ApplyResult | null>>;
  setApplyError: Dispatch<SetStateAction<string>>;
}

export default function LibraryMaintenanceBar({
  t, libId, maintenanceOpen, setMaintenanceOpen, recursive, setRecursive, strictRename,
  setStrictRename, makePlan, plan, setPlan, planBusy, planStep, planTask, planBar,
  abortTask, aborting, applyOpen, setApplyOpen, applyResult, setApplyResult,
  setApplyError,
}: LibraryMaintenanceBarProps) {
  return (
    <CollapsibleBar
      title={t("库维护")}
      icon={<ListChecks size={13} />}
      defaultOpen={false}
      summary={
        planBusy && planStep
          ? planStep
          : plan
            ? `${t(KIND_LABEL[plan.kind] ?? plan.kind)} · ${plan.summary.total} ${t("动作")}`
            : t("生成计划只读，不改动文件")
      }
      badge={plan?.review_required.length ? `${plan.review_required.length} ${t("需人工")}` : undefined}
      open={maintenanceOpen || Boolean(plan) || applyOpen}
      onOpenChange={setMaintenanceOpen}
    >
    <div className="card">
      <div className="toolbar">
        <label className="toggle" title={t("整理时包含子目录")}>
          <input
            type="checkbox"
            checked={recursive}
            onChange={(event) => setRecursive(event.target.checked)}
          />
          {t("递归")}
        </label>
        <span className="spacer" />
        <button
          className="btn"
          disabled={!libId || planBusy}
          onClick={() => void makePlan("dedup")}
        >
          <Trash2 size={13} /> {t("去重计划")}
        </button>
        <button
          className="btn"
          disabled={!libId || planBusy}
          onClick={() => void makePlan("organize")}
        >
          <ListChecks size={13} /> {t("整理计划")}
        </button>
      </div>

      {/* V3.1-W12 保守模式开关。默认不勾：已经在规范路径上的文件不该因为
          一个连接符的差别被反复改名，那既产生无意义的 MOVE，也让 apply 的
          1,248 次 fsync 白烧。勾上就退回 Wave 11 之前的严格模板重命名。 */}
      <div className="toolbar plan-options">
        <label
          className="toggle"
          title={t(
            "默认只在文件丢失规范结构、或文件名与书目严重不符时才整理；勾选后按模板重命名所有已归位文件（会产生大量无意义的移动）",
          )}
        >
          <input
            type="checkbox"
            checked={strictRename}
            disabled={!libId || planBusy}
            onChange={(event) => setStrictRename(event.target.checked)}
          />
          {t("严格规范重命名已归位文件")}
        </label>
        <span className="hint-inline">
          {strictRename
            ? t("严格模式：已归位的文件也会按模板重命名")
            : t("保守模式：只整理缺失结构或元数据冲突的文件")}
        </span>
      </div>

      {planTask ? (
        <TaskProgressBar
          task={planTask}
          aborting={aborting}
          onAbort={() => void abortTask(planTask.task_id)}
        />
      ) : planStep && !applyOpen ? (
        planBar
      ) : null}

      {applyResult ? (
        <div className={`apply-done${applyResult.cancelled ? " is-cancelled" : ""}`}>
          <span>
            {applyResult.cancelled ? "⏹ " : "✓ "}
            {applyResult.cancelled
              ? t("已中止 · 已完成 {done} / {total} 项，剩余 {rest} 项未改动", {
                  done: applyResult.count,
                  total: applyResult.total ?? applyResult.count + (applyResult.remaining ?? 0),
                  rest: applyResult.remaining ?? 0,
                })
              : t("{kind}动作已完成 · 共执行 {n} 项", {
                  kind: t(KIND_LABEL[applyResult.kind] ?? applyResult.kind),
                  n: applyResult.count,
                })}
          </span>
          {applyResult.skippedUnchanged > 0 ? (
            <span className="badge ok">
              {t("已归位 {n}", { n: applyResult.skippedUnchanged })}
            </span>
          ) : null}
          <button
            className="icon-btn mini"
            title={t("关闭")}
            onClick={() => setApplyResult(null)}
          >
            <X size={12} />
          </button>
        </div>
      ) : null}

      {plan ? (
        <>
          <div className="toolbar">
            <span className="badge accent">{t(KIND_LABEL[plan.kind] ?? plan.kind)}</span>
            <span className="badge">{plan.summary.total} {t("动作")}</span>
            {(plan.summary.skipped_unchanged ?? 0) > 0 ? (
              <span className="badge ok">
                {t("已归位 {n}", { n: plan.summary.skipped_unchanged })}
              </span>
            ) : null}
            <span className="badge mono" title={plan.plan_sha256}>
              {sha12(plan.plan_sha256)}
            </span>
            {plan.summary.bytes ? (
              <span className="badge">{(plan.summary.bytes / 1048576).toFixed(1)} MiB</span>
            ) : null}
            {plan.review_required.length ? (
              <span className="badge warn">{plan.review_required.length} {t("需人工")}</span>
            ) : null}
            <span className="spacer" />
            <button className="btn" onClick={() => setPlan(null)}>
              {t("放弃")}
            </button>
            <button
              className="btn primary"
              disabled={!plan.summary.total}
              onClick={() => {
                setApplyError("");
                setApplyOpen(true);
              }}
            >
              <FileSearch size={13} /> {t("审批并执行")}
            </button>
          </div>
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th className="c-op">{t("动作")}</th>
                  <th>{t("源")}</th>
                  <th>{t("目标")}</th>
                </tr>
              </thead>
              <tbody>
                {plan.actions.map((action, index) => (
                  <tr key={`${action.source_path}-${index}`}>
                    <td className="c-op">
                      <span className={`badge${action.op_type === "DELETE" ? " warn" : ""}`}>
                        {action.op_type}
                      </span>
                    </td>
                    <td className="mono ellip" title={action.source_path}>
                      {action.source_path}
                    </td>
                    <td className="mono ellip" title={action.target_path ?? ""}>
                      {action.target_path ?? "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {plan.actions.length === 0 ? <p className="empty-note">{t("无动作")}</p> : null}
          </div>
        </>
      ) : (
        <p className="empty-note">{t("生成计划只读，不改动文件")}</p>
      )}
    </div>
    </CollapsibleBar>
  );
}
