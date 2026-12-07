import { useT } from "../i18n";
import type { TaskSnapshot } from "../types";

/**
 * Wave 12：唯一一条长任务进度条。
 *
 * 这个组件存在的理由是三个具体的失败，不是"统一样式好看"：
 *
 * 1. **`0/0` 卡死观感。** 后端 walk 阶段还数不清总数（`total = 0`），旧面板把
 *    它渲染成一条 0% 的进度条，看上去像死机。这里 `percent === null` 时改画
 *    不确定波纹条，并显示"正在清点文件…"，让人知道它确实在动。
 * 2. **不知道还要多久。** `已用 1:12 · 预计剩余 4:30` 比一个转圈有用得多；
 *    ETA 只有后端算出 `eta_ms` 时才显示——宁可不说，也不给一个瞎猜的数字。
 * 3. **中止不安全。** 只有 `cancellable` 为真才出按钮；点下去立刻变
 *    "正在中止…" 并禁用，避免连点造成"到底停没停"的困惑。
 *
 * 组件是纯展示：不持有 timer、不发请求。`elapsed_ms` 由调用方随快照推进，
 * 这样"已用时间"永远和进度同源，不会出现两条时间线各走各的。
 */

interface Props {
  task: TaskSnapshot | null | undefined;
  /** 点「中止」时调用；不传就不显示按钮（例如任务已结束）。 */
  onAbort?: () => void;
  /** 中止请求已经发出、任务还没落地时的本地状态。 */
  aborting?: boolean;
  /** 取代 `task.message` 的说明文字（阶段徽章右侧那一行）。 */
  label?: string;
  /** 中止之后贴在下面的结果说明，例如"已完成 120 / 300 项"。 */
  note?: string;
  /** `modal` 版本更紧凑，用于对话框 footer。 */
  compact?: boolean;
}

/** 阶段码 → 中文。未知码原样显示，后端加阶段不会变成空白。 */
const PHASE_LABEL: Record<string, string> = {
  queued: "排队中",
  start: "启动中",
  walk: "清点文件",
  analyze: "分析",
  hash: "计算校验值",
  plan: "生成计划",
  dedupe: "查找重复",
  apply: "执行动作",
  move: "移动文件",
  delete: "删除副本",
  replace: "替换文件",
  sync: "写入数据库",
  A: "扫描正文",
  B1: "补齐书目",
  B2: "反查 DOI",
  done: "已完成",
  cancelled: "已中止",
  error: "失败",
};

/** `123456` → `12.3s`；`1234567` → `20:34`。超过一小时就带上小时。 */
export function formatDuration(ms: number | null | undefined): string {
  const value = Number(ms);
  if (!Number.isFinite(value) || value < 0) return "—";
  const total = Math.round(value / 1000);
  if (total < 60) return `${(value / 1000).toFixed(1)}s`;
  const seconds = total % 60;
  const minutes = Math.floor(total / 60) % 60;
  const hours = Math.floor(total / 3600);
  const mm = String(minutes).padStart(2, "0");
  const ss = String(seconds).padStart(2, "0");
  return hours > 0 ? `${hours}:${mm}:${ss}` : `${minutes}:${ss}`;
}

export function TaskProgressBar({
  task,
  onAbort,
  aborting = false,
  label,
  note,
  compact = false,
}: Props) {
  const t = useT();
  if (!task) return null;

  const state = task.state;
  const finished = state === "done" || state === "cancelled" || state === "error";
  // percent 为 null = 总数还不知道。这是"不确定"，不是"零进度"。
  const indeterminate = task.percent === null || task.percent === undefined;
  const percent = indeterminate ? 0 : Math.max(0, Math.min(100, task.percent as number));
  const total = Number(task.total) || 0;
  const done = Number(task.done) || 0;
  const phase = String(task.phase || state);
  const phaseText = t(PHASE_LABEL[phase] ?? phase);
  const headline = label ?? task.message ?? "";
  const current = task.current_item ?? "";
  const showAbort = Boolean(onAbort) && task.cancellable && !finished && !aborting;

  const barClass = [
    "task-bar",
    compact ? "is-compact" : "",
    indeterminate && !finished ? "is-indeterminate" : "",
    state === "error" ? "is-error" : "",
    state === "cancelled" ? "is-cancelled" : "",
    state === "done" ? "is-done" : "",
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <div className={barClass} data-testid="task-progress" data-state={state}>
      <div className="task-bar-row">
        <span className={`badge ${state === "error" ? "warn" : state === "done" ? "ok" : "accent"}`}>
          {phaseText}
        </span>
        {total > 0 ? (
          <span className="badge mono task-bar-count">
            {done} / {total}
          </span>
        ) : (
          <span className="badge mono task-bar-count">{t("计数中")}</span>
        )}
        {!indeterminate ? (
          <span className="task-bar-percent mono">{percent}%</span>
        ) : null}
        {headline ? (
          <span className="hint-inline ellip task-bar-msg" title={headline}>
            {headline}
          </span>
        ) : null}
        <span className="spacer" />
        <span className="task-bar-time mono">
          {t("已用 {elapsed}", { elapsed: formatDuration(task.elapsed_ms) })}
          {task.eta_ms !== null && task.eta_ms !== undefined && !finished
            ? ` · ${t("预计剩余 {eta}", { eta: formatDuration(task.eta_ms) })}`
            : ""}
        </span>
        {aborting ? (
          <span className="badge warn">{t("正在中止…")}</span>
        ) : showAbort ? (
          <button className="btn tiny" onClick={onAbort} title={t("安全中止：已完成的动作已落盘，未开始的保持不动")}>
            {t("中止")}
          </button>
        ) : null}
      </div>

      <div
        className={`progress task-bar-track${indeterminate && !finished ? " is-indeterminate" : ""}`}
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={indeterminate ? undefined : percent}
        aria-label={phaseText}
      >
        <div
          className="progress-fill"
          style={indeterminate ? { width: "38%" } : { width: `${percent}%` }}
        />
      </div>

      {current ? (
        <div className="task-bar-item mono ellip" title={current}>
          {current}
        </div>
      ) : null}

      {note ? <div className="task-bar-note">{note}</div> : null}
      {state === "error" && task.message ? (
        <div className="task-bar-note err">{task.message}</div>
      ) : null}
    </div>
  );
}

export default TaskProgressBar;
