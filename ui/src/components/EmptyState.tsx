import type { ReactNode } from "react";

/**
 * V4.1 Wave 29：安静的空状态。
 *
 * 存在理由：四页里共有十处"角落里一句灰字"的空状态（`解析结果会显示在这里`、
 * `无校验报告`、`选择一行`……）。它们各自长得不一样——有的贴左上角、有的居中、
 * 有的 12px、有的 13px——读起来像是"程序没写完"而不是"这里暂时没有东西"。
 *
 * 这个原语把空状态收敛成一种形态：一枚淡的光晕图标 + 一句 500 字重的标题 +
 * 一句 12px 的安静提示，可选一个动作按钮。它不抢视线，因为"没有内容"这件事
 * 本身就不该抢视线；但它必须是**居中的、有结构的**，这样用户一眼就知道
 * "不是加载失败，是真的空"。
 *
 * 约束：文案仍然由调用方传入（过 `t()`），所以 `tests/test_v3_wave9.py` 的
 * i18n 契约与既有断言一字不变——本组件只负责形态，不负责造句。
 */
interface Props {
  /** 顶部图标。省略时只渲染文字，形态仍然居中。 */
  icon?: ReactNode;
  /** 主句：这里现在没有什么。 */
  title: string;
  /** 副句：为什么会这样 / 下一步该做什么。 */
  hint?: string;
  /** 可选动作（通常是一个 `.btn`）。 */
  action?: ReactNode;
  /**
   * 紧凑形态：用于表格下方、侧栏面板这类高度受限的位置（图标光晕缩到 28px，
   * 内边距减半）。默认形态用于"整块区域都是空的"。
   */
  compact?: boolean;
  className?: string;
}

export default function EmptyState({
  icon,
  title,
  hint,
  action,
  compact = false,
  className = "",
}: Props) {
  return (
    <div
      className={`empty-state${compact ? " is-compact" : ""}${className ? ` ${className}` : ""}`}
      role="status"
    >
      {icon ? <span className="empty-state-icon">{icon}</span> : null}
      <p className="empty-state-title">{title}</p>
      {hint ? <p className="empty-state-hint">{hint}</p> : null}
      {action ? <div className="empty-state-action">{action}</div> : null}
    </div>
  );
}
