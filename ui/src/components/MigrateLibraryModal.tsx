import { useCallback, useMemo, useState } from "react";
import { ArrowRight, ShieldCheck, X } from "lucide-react";
import { ApiError, executeLibraryMigrate, planLibraryMigrate } from "../api";
import { useI18n } from "../i18n";
import type { LibraryEntry, MigratePlan, MigrateResult } from "../types";

interface Props {
  /** 库列表（由调用方给：两处入口各自已经拉过一份）。 */
  libraries: LibraryEntry[];
  /** 迁移范围：`work_keys`（文献库页多选）或 `job_id`（下载页的最近批次）。 */
  workKeys?: string[];
  jobId?: number;
  /** 当前所在库：目标下拉里标出来，别让人把文献"迁回原库"。 */
  currentLibraryId?: string;
  onClose: () => void;
  onNotice: (text: string) => void;
  /** 执行成功后调用：调用方据此刷新库列表 / 文献列表。 */
  onDone: (result: MigrateResult) => void;
}

type Step = "pick" | "plan" | "done";

function formatBytes(bytes: number): string {
  if (!bytes) return "0 B";
  const units = ["B", "KiB", "MiB", "GiB"];
  let value = bytes;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value.toFixed(index === 0 ? 0 : 1)} ${units[index]}`;
}

/**
 * V4.3.1-W43B：跨库迁移（ADR-0003）。
 *
 * 三步，顺序不可跳：
 *  1. 选目标库 → `POST /api/library/migrate/plan`（**只读**，一个文件都不动）；
 *  2. 看计划：搬几篇、几个文件、多大体积、哪些跳过、冲突警告、新旧路径；
 *  3. 明确点「审批并执行迁移」→ `POST /api/library/migrate/execute`，请求体带
 *     `approved: true` 与 `plan_sha256`。
 *
 * 这个组件里**没有**任何删除入口：迁移是"搬"，不是"删"。
 */
export default function MigrateLibraryModal({
  libraries,
  workKeys,
  jobId,
  currentLibraryId,
  onClose,
  onNotice,
  onDone,
}: Props) {
  const { t } = useI18n();
  const [step, setStep] = useState<Step>("pick");
  const [targetId, setTargetId] = useState("");
  const [plan, setPlan] = useState<MigratePlan | null>(null);
  const [result, setResult] = useState<MigrateResult | null>(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");

  const targets = useMemo(() => libraries, [libraries]);

  const makePlan = useCallback(async () => {
    if (!targetId) return;
    setBusy("plan");
    setError("");
    try {
      const next = await planLibraryMigrate({
        target_library_id: targetId,
        ...(workKeys?.length ? { work_keys: workKeys } : {}),
        ...(jobId !== undefined ? { job_id: jobId } : {}),
      });
      setPlan(next);
      setStep("plan");
    } catch (caught) {
      setError(caught instanceof ApiError ? `${caught.code} · ${caught.message}` : t("生成迁移预览失败"));
    } finally {
      setBusy("");
    }
  }, [targetId, workKeys, jobId, t]);

  const execute = useCallback(async () => {
    if (!plan) return;
    setBusy("execute");
    setError("");
    try {
      const next = await executeLibraryMigrate({
        plan_id: plan.plan_id,
        /* 字面量 true：服务端在读计划文件之前就把门关死了。 */
        approved: true,
        plan_sha256: plan.plan_sha256,
      });
      setResult(next);
      setStep("done");
      onNotice(
        t("已迁移 {works} 篇文献 / {files} 个文件到「{library}」", {
          works: next.migrated_works,
          files: next.migrated_files,
          library: next.target_library_name,
        }),
      );
      onDone(next);
    } catch (caught) {
      setError(caught instanceof ApiError ? `${caught.code} · ${caught.message}` : t("执行迁移失败"));
    } finally {
      setBusy("");
    }
  }, [plan, onNotice, onDone, t]);

  return (
    <div className="modal-back" role="dialog" aria-modal="true">
      <div className="modal modal-wide">
        <div className="modal-head">
          <div className="modal-title-row">
            <span className="card-title">{t("迁移到其他文献库")}</span>
            <span className="spacer" />
            <button className="icon-btn" title={t("关闭")} onClick={onClose}>
              <X size={14} />
            </button>
          </div>
          <p className="field-hint">
            {t("迁移只搬文件与归属，不删除任何文献：先看预览计划，确认无误后再审批执行。")}
          </p>
        </div>

        <div className="modal-body">
          {error ? <p className="field-hint is-warn">{error}</p> : null}

          {step === "pick" ? (
            <div className="field">
              <span className="field-label">{t("目标文献库")}</span>
              <select
                className="input select"
                value={targetId}
                onChange={(event) => setTargetId(event.target.value)}
              >
                <option value="">{t("请选择目标文献库…")}</option>
                {targets.map((library) => (
                  <option key={library.id} value={library.id}>
                    {library.id === currentLibraryId
                      ? `${library.name}${t("（当前所在库）")}`
                      : library.name}
                  </option>
                ))}
              </select>
              <span className="field-hint">
                {workKeys?.length
                  ? t("将迁移选中的 {n} 篇文献", { n: workKeys.length })
                  : t("将迁移这个批次归档的文献")}
              </span>
            </div>
          ) : null}

          {step === "plan" && plan ? (
            <>
              <div className="modal-summary">
                <span className="summary-item">
                  <span className="summary-key">{t("文献")}</span>
                  <b>{plan.movable_works}</b>/{plan.total_works}
                </span>
                <span className="summary-item">
                  <span className="summary-key">{t("文件")}</span>
                  <b>{plan.total_files}</b>
                </span>
                <span className="summary-item">
                  <span className="summary-key">{t("体积")}</span>
                  <b>{formatBytes(plan.total_bytes)}</b>
                </span>
                <span className="summary-item">
                  <span className="summary-key">{t("跳过")}</span>
                  <b>{plan.skipped_works}</b>
                </span>
                <span className="summary-item summary-grow">
                  <span className="summary-key">{t("目标")}</span>
                  <span className="ellip" title={plan.target_root}>
                    {plan.target_library_name}
                  </span>
                </span>
              </div>

              {plan.warnings.length ? (
                <div className="chips failure-chips">
                  {plan.warnings.map((warning, index) => (
                    <span
                      key={`${warning.work_key}-${warning.code}-${index}`}
                      className="chip static is-failure"
                      title={`${warning.work_key} · ${warning.detail}`}
                    >
                      {warning.code}
                    </span>
                  ))}
                </div>
              ) : null}

              <table className="table">
                <thead>
                  <tr>
                    <th>{t("标题")}</th>
                    <th className="c-status">{t("动作")}</th>
                    <th>{t("原路径 → 新路径")}</th>
                  </tr>
                </thead>
                <tbody>
                  {plan.actions.map((action) => (
                    <tr key={action.work_key}>
                      <td className="ellip" title={action.title}>{action.title || action.work_key}</td>
                      <td className="c-status">
                        <span className={`badge${action.action_type === "move" ? " ok" : " warn"}`}>
                          {action.action_type === "move" ? t("迁移") : t("跳过")}
                        </span>
                        {action.reason ? (
                          <span className="mono" title={action.reason}>{action.reason}</span>
                        ) : null}
                      </td>
                      <td>
                        {action.files.map((file) => (
                          <div key={file.file_id} className="path-diff">
                            <span className="path-diff-del mono">{file.rel_path}</span>
                            <ArrowRight size={11} />
                            <span className="path-diff-ins mono">
                              {file.dst_rel || t("（不搬）")}
                            </span>
                          </div>
                        ))}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </>
          ) : null}

          {step === "done" && result ? (
            <p className="field-hint">
              {t("已迁移 {works} 篇文献 / {files} 个文件到「{library}」", {
                works: result.migrated_works,
                files: result.migrated_files,
                library: result.target_library_name,
              })}
            </p>
          ) : null}
        </div>

        <div className="modal-foot">
          {step === "pick" ? (
            <>
              <button
                className="btn primary"
                disabled={!targetId || busy !== ""}
                onClick={() => void makePlan()}
              >
                {t("生成迁移预览")}
              </button>
              <button className="btn" onClick={onClose}>{t("取消")}</button>
              <span className="hint-inline">{t("预览阶段只读：一个文件都不会动")}</span>
            </>
          ) : null}
          {step === "plan" ? (
            <>
              <button
                className="btn primary"
                disabled={busy !== "" || !plan || plan.total_files === 0}
                onClick={() => void execute()}
              >
                <ShieldCheck size={13} /> {t("审批并执行迁移")}
              </button>
              <button className="btn" disabled={busy !== ""} onClick={() => setStep("pick")}>
                {t("重选目标库")}
              </button>
              <span className="hint-inline">
                {t("这一步会真的搬文件；计划与磁盘不一致时服务端会整体回滚")}
              </span>
            </>
          ) : null}
          {step === "done" ? (
            <button className="btn primary" onClick={onClose}>{t("完成")}</button>
          ) : null}
        </div>
      </div>
    </div>
  );
}
