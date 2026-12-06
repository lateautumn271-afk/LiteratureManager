import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";
import { useT } from "../i18n";
import type { PlanAction, PlanOpenResult, PlanPayload, PlanReviewItem } from "../types";
import { copyText } from "./ContextMenu";

/**
 * ADR-0003 审批面板（V3.1 Wave 7）。
 *
 * 这个弹窗是"最后一道人工闸门"，所以它只做三件事，且每件都必须做对：
 *
 * 1. **让人真的看得见**：900 条动作不是一张长表。搜索 + 操作类型过滤 + 每页 50
 *    条分页，路径按库根裁成相对路径（完整路径放 `title`），一眼能判断"这是不是
 *    我预期的那些文件"。
 * 2. **不撒谎**：`需人工处理` 是独立一页，按原因分组计数；那些文件**不会**被本
 *    次计划处理，把它们混进动作表会让人以为已经覆盖了。
 * 3. **不偷偷提交**：勾选框是硬门槛，`确认审批并执行` 在勾选前不可用；切换 tab
 *    或过滤条件不会重置勾选（那不是新的审批），但换计划会重置（那是新的决策）。
 *
 * 组件本身**不**建 portal：``.content`` 是 query container，也就是 fixed 子元素的
 * containing block，所以弹层必须由页面 portal 到 ``document.body``。把这一步留在
 * 调用方，是为了让"哪个页面盖住了什么"始终在页面文件里读得到。
 */

const PAGE_SIZE = 50;
const KIND_LABEL: Record<string, string> = { dedup: "去重", organize: "整理" };
const OP_LABEL: Record<string, string> = {
  MOVE: "移动",
  DELETE: "删除副本",
  REPLACE: "替换",
};
const OP_FILTERS = ["ALL", "MOVE", "DELETE", "REPLACE"] as const;
type OpFilter = (typeof OP_FILTERS)[number];

/** 原因码 → 中文说明。未知码原样显示：后端加了新原因也不会变成空白。 */
const REASON_LABEL: Record<string, string> = {
  E_NOT_REGISTERED: "未登记到本库（先做一次入库扫描）",
  E_AUTHOR_MISSING: "缺第一作者，无法安全命名",
  E_AUTHOR_INVALID: "作者名无效（如 DOI 或编号）",
  E_PATH_TOO_LONG: "目标路径超出长度上限",
  E_TEMPLATE: "命名模板不受支持",
  E_TARGET_EXISTS: "目标路径已存在同名文件（已跳过以避免覆盖）",
};

const TABS = ["actions", "review"] as const;
type Tab = (typeof TABS)[number];

interface Props {
  plan: PlanPayload;
  busy: boolean;
  planStep: string;
  confirmed: boolean;
  onConfirmedChange: (value: boolean) => void;
  onCancel: () => void;
  onSubmit: () => void;
  onNotice?: (message: string) => void;
  /** V3.1-W9：``/apply`` 失败的原文——必须留在对话框里，不能藏在遮罩后面。 */
  error?: string;
}

function sha12(value: string): string {
  return (value || "").slice(0, 12);
}

/** 把绝对路径裁成相对库根的样子；裁不动就原样返回。 */
function relativeTo(path: string | null, root: string | undefined): string {
  const text = String(path ?? "");
  if (!text) return "";
  const base = String(root ?? "").replace(/[\\/]+$/, "");
  if (!base) return text;
  const normalised = text.replace(/\\/g, "/");
  const prefix = base.replace(/\\/g, "/") + "/";
  if (normalised.toLowerCase().startsWith(prefix.toLowerCase())) {
    return normalised.slice(prefix.length);
  }
  return text;
}

function matches(haystack: string, needle: string): boolean {
  if (!needle) return true;
  return haystack.toLowerCase().includes(needle);
}

export function PlanInspector({
  plan,
  busy,
  planStep,
  confirmed,
  onConfirmedChange,
  onCancel,
  onSubmit,
  onNotice,
  error,
}: Props) {
  const t = useT();
  const [tab, setTab] = useState<Tab>("actions");
  const [query, setQuery] = useState("");
  const [opFilter, setOpFilter] = useState<OpFilter>("ALL");
  const [page, setPage] = useState(0);
  const [reviewPage, setReviewPage] = useState(0);
  const [reasonFilter, setReasonFilter] = useState<string>("ALL");
  const [reviewQuery, setReviewQuery] = useState("");
  const [copyState, setCopyState] = useState<"idle" | "ok" | "fail">("idle");
  const [openError, setOpenError] = useState("");
  const panelRef = useRef<HTMLDivElement | null>(null);

  const root = plan.library_root;
  const total = plan.actions.length;

  // 过滤条件变了就回第一页——留在第 7 页看一个只有 2 页结果的过滤是纯粹的困惑。
  useEffect(() => {
    setPage(0);
  }, [query, opFilter, tab, plan.plan_sha256]);

  useEffect(() => {
    setReviewPage(0);
  }, [reasonFilter, reviewQuery, plan.plan_sha256]);

  // Esc 关闭（但不绕过勾选）：急停永远可用，提交仍然需要显式确认。
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        onCancel();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onCancel]);

  useEffect(() => {
    try {
      panelRef.current?.focus({ preventScroll: true });
    } catch {
      /* an unfocusable dialog is not worth an exception */
    }
  }, []);

  const opCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const action of plan.actions) {
      counts[action.op_type] = (counts[action.op_type] ?? 0) + 1;
    }
    return counts;
  }, [plan.actions]);

  const filteredActions = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return plan.actions.filter((action: PlanAction) => {
      if (opFilter !== "ALL" && action.op_type !== opFilter) return false;
      if (!needle) return true;
      return (
        matches(action.source_path, needle) ||
        matches(action.target_path ?? "", needle) ||
        matches(action.work_doi ?? "", needle)
      );
    });
  }, [plan.actions, opFilter, query]);

  const pageCount = Math.max(1, Math.ceil(filteredActions.length / PAGE_SIZE));
  const safePage = Math.min(page, pageCount - 1);
  const pageRows = filteredActions.slice(safePage * PAGE_SIZE, safePage * PAGE_SIZE + PAGE_SIZE);

  const reasonGroups = useMemo(() => {
    const counts = new Map<string, number>();
    for (const item of plan.review_required) {
      const key = String(item.reason || "E_UNKNOWN");
      counts.set(key, (counts.get(key) ?? 0) + 1);
    }
    return [...counts.entries()].sort((left, right) => right[1] - left[1]);
  }, [plan.review_required]);

  const filteredReview = useMemo(() => {
    const needle = reviewQuery.trim().toLowerCase();
    return plan.review_required.filter((item: PlanReviewItem) => {
      if (reasonFilter !== "ALL" && String(item.reason || "E_UNKNOWN") !== reasonFilter) {
        return false;
      }
      if (!needle) return true;
      return matches(item.path ?? "", needle) || matches(item.title ?? "", needle);
    });
  }, [plan.review_required, reasonFilter, reviewQuery]);

  const reviewPageCount = Math.max(1, Math.ceil(filteredReview.length / PAGE_SIZE));
  const safeReviewPage = Math.min(reviewPage, reviewPageCount - 1);
  const reviewRows = filteredReview.slice(
    safeReviewPage * PAGE_SIZE,
    safeReviewPage * PAGE_SIZE + PAGE_SIZE,
  );

  const copyPath = useCallback(async () => {
    const ok = await copyText(plan.plan_path);
    setCopyState(ok ? "ok" : "fail");
    window.setTimeout(() => setCopyState("idle"), 1600);
  }, [plan.plan_path]);

  const openPlan = useCallback(async () => {
    setOpenError("");
    try {
      await api.post<PlanOpenResult>("/api/libraries/plans/open", {
        plan_sha256: plan.plan_sha256,
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      setOpenError(message);
      onNotice?.(message);
    }
  }, [plan.plan_sha256, onNotice]);

  const summaryBits = Object.entries(plan.summary.by_type ?? {})
    .filter(([, count]) => count)
    .map(([name, count]) => `${name} ${count}`)
    .join(" · ");

  return (
    <div className="modal-back" onMouseDown={onCancel} data-testid="plan-inspector">
      <div
        ref={panelRef}
        className="modal modal-wide"
        role="dialog"
        aria-modal="true"
        aria-label={t("审批执行")}
        tabIndex={-1}
        onMouseDown={(event) => event.stopPropagation()}
      >
        <header className="modal-head">
          <div className="modal-title-row">
            <span className="card-title">{t("审批执行")}</span>
            <span className="badge warn">ADR-0003</span>
            <span className="badge mono" title={plan.plan_sha256}>
              {sha12(plan.plan_sha256)}
            </span>
            <span className="spacer" />
            <button className="btn tiny subtle" onClick={() => void copyPath()}>
              {copyState === "ok"
                ? t("已复制")
                : copyState === "fail"
                  ? t("复制失败")
                  : t("复制计划路径")}
            </button>
            <button className="btn tiny subtle" onClick={() => void openPlan()}>
              {t("打开计划 JSON")}
            </button>
          </div>
          <div className="modal-summary">
            <span className="summary-item">
              <span className="summary-key">{t("类型")}</span>
              <span className="summary-val">{t(KIND_LABEL[plan.kind] ?? plan.kind)}</span>
            </span>
            <span className="summary-item">
              <span className="summary-key">{t("动作")}</span>
              <span className="summary-val mono">{plan.summary.total}</span>
            </span>
            <span className="summary-item summary-grow">
              <span className="summary-key">{t("分布")}</span>
              <span className="summary-val mono ellip" title={summaryBits}>
                {summaryBits || "—"}
              </span>
            </span>
            <span className="summary-item">
              <span className="summary-key">{t("影响 MiB")}</span>
              <span className="summary-val mono">
                {(plan.summary.bytes / 1048576).toFixed(1)}
              </span>
            </span>
            <span className={`summary-item${plan.review_required.length ? " is-warn" : ""}`}>
              <span className="summary-key">{t("需人工")}</span>
              <span className="summary-val mono">{plan.review_required.length}</span>
            </span>
            {(plan.summary.skipped_unchanged ?? 0) > 0 ? (
              <span className="summary-item">
                <span className="summary-key">{t("已跳过无变化")}</span>
                <span className="summary-val mono">{plan.summary.skipped_unchanged}</span>
              </span>
            ) : null}
          </div>
          {openError ? <p className="hint-inline err ellip">{openError}</p> : null}
        </header>

        <div className="modal-tabs">
          {TABS.map((name) => (
            <button
              key={name}
              className={`tab${tab === name ? " is-active" : ""}`}
              onClick={() => setTab(name)}
            >
              {name === "actions"
                ? t("动作明细（{n}）", { n: total })
                : t("需人工处理（{n}）", { n: plan.review_required.length })}
            </button>
          ))}
        </div>

        {tab === "actions" ? (
          <>
            <div className="modal-filter">
              <input
                className="input modal-search"
                value={query}
                placeholder={t("搜索路径或 DOI")}
                onChange={(event) => setQuery(event.target.value)}
              />
              <div className="chips">
                {OP_FILTERS.map((name) => (
                  <button
                    key={name}
                    className={`chip${opFilter === name ? " is-active" : ""}`}
                    onClick={() => setOpFilter(name)}
                  >
                    {name === "ALL" ? t("全部") : t(OP_LABEL[name] ?? name)}
                    {name !== "ALL" ? (
                      <span className="chip-n">{opCounts[name] ?? 0}</span>
                    ) : (
                      <span className="chip-n">{total}</span>
                    )}
                  </button>
                ))}
              </div>
            </div>
            <div className="modal-body">
              <table className="table">
                <thead>
                  <tr>
                    <th className="c-op">{t("动作")}</th>
                    <th>{t("源")}</th>
                    <th>{t("目标")}</th>
                  </tr>
                </thead>
                <tbody>
                  {pageRows.map((action, index) => (
                    <tr key={`${action.source_path}-${safePage}-${index}`}>
                      <td className="c-op">
                        <span className={`badge${action.op_type === "DELETE" ? " warn" : ""}`}>
                          {t(OP_LABEL[action.op_type] ?? action.op_type)}
                        </span>
                      </td>
                      <td className="mono ellip" title={action.source_path}>
                        {relativeTo(action.source_path, root)}
                      </td>
                      <td className="mono ellip" title={action.target_path ?? ""}>
                        {action.target_path ? relativeTo(action.target_path, root) : "—"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {filteredActions.length === 0 ? (
                <p className="empty-note">{t("没有匹配的动作")}</p>
              ) : null}
            </div>
            {filteredActions.length > PAGE_SIZE ? (
              <div className="pager">
                <button
                  className="btn tiny"
                  disabled={safePage === 0}
                  onClick={() => setPage(Math.max(0, safePage - 1))}
                >
                  {t("上一页")}
                </button>
                <span className="pager-status">
                  {t("第 {page} / {pages} 页 · 共 {n} 条", {
                    page: safePage + 1,
                    pages: pageCount,
                    n: filteredActions.length,
                  })}
                </span>
                <button
                  className="btn tiny"
                  disabled={safePage >= pageCount - 1}
                  onClick={() => setPage(Math.min(pageCount - 1, safePage + 1))}
                >
                  {t("下一页")}
                </button>
              </div>
            ) : null}
          </>
        ) : (
          <>
            <div className="modal-filter">
              <input
                className="input modal-search"
                value={reviewQuery}
                placeholder={t("搜索未处理文件")}
                onChange={(event) => setReviewQuery(event.target.value)}
              />
              <div className="chips">
                <button
                  className={`chip${reasonFilter === "ALL" ? " is-active" : ""}`}
                  onClick={() => setReasonFilter("ALL")}
                >
                  {t("全部 {n}", { n: plan.review_required.length })}
                </button>
                {reasonGroups.map(([reason, count]) => (
                  <button
                    key={reason}
                    className={`chip${reasonFilter === reason ? " is-active" : ""}`}
                    title={reason}
                    onClick={() => setReasonFilter(reason)}
                  >
                    {t(REASON_LABEL[reason] ?? reason)}
                    <span className="chip-n">{count}</span>
                  </button>
                ))}
              </div>
            </div>
            <div className="modal-body">
              {plan.review_required.length === 0 ? (
                <p className="empty-note">{t("没有需要人工处理的文件")}</p>
              ) : (
                <table className="table">
                  <thead>
                    <tr>
                      <th>{t("文件")}</th>
                      <th className="c-op">{t("原因")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {reviewRows.map((item, index) => (
                      <tr key={`${item.path ?? item.work_id ?? index}-${safeReviewPage}`}>
                        <td className="mono ellip" title={item.path ?? ""}>
                          <div>{relativeTo(item.path ?? "", root) || "—"}</div>
                          {item.target ? (
                            <div className="review-target ellip" title={item.target}>
                              → {relativeTo(item.target, root)}
                            </div>
                          ) : null}
                        </td>
                        <td className="c-op">
                          <span className="badge warn">
                            {t(REASON_LABEL[String(item.reason)] ?? String(item.reason))}
                          </span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
              {plan.review_required.length > 0 ? (
                <p className="empty-note">
                  {t("这些文件不在本次动作列表内：先处理掉，再重新生成计划。")}
                </p>
              ) : null}
            </div>
            {filteredReview.length > PAGE_SIZE ? (
              <div className="pager">
                <button
                  className="btn tiny"
                  disabled={safeReviewPage === 0}
                  onClick={() => setReviewPage(Math.max(0, safeReviewPage - 1))}
                >
                  {t("上一页")}
                </button>
                <span className="pager-status">
                  {t("第 {page} / {pages} 页 · 共 {n} 条", {
                    page: safeReviewPage + 1,
                    pages: reviewPageCount,
                    n: filteredReview.length,
                  })}
                </span>
                <button
                  className="btn tiny"
                  disabled={safeReviewPage >= reviewPageCount - 1}
                  onClick={() => setReviewPage(Math.min(reviewPageCount - 1, safeReviewPage + 1))}
                >
                  {t("下一页")}
                </button>
              </div>
            ) : null}
          </>
        )}

        {error ? <p className="hint-inline err modal-error">{error}</p> : null}

        <footer className="modal-foot">
          {planStep ? <span className="hint-inline ellip">{planStep}</span> : null}
          <label className="toggle">
            <input
              type="checkbox"
              checked={confirmed}
              onChange={(event) => onConfirmedChange(event.target.checked)}
            />
            {t("已核对动作列表")}
          </label>
          <span className="spacer" />
          <button className="btn" onClick={onCancel}>
            {t("取消")}
          </button>
          <button
            className="btn primary"
            disabled={!confirmed || busy || !plan.summary.total}
            onClick={onSubmit}
          >
            {t("确认审批并执行")}
          </button>
        </footer>
      </div>
    </div>
  );
}
