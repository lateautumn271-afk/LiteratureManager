import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";

/**
 * One Win11-style context menu for the whole app.
 *
 * Rules it follows, because a menu that ignores them feels broken rather than
 * unfinished: the native menu never appears, any click/scroll/blur/Esc dismisses
 * it, arrow keys and Enter work, disabled rows are skipped, long labels never
 * push the panel off-screen (it flips instead of clipping), and the trigger keeps
 * keyboard focus after closing.
 */

export interface MenuItem {
  id: string;
  label: string;
  onSelect: () => void;
  icon?: ReactNode;
  disabled?: boolean;
  danger?: boolean;
  separatorBefore?: boolean;
  hint?: string;
}

export interface MenuRequest {
  x: number;
  y: number;
  items: MenuItem[];
  title?: string;
}

interface OpenSource {
  clientX: number;
  clientY: number;
  preventDefault?: () => void;
  stopPropagation?: () => void;
}

export function useContextMenu() {
  const [menu, setMenu] = useState<MenuRequest | null>(null);
  const restoreTo = useRef<Element | null>(null);

  const openMenu = useCallback((event: OpenSource, items: MenuItem[], title?: string) => {
    if (!items.length) return;
    event.preventDefault?.();
    event.stopPropagation?.();
    restoreTo.current = document.activeElement;
    setMenu({ x: event.clientX, y: event.clientY, items, title });
  }, []);

  const closeMenu = useCallback(() => {
    setMenu(null);
    const target = restoreTo.current;
    restoreTo.current = null;
    if (target instanceof HTMLElement && target.isConnected) {
      try {
        target.focus({ preventScroll: true });
      } catch {
        /* an unfocusable trigger is not worth an exception */
      }
    }
  }, []);

  return { menu, openMenu, closeMenu };
}

export function ContextMenu({
  menu,
  onClose,
}: {
  menu: MenuRequest | null;
  onClose: () => void;
}) {
  const ref = useRef<HTMLDivElement | null>(null);
  const [pos, setPos] = useState<{ left: number; top: number }>({ left: -9999, top: -9999 });
  const [active, setActive] = useState(-1);

  const enabled = useCallback(
    (item: MenuItem | undefined) => Boolean(item && !item.disabled),
    [],
  );

  useLayoutEffect(() => {
    if (!menu) return;
    const node = ref.current;
    if (!node) return;
    const rect = node.getBoundingClientRect();
    const gap = 6;
    const overflowX = menu.x + rect.width + gap > window.innerWidth;
    const overflowY = menu.y + rect.height + gap > window.innerHeight;
    setPos({
      left: Math.max(gap, overflowX ? menu.x - rect.width : menu.x),
      top: Math.max(gap, overflowY ? menu.y - rect.height : menu.y),
    });
    const first = menu.items.findIndex((item) => !item.disabled);
    setActive(first);
    try {
      node.focus({ preventScroll: true });
    } catch {
      /* noop */
    }
  }, [menu]);

  useEffect(() => {
    if (!menu) return;
    const onPointerDown = (event: PointerEvent) => {
      if (!ref.current?.contains(event.target as Node)) onClose();
    };
    const onScroll = () => onClose();
    const onBlur = () => onClose();
    window.addEventListener("pointerdown", onPointerDown, true);
    window.addEventListener("scroll", onScroll, true);
    window.addEventListener("resize", onBlur);
    window.addEventListener("blur", onBlur);
    return () => {
      window.removeEventListener("pointerdown", onPointerDown, true);
      window.removeEventListener("scroll", onScroll, true);
      window.removeEventListener("resize", onBlur);
      window.removeEventListener("blur", onBlur);
    };
  }, [menu, onClose]);

  if (!menu) return null;

  const move = (step: number) => {
    const total = menu.items.length;
    let index = active;
    for (let hop = 0; hop < total; hop += 1) {
      index = (index + step + total) % total;
      if (enabled(menu.items[index])) {
        setActive(index);
        return;
      }
    }
  };

  const run = (item: MenuItem | undefined) => {
    if (!item || item.disabled) return;
    onClose();
    item.onSelect();
  };

  return createPortal(
    <div
      ref={ref}
      className="ctx-menu"
      role="menu"
      tabIndex={-1}
      style={{ left: pos.left, top: pos.top }}
      onContextMenu={(event) => event.preventDefault()}
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          onClose();
        } else if (event.key === "ArrowDown") {
          event.preventDefault();
          move(1);
        } else if (event.key === "ArrowUp") {
          event.preventDefault();
          move(-1);
        } else if (event.key === "Home") {
          event.preventDefault();
          setActive(menu.items.findIndex((item) => !item.disabled));
        } else if (event.key === "End") {
          event.preventDefault();
          for (let index = menu.items.length - 1; index >= 0; index -= 1) {
            if (!menu.items[index].disabled) {
              setActive(index);
              break;
            }
          }
        } else if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          run(menu.items[active]);
        }
      }}
    >
      {menu.title ? <div className="ctx-title ellip" title={menu.title}>{menu.title}</div> : null}
      {menu.items.map((item, index) => (
        <div key={item.id}>
          {item.separatorBefore ? <div className="ctx-sep" role="separator" /> : null}
          <button
            type="button"
            role="menuitem"
            className={`ctx-item${index === active ? " is-active" : ""}${item.danger ? " is-danger" : ""}`}
            disabled={item.disabled}
            title={item.hint}
            onMouseEnter={() => setActive(index)}
            onClick={() => run(item)}
          >
            <span className="ctx-icon">{item.icon ?? null}</span>
            <span className="ctx-label ellip">{item.label}</span>
            {item.hint ? <span className="ctx-hint mono">{item.hint}</span> : null}
          </button>
        </div>
      ))}
    </div>,
    document.body,
  );
}

/**
 * Copy text without assuming a secure context.
 *
 * ``navigator.clipboard`` is missing on plain-http origins and throws when the
 * document is not focused, so every caller gets the same silent fallback instead
 * of a dead menu item.
 */
export async function copyText(text: string): Promise<boolean> {
  const value = String(text ?? "");
  if (!value) return false;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(value);
      return true;
    }
  } catch {
    /* fall through to the legacy path */
  }
  try {
    const area = document.createElement("textarea");
    area.value = value;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-2000px";
    area.style.left = "-2000px";
    area.style.opacity = "0";
    document.body.appendChild(area);
    const selection = document.getSelection();
    const saved = selection && selection.rangeCount > 0 ? selection.getRangeAt(0) : null;
    area.select();
    area.setSelectionRange(0, value.length);
    const ok = document.execCommand("copy");
    document.body.removeChild(area);
    if (saved && selection) {
      selection.removeAllRanges();
      selection.addRange(saved);
    }
    return ok;
  } catch {
    return false;
  }
}
