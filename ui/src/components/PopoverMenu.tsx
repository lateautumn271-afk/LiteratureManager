import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown } from "lucide-react";
import { playSound } from "../sound";

/**
 * V4.0 Wave 26：Fluent 2 弹层（菜单 / 面板）。
 *
 * 存在理由是一条纪律，不是一个组件：**一级界面最多四个常驻控件**，其余低频开关
 * 必须收进弹层或折叠条（见 `docs/UI_DESIGN_SYSTEM.md`）。没有这个原语时，每加一个
 * 开关就是工具栏多一行——三个版本下来，一页能堆出七行芯片。
 *
 * 行为契约：
 * - 点击触发；`Escape` 与点击外部关闭（关闭后焦点回到触发按钮）；
 * - 面板渲染进 `document.body`：`.content` 是 `container-type: inline-size`，是
 *   `position: fixed` 后代的包含块，留在原地会算错坐标（Wave 24 的教训）；
 * - 打开后按视口实测坐标钳制，贴右边/贴底时自动翻转，永不出屏；
 * - 两种内容形态：结构化 `items`（图标 / 分隔线 / 勾选态）或自由 `children`；
 * - 打开时 `playSound("expand")`，点中条目时 `playSound("tap")`。
 */
export interface PopoverItem {
  id: string;
  label: string;
  icon?: ReactNode;
  /** 右侧的次要说明（数量、来源、快捷键）。 */
  hint?: string;
  /** 传了就渲染勾选态（`true` 显示勾，`false` 留白但保持对齐）。 */
  checked?: boolean;
  danger?: boolean;
  disabled?: boolean;
  onSelect: () => void;
}

/** 分隔线：`{ id: "sep" }` 即可，与 `PopoverItem` 混在同一个数组里。 */
export interface PopoverDivider {
  id: string;
  divider: true;
}

export type PopoverEntry = PopoverItem | PopoverDivider;

interface Props {
  /** 触发按钮的无障碍名，同时作为 `title`。 */
  label: string;
  /** 触发按钮内容；省略时只渲染 `iconOnly` 图标。 */
  trigger?: ReactNode;
  /** 命令条里的紧凑形态：正方形图标按钮，无文字。 */
  iconOnly?: boolean;
  /** 结构化动作项。与 `children` 二选一。 */
  items?: PopoverEntry[];
  /** 自由面板内容（开关、滑块、说明文字）。 */
  children?: ReactNode;
  /** 自定义面板的标题栏。 */
  heading?: string;
  /** 有二级筛选/非默认值生效时，在触发按钮上点一个指示点。 */
  active?: boolean;
  disabled?: boolean;
  align?: "start" | "end";
  /** 面板最小宽度（px）。内容更宽时自动撑开。 */
  width?: number;
  className?: string;
  /** 面板额外类名（例如 `is-wide`）。 */
  panelClassName?: string;
}

const MARGIN = 8;
const GAP = 6;

function isDivider(entry: PopoverEntry): entry is PopoverDivider {
  return (entry as PopoverDivider).divider === true;
}

export default function PopoverMenu({
  label,
  trigger,
  iconOnly = false,
  items,
  children,
  heading,
  active = false,
  disabled = false,
  align = "start",
  width = 240,
  className = "",
  panelClassName = "",
}: Props) {
  const [open, setOpen] = useState(false);
  const [placed, setPlaced] = useState(false);
  const [pos, setPos] = useState({ left: 0, top: 0 });
  const anchorRef = useRef<HTMLButtonElement | null>(null);
  const panelRef = useRef<HTMLDivElement | null>(null);
  const panelId = useId();

  const close = useCallback((focusBack = true) => {
    setOpen(false);
    setPlaced(false);
    if (focusBack) anchorRef.current?.focus();
  }, []);

  const openMenu = useCallback(() => {
    if (disabled) return;
    playSound("expand");
    setOpen(true);
  }, [disabled]);

  // 打开后实测一次，把面板钉在触发按钮下方；贴边就翻转/钳制，绝不出屏。
  useLayoutEffect(() => {
    if (!open) return;
    const anchor = anchorRef.current;
    const panel = panelRef.current;
    if (!anchor || !panel) return;
    const rect = anchor.getBoundingClientRect();
    const box = panel.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    let left = align === "end" ? rect.right - box.width : rect.left;
    left = Math.min(Math.max(MARGIN, left), Math.max(MARGIN, vw - box.width - MARGIN));
    let top = rect.bottom + GAP;
    if (top + box.height > vh - MARGIN) {
      const above = rect.top - box.height - GAP;
      top = above >= MARGIN ? above : Math.max(MARGIN, vh - box.height - MARGIN);
    }
    setPos({ left, top });
    setPlaced(true);
  }, [open, align]);

  useEffect(() => {
    if (!open) return undefined;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        close();
      }
    };
    // `pointerdown` 而不是 `click`：表格里的行本身有 click 处理器，用 click 会在
    // 关闭弹层的同时顺带触发那一行（"点一下关掉，还顺便换了选中行"）。
    const onPointer = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (!target) return;
      if (anchorRef.current?.contains(target)) return;
      if (panelRef.current?.contains(target)) return;
      close(false);
    };
    // 视口一变，钉住的坐标就失效了：直接关掉比重新测量更可预期。
    const onResize = () => close(false);
    window.addEventListener("keydown", onKey);
    window.addEventListener("pointerdown", onPointer, true);
    window.addEventListener("resize", onResize);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("pointerdown", onPointer, true);
      window.removeEventListener("resize", onResize);
    };
  }, [open, close]);

  const choose = (item: PopoverItem) => {
    if (item.disabled) return;
    playSound("tap");
    close();
    item.onSelect();
  };

  return (
    <>
      <button
        ref={anchorRef}
        type="button"
        className={`popover-anchor${iconOnly ? " is-icon" : ""}${open ? " is-open" : ""}${
          active ? " has-dot" : ""
        }${className ? ` ${className}` : ""}`}
        title={label}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? panelId : undefined}
        disabled={disabled}
        onClick={() => (open ? close(false) : openMenu())}
      >
        {trigger}
        {iconOnly ? null : <ChevronDown size={12} className="popover-caret" />}
        {active ? <span className="dot-indicator" aria-hidden /> : null}
      </button>
      {open
        ? createPortal(
            <div
              ref={panelRef}
              id={panelId}
              role="menu"
              aria-label={label}
              className={`popover-flyout${placed ? " is-placed" : ""}${
                panelClassName ? ` ${panelClassName}` : ""
              }`}
              style={{
                left: pos.left,
                top: pos.top,
                minWidth: width,
                // 首帧还没量到尺寸：先隐形，避免"从左上角飞过来"的一帧。
                opacity: placed ? undefined : 0,
              }}
            >
              {heading ? <div className="popover-heading">{heading}</div> : null}
              {items?.length ? (
                <div className="popover-items">
                  {items.map((entry) =>
                    isDivider(entry) ? (
                      <div className="popover-sep" key={entry.id} role="separator" />
                    ) : (
                      <button
                        key={entry.id}
                        type="button"
                        role={entry.checked === undefined ? "menuitem" : "menuitemradio"}
                        aria-checked={entry.checked}
                        className={`popover-item${entry.checked ? " is-checked" : ""}${
                          entry.danger ? " is-danger" : ""
                        }`}
                        disabled={entry.disabled}
                        onClick={() => choose(entry)}
                      >
                        {entry.icon ? <span className="popover-icon">{entry.icon}</span> : null}
                        <span className="popover-label">{entry.label}</span>
                        {entry.hint ? <span className="popover-hint">{entry.hint}</span> : null}
                        {entry.checked ? <Check size={13} className="popover-check" /> : null}
                      </button>
                    ),
                  )}
                </div>
              ) : null}
              {children ? <div className="popover-body">{children}</div> : null}
            </div>,
            document.body,
          )
        : null}
    </>
  );
}
