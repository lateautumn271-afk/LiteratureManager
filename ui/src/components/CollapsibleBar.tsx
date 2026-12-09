import { useCallback, useId, useState, type ReactNode } from "react";
import { ChevronRight } from "lucide-react";
import { playSound } from "../sound";

/**
 * V4.0 Wave 26：36px 折叠条。
 *
 * 低频但有用的整块面板（Zotero 缺 PDF 扫描、筛选细节、诊断信息）默认收起成一条
 * 摘要栏：标题 + 一句安静的现状 + 可选的右侧徽章。它把"这一页有 6 个卡片"变成
 * "这一页有 1 个输入区 + 1 张结果表 + 2 条安静的分组"，同时一个字节的功能都没删。
 *
 * 展开动画用 `grid-template-rows: 0fr → 1fr`：不需要 JS 量高度、不会在内容变化时
 * 跳一下，浏览器自己插值。减弱动效时由 `fluent.css` 关掉过渡。
 */
interface Props {
  title: string;
  /** 收起时也能看到的一句话现状（`已扫描 · 缺 12 篇`）。 */
  summary?: ReactNode;
  /** 右侧徽章（数量、状态点）。 */
  badge?: ReactNode;
  icon?: ReactNode;
  defaultOpen?: boolean;
  /** 受控形态：给了 `open` 就由调用方决定。 */
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  /** 展开后右侧的动作区（与标题同一行，始终可见）。 */
  actions?: ReactNode;
  className?: string;
  children: ReactNode;
}

export default function CollapsibleBar({
  title,
  summary,
  badge,
  icon,
  defaultOpen = false,
  open,
  onOpenChange,
  actions,
  className = "",
  children,
}: Props) {
  const [inner, setInner] = useState(defaultOpen);
  const expanded = open ?? inner;
  const bodyId = useId();

  const toggle = useCallback(() => {
    const next = !expanded;
    playSound("expand");
    if (open === undefined) setInner(next);
    onOpenChange?.(next);
  }, [expanded, open, onOpenChange]);

  return (
    <div className={`collapsible-bar${expanded ? " is-open" : ""}${className ? ` ${className}` : ""}`}>
      <div className="collapsible-head">
        <button
          type="button"
          className="collapsible-toggle"
          aria-expanded={expanded}
          aria-controls={bodyId}
          onClick={toggle}
          title={title}
        >
          <ChevronRight size={13} className="collapsible-caret" />
          {icon ? <span className="collapsible-icon">{icon}</span> : null}
          <span className="collapsible-title">{title}</span>
          {summary ? <span className="collapsible-summary">{summary}</span> : null}
          {badge ? <span className="collapsible-badge">{badge}</span> : null}
        </button>
        {actions ? <div className="collapsible-actions">{actions}</div> : null}
      </div>
      {/* 展开动画交给 CSS 的 `grid-template-rows: 0fr → 1fr`：不量高度、不跳帧。
          收起时内层是 `visibility: hidden`，所以 Tab 不会落进看不见的内容里。 */}
      <div className="collapsible-body" id={bodyId}>
        <div className="collapsible-inner">{children}</div>
      </div>
    </div>
  );
}
