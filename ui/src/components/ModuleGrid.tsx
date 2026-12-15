import {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from "react";
import { ArrowDown, ArrowUp, Check, ChevronDown, LayoutGrid, RotateCcw } from "lucide-react";
import { loadUiState, peekUiState, savePageLayout } from "../lib/uiState";
import { useT } from "../i18n";

/**
 * A 12-column integer grid with Motrix-style presets.
 *
 * Why not a drag-and-drop library: the layouts are three fixed presets plus a
 * nudge here and there, and every extra kilobyte here ends up inside the
 * portable EXE. Pointer events + auto-placement cover it.
 *
 * Layout = `order` (visual sequence) × `sizes` (span in grid units). Modules can
 * be moved and resized but never removed.
 */

export interface GridModule {
  id: string;
  title: string;
  minW?: number;
  minH?: number;
  /**
   * Let this card grow past its row span instead of scrolling inside it.
   * Meant for toolbars that expand panels (scan / register / banners): the whole
   * page should move down, not the card grow a 40px scrollbar.
   */
  autoHeight?: boolean;
  node: ReactNode;
}

export interface GridPreset {
  id: string;
  label: string;
  hint?: string;
  /** Span per module. Missing modules fall back to full width, one row. */
  sizes: Record<string, { w: number; h: number }>;
  /** Optional visual sequence; defaults to the declaration order. */
  order?: string[];
}

export interface PageLayout {
  version: 1;
  preset: string;
  order: string[];
  sizes: Record<string, { w: number; h: number }>;
}

const COLS = 12;
const MAX_H = 8;
const ROW_UNIT = 112;
const GAP = 16;
const STORAGE_PREFIX = "lm.grid.";

export function storageKey(page: string): string {
  return `${STORAGE_PREFIX}${page}.v1`;
}

function defaultSizes(modules: GridModule[], preset: GridPreset) {
  const out: Record<string, { w: number; h: number }> = {};
  for (const module of modules) {
    const given = preset.sizes[module.id];
    out[module.id] = {
      w: clampSpan(given?.w ?? COLS, module.minW ?? 1, COLS),
      h: clampSpan(given?.h ?? 1, module.minH ?? 1, MAX_H),
    };
  }
  return out;
}

function clampSpan(value: number, min: number, max: number): number {
  if (!Number.isFinite(value)) return min;
  return Math.min(Math.max(Math.round(value), min), max);
}

function layoutFromPreset(modules: GridModule[], preset: GridPreset): PageLayout {
  const declared = preset.order ?? modules.map((module) => module.id);
  const order = declared.filter((id) => modules.some((module) => module.id === id));
  for (const module of modules) if (!order.includes(module.id)) order.push(module.id);
  return { version: 1, preset: preset.id, order, sizes: defaultSizes(modules, preset) };
}

/** Anything that does not survive this check is thrown away, never patched. */
export function sanitizeLayout(
  raw: unknown,
  modules: GridModule[],
  presets: GridPreset[],
): PageLayout | null {
  if (!raw || typeof raw !== "object") return null;
  const candidate = raw as Partial<PageLayout>;
  if (candidate.version !== 1) return null;
  if (!Array.isArray(candidate.order) || !candidate.sizes) return null;
  /* V4.3.2-W47B：命中**内置预设**就直接取当前那份预设。
     以前这里原样保留保存下来的 order/sizes，于是软件升级修好的内置预设（比如本波
     修的发现页 `split`）对已经选过它的用户完全不生效——他们得手动重置一次。
     `preset === "custom"` 的那份是用户自己拖出来的，必须完整保留，一个格都不能动。 */
  const matched = presets.find((item) => item.id === candidate.preset);
  if (matched) return layoutFromPreset(modules, matched);
  const known = new Map(modules.map((module) => [module.id, module]));
  const order = candidate.order.filter(
    (id, index, all): id is string =>
      typeof id === "string" && known.has(id) && all.indexOf(id) === index,
  );
  // A layout saved before a module existed (or before the page switched module
  // sets) keeps what it knows and appends the rest — dropping the whole thing
  // would throw away sizes the user deliberately dialled in.
  for (const module of modules) if (!order.includes(module.id)) order.push(module.id);
  const sizes: Record<string, { w: number; h: number }> = {};
  for (const module of modules) {
    const given = (candidate.sizes as Record<string, { w: number; h: number }>)[module.id];
    sizes[module.id] = {
      w: clampSpan(given?.w ?? COLS, module.minW ?? 1, COLS),
      h: clampSpan(given?.h ?? 1, module.minH ?? 1, MAX_H),
    };
  }
  return { version: 1, preset: "custom", order, sizes };
}

function readLayout(page: string, modules: GridModule[], presets: GridPreset[]): PageLayout {
  const fallback = layoutFromPreset(modules, presets[0]);
  /* V4.3.1-W43B：服务端布局优先——桌面端每次启动换随机端口，localStorage 认不出
     同一个 origin，只有 settings.json 里的这份跨重启有效。 */
  const remote = peekUiState()?.pageLayouts?.[page];
  if (remote) {
    const sanitized = sanitizeLayout(remote, modules, presets);
    if (sanitized) return sanitized;
  }
  try {
    const raw = localStorage.getItem(storageKey(page));
    if (!raw) return fallback;
    return sanitizeLayout(JSON.parse(raw), modules, presets) ?? fallback;
  } catch {
    return fallback;
  }
}

interface Props {
  page: string;
  modules: GridModule[];
  presets: GridPreset[];
  /**
   * V4.0-W26：藏起自带的「布局 ▾」工具条。
   *
   * 它是一整行 chrome，而"发现与导入"页需要把这一行让给结果表。页面改用命令条
   * 里的一个安静图标切换预设，通过 `ref.choosePreset()` 驱动同一个实现——预设、
   * 持久化、拖拽编辑全部照旧，只是入口搬家了。
   */
  hideBar?: boolean;
  /** 预设变化时回调（页面用它画勾选态）。 */
  onPresetChange?: (presetId: string) => void;
}

/** 页面在藏起工具条后需要的两个能力：按 id 切预设、进入拖拽编辑态。 */
export interface GridHandle {
  choosePreset: (id: string) => void;
  /**
   * V4.3.2-W47B：进入编辑态（拖拽换位 / 拖右下角改大小）。
   *
   * Wave 28 把布局入口收口进顶栏并开了 `hideBar`，却只把 `choosePreset` 暴露出去，
   * 于是编辑态的入口从界面上彻底消失——`hideBar` 之后 `.grid-bar` 根本不渲染。
   * 现在顶栏多一项「自定义布局」调它，编辑态一旦进入就照常画确认条。
   */
  startEdit: () => void;
}

const ModuleGrid = forwardRef<GridHandle, Props>(function ModuleGrid(
  { page, modules, presets, hideBar = false, onPresetChange }: Props,
  ref,
) {
  const t = useT();
  const [layout, setLayout] = useState<PageLayout>(() => readLayout(page, modules, presets));
  const [draft, setDraft] = useState<PageLayout | null>(null);
  const [menu, setMenu] = useState(false);
  const [resizing, setResizing] = useState<string | null>(null);
  const [dragging, setDragging] = useState<string | null>(null);
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const current = draft ?? layout;
  const editing = draft !== null;

  useEffect(() => {
    setDraft(null);
    setLayout(readLayout(page, modules, presets));
  }, [page]); // eslint-disable-line react-hooks/exhaustive-deps

  /* V4.3.1-W43B：挂载时把服务端布局取回来（一次请求，多组件共享）。取回之前界面
     已经按 localStorage 画好了，取回之后只覆盖同一页那一格，不会让用户看到闪烁。 */
  useEffect(() => {
    let alive = true;
    void loadUiState().then(() => {
      if (!alive) return;
      setLayout(readLayout(page, modules, presets));
    });
    return () => {
      alive = false;
    };
  }, [page]); // eslint-disable-line react-hooks/exhaustive-deps

  // 预设一变就通知页面：藏起工具条后，勾选态只能由页面持有。
  useEffect(() => {
    onPresetChange?.(layout.preset);
  }, [layout.preset, onPresetChange]);

  const byId = useMemo(() => new Map(modules.map((module) => [module.id, module])), [modules]);
  const activePreset = presets.find((item) => item.id === layout.preset) ?? null;
  // A layout saved before a module existed still shows that module, at the end.
  const order = useMemo(() => {
    const known = current.order.filter((id) => byId.has(id));
    const extra = modules.map((module) => module.id).filter((id) => !known.includes(id));
    return [...known, ...extra];
  }, [current.order, byId, modules]);

  const apply = useCallback(
    (next: PageLayout) => {
      setLayout(next);
      try {
        localStorage.setItem(storageKey(page), JSON.stringify(next));
      } catch {
        /* a full quota must not break the page */
      }
      /* V4.3.1-W43B：同步写服务端（内部防抖 350ms，且只合并本页这一格）。 */
      savePageLayout(page, next);
    },
    [page],
  );

  const choosePreset = (preset: GridPreset) => {
    setMenu(false);
    const next = layoutFromPreset(modules, preset);
    if (editing) setDraft(next);
    else apply(next);
  };

  /* 外部入口（命令条里的布局图标 / 顶栏的「布局 ▾」）。走的是与工具条完全相同的
     `choosePreset`，所以"切预设"只有一条实现路径。 */
  useImperativeHandle(ref, () => ({
    choosePreset: (id: string) => {
      const preset = presets.find((item) => item.id === id);
      if (preset) choosePreset(preset);
    },
    /* V4.3.2-W47B：已经在编辑态就原样留着——`setDraft(current => current ?? …)`
       保证不会把用户拖了一半的草稿冲掉。 */
    startEdit: () => {
      setMenu(false);
      setDraft((current) => current ?? { ...layout });
    },
  }), [presets, modules, editing, layout]); // eslint-disable-line react-hooks/exhaustive-deps

  const move = (id: string, direction: -1 | 1) => {
    if (!draft) return;
    const order = [...draft.order];
    const index = order.indexOf(id);
    const target = index + direction;
    if (index < 0 || target < 0 || target >= order.length) return;
    [order[index], order[target]] = [order[target], order[index]];
    setDraft({ ...draft, order, preset: "custom" });
  };

  const swap = (from: string, to: string) => {
    if (!draft || from === to) return;
    const order = [...draft.order];
    const a = order.indexOf(from);
    const b = order.indexOf(to);
    if (a < 0 || b < 0) return;
    [order[a], order[b]] = [order[b], order[a]];
    setDraft({ ...draft, order, preset: "custom" });
  };

  const beginResize = (module: GridModule, event: React.PointerEvent<HTMLDivElement>) => {
    if (!draft) return;
    event.preventDefault();
    event.stopPropagation();
    const body = bodyRef.current;
    if (!body) return;
    const rect = body.getBoundingClientRect();
    const colUnit = (rect.width + GAP) / COLS;
    const rowUnit = ROW_UNIT + GAP;
    const start = { ...(draft.sizes[module.id] ?? { w: COLS, h: 1 }) };
    const originX = event.clientX;
    const originY = event.clientY;
    setResizing(module.id);
    document.body.style.userSelect = "none";

    const onMove = (moveEvent: PointerEvent) => {
      const w = clampSpan(
        start.w + (moveEvent.clientX - originX) / colUnit,
        module.minW ?? 1,
        COLS,
      );
      const h = clampSpan(start.h + (moveEvent.clientY - originY) / rowUnit, module.minH ?? 1, MAX_H);
      setDraft((live) =>
        live ? { ...live, preset: "custom", sizes: { ...live.sizes, [module.id]: { w, h } } } : live,
      );
    };
    const finish = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", finish);
      window.removeEventListener("pointercancel", finish);
      document.body.style.userSelect = "";
      setResizing(null);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", finish);
    window.addEventListener("pointercancel", finish);
  };

  return (
    <div className="module-grid">
      {/* V4.3.2-W47B：非编辑态下 `hideBar` 行为一字不变（零额外 chrome）；编辑态
          无论如何都要画确认条，否则顶栏点进来的用户看不到「应用 / 取消」。 */}
      {hideBar && !editing ? null : (
      <div className="grid-bar">
        {editing ? (
          <>
            <span className="grid-hint">{t("拖动卡片换位 · 拖右下角改大小")}</span>
            <button className="btn" onClick={() => setDraft(null)}>
              {t("取消")}
            </button>
            <button
              className="btn"
              onClick={() => setDraft(layoutFromPreset(modules, presets[0]))}
            >
              <RotateCcw size={12} /> {t("重置")}
            </button>
            {/* V4.3.2-W47B：应用后顺手退出编辑态。以前只 `apply(draft)`，
                布局存下去了但编辑条还挂着、卡片仍可拖——用户以为没保存成功。 */}
            <button
              className="btn primary"
              onClick={() => {
                apply(draft);
                setDraft(null);
              }}
            >
              <Check size={12} /> {t("应用")}
            </button>
          </>
        ) : (
          <div className="grid-preset">
            <button
              className="btn"
              title={t("切换布局")}
              aria-haspopup="menu"
              aria-expanded={menu}
              onClick={() => setMenu((open) => !open)}
            >
              <LayoutGrid size={13} /> {activePreset?.label ?? t("自定义布局")}
              <ChevronDown size={12} />
            </button>
            {menu ? (
              <>
                <div className="grid-menu-back" onClick={() => setMenu(false)} />
                <div className="grid-menu" role="menu">
                  {presets.map((preset) => (
                    <button
                      key={preset.id}
                      role="menuitemradio"
                      aria-checked={preset.id === layout.preset}
                      className="grid-menu-item"
                      onClick={() => choosePreset(preset)}
                    >
                      <MiniGrid modules={modules} preset={preset} />
                      <span className="grid-menu-text">
                        <b>{preset.label}</b>
                        {preset.hint ? <i>{preset.hint}</i> : null}
                      </span>
                      <span className="grid-menu-check">
                        {preset.id === layout.preset ? <Check size={12} /> : null}
                      </span>
                    </button>
                  ))}
                  <div className="grid-menu-sep" />
                  <button
                    className="grid-menu-item is-plain"
                    onClick={() => {
                      setMenu(false);
                      setDraft({ ...layout });
                    }}
                  >
                    <LayoutGrid size={14} />
                    <span className="grid-menu-text">
                      <b>{t("自定义布局")}</b>
                      <i>{t("调整大小与顺序")}</i>
                    </span>
                  </button>
                </div>
              </>
            ) : null}
          </div>
        )}
      </div>
      )}

      <div className="grid-body" ref={bodyRef} data-editing={editing ? "1" : undefined}>
        {order.map((id, index) => {
          const module = byId.get(id);
          if (!module) return null;
          const size = current.sizes[id] ?? { w: COLS, h: 1 };
          // A lone module always fills the row, whatever the preset said.
          const span = modules.length === 1 ? { w: COLS, h: size.h } : size;
          const autoHeight = Boolean(module.autoHeight) && !editing;
          // ``--row-span`` feeds the CSS height calc: a normal cell keeps the
          // exact height of the rows it spans, an auto-height cell ignores it.
          //
          // V4.1-W29：自适应高度的单元**不占行跨度**。线上故障是收起态的
          // CollapsibleBar（约 40px）被 `grid-row: span 2` 钉在 240px 的轨道里，
          // 下面留出约 200px 的死空白。`grid-row: auto` 让它只占一行、轨道高度
          // 由内容决定——收起的卡片于是紧贴到 36–44px，下一块内容紧跟着上来。
          // 编辑态照旧按 span 渲染，否则拖拽时看不到"我占了几行"。
          const style = {
            gridColumn: `span ${span.w}`,
            gridRow: autoHeight ? "auto" : `span ${span.h}`,
            "--row-span": span.h,
          } as CSSProperties;
          return (
            <section
              key={id}
              className={`grid-cell${autoHeight ? " is-auto-height" : ""}${
                dragging === id ? " is-dragging" : ""
              }${resizing === id ? " is-resizing" : ""}`}
              style={style}
              draggable={editing}
              onDragStart={(event) => {
                event.dataTransfer.setData("text/litman-module", id);
                event.dataTransfer.effectAllowed = "move";
                setDragging(id);
              }}
              onDragEnd={() => setDragging(null)}
              onDragOver={(event) => {
                if (editing) event.preventDefault();
              }}
              onDrop={(event) => {
                if (!editing) return;
                event.preventDefault();
                const from = event.dataTransfer.getData("text/litman-module") || dragging;
                if (from) swap(from, id);
                setDragging(null);
              }}
            >
              {editing ? (
                <div className="grid-cell-bar">
                  <span className="grid-cell-name">{module.title}</span>
                  <button
                    className="icon-btn mini"
                    title={t("上移")}
                    disabled={index === 0}
                    onClick={() => move(id, -1)}
                  >
                    <ArrowUp size={11} />
                  </button>
                  <button
                    className="icon-btn mini"
                    title={t("下移")}
                    disabled={index === order.length - 1}
                    onClick={() => move(id, 1)}
                  >
                    <ArrowDown size={11} />
                  </button>
                </div>
              ) : null}
              <div className="grid-cell-body">{module.node}</div>
              {editing ? (
                <div
                  className="grid-resize"
                  title={t("拖动调整大小")}
                  onPointerDown={(event) => beginResize(module, event)}
                  onDragStart={(event) => event.preventDefault()}
                >
                  ↘
                </div>
              ) : null}
              {resizing === id ? (
                <span className="grid-size mono">
                  {size.w} × {size.h}
                </span>
              ) : null}
            </section>
          );
        })}
      </div>
    </div>
  );
});

export default ModuleGrid;

function MiniGrid({ modules, preset }: { modules: GridModule[]; preset: GridPreset }) {
  return (
    <span className="mini-grid" aria-hidden>
      {modules.map((module) => {
        const size = preset.sizes[module.id] ?? { w: COLS, h: 1 };
        return (
          <i
            key={module.id}
            style={{
              gridColumn: `span ${Math.min(size.w, COLS)}`,
              gridRow: `span ${Math.min(size.h, 3)}`,
            }}
          />
        );
      })}
    </span>
  );
}
