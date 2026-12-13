import { useCallback, useEffect, useMemo, useRef, useState } from "react";

/**
 * V4.3.1-W43B（Q5）：全域统一的多选。
 *
 * 三个页面（文献库 / 发现与导入 / 下载与补齐）以前各写一套：有的 Shift 区间只在
 * 点复选框时生效、点行内别处就失灵；有的刷选没有 window 级收尾，鼠标在列表外
 * 松开就永远停在"刷选中"。这里把三条语义收敛成一个 Hook：
 *
 *  1. **普通点击**：切换单条，并把锚点移到这一条。
 *  2. **Shift + 点击**（复选框或行内任意非按钮区域）：以锚点为起点，按**可见顺序**
 *     精确连选区间。锚点不存在时退化成单条切换——不猜。
 *  3. **按住刷选**：在复选框上按下左键开始，滑过哪一行就把哪一行设成"按下时首条
 *     的目标状态"（选中或取消）；松开鼠标（含在窗口外松开）立刻结束，绝不卡死。
 *
 * 刷选期间把 `document.body` 的 `user-select` 压成 `none`：不压的话拖过文本会
 * 顺手选中一片汉字，用户想选的是行，不是字。
 *
 * ## 两种用法
 *
 * - **自持状态**（`AcquirePage`）：什么都不传，Hook 自己拿 `selected`。
 * - **受控**（`DiscoverPage` / `LibraryPage`）：传 `controlled`。这两页的选择集
 *   另有用途——`DiscoverPage` 要把它折成 `Set<number>` 交给十几处既有逻辑，
 *   `LibraryPage` 存的是 `Map<work_id, SelectedWork>` 快照——所以 Hook 只负责
 *   **锚点、区间、刷选收尾**这些交互语义，状态仍由页面持有，`onChange` 交回
 *   一个"目标集合"，页面自己决定怎么落地。
 */
export interface MultiSelectControlled {
  /** 当前选择集（页面持有）。 */
  selected: Set<string>;
  /** 目标集合写回。Hook 只在集合真的会变时调用。 */
  onChange: (next: Set<string>) => void;
}

export interface MultiSelectOptions {
  /** 当前**可见**条目的 id 顺序——区间连选与刷选都按它算。 */
  visibleIds: string[];
  /** 受控模式：传了就由页面持有状态，Hook 只出交互语义。 */
  controlled?: MultiSelectControlled;
}

export interface MultiSelectApi {
  selected: Set<string>;
  setSelected: (next: Set<string>) => void;
  toggleOne: (id: string) => void;
  handleItemClick: (id: string, event: { shiftKey: boolean }) => void;
  handleCheckPointerDown: (
    id: string,
    event: { button: number; shiftKey?: boolean; pointerId?: number },
  ) => void;
  handleItemPointerEnter: (id: string) => void;
  selectAll: (ids?: string[]) => void;
  clearSelection: () => void;
  /** 手动结束刷选（页面自己还有一套收尾时用）。 */
  stopBrush: () => void;
  /**
   * 只开"刷选中"守卫：压住 body 的 `user-select` 并让 window 级收尾生效，
   * **不改选择集**。给已经自带刷选实现、只缺收尾与文本抑制的页面用
   * （`LibraryPage` 的 brush 还要维护区间回退与 click 抑制，不能整体接管）。
   */
  beginBrushGuard: () => void;
  isDragging: boolean;
}

export default function useMultiSelect({
  visibleIds,
  controlled,
}: MultiSelectOptions): MultiSelectApi {
  const [innerSelected, setInnerSelected] = useState<Set<string>>(() => new Set());
  const [isDragging, setIsDragging] = useState(false);
  const anchorRef = useRef<string | null>(null);
  /** 刷选进行中的目标状态：首条按下时是选中，拖动就是选中；反之取消。 */
  const brushRef = useRef<{ target: boolean } | null>(null);
  /** 只开了守卫（没接管选择集）的刷选会话，见 `beginBrushGuard`。 */
  const guardRef = useRef(false);
  const orderRef = useRef<string[]>(visibleIds);
  orderRef.current = visibleIds;

  const selected = controlled ? controlled.selected : innerSelected;
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  /** 受控对象每次渲染都是新的；走 ref 才不会让 `commit` 及其下游回调跟着重建。 */
  const controlledRef = useRef(controlled);
  controlledRef.current = controlled;

  /** 唯一的写入口：自持就 setState，受控就交回页面。 */
  const commit = useCallback((updater: (current: Set<string>) => Set<string>) => {
    const next = updater(selectedRef.current);
    const owner = controlledRef.current;
    if (owner) owner.onChange(next);
    else setInnerSelected(next);
  }, []);

  const setSelected = useCallback(
    (next: Set<string>) => {
      commit(() => new Set(next));
    },
    [commit],
  );

  const toggleOne = useCallback(
    (id: string) => {
      anchorRef.current = id;
      commit((current) => {
        const next = new Set(current);
        if (next.has(id)) next.delete(id);
        else next.add(id);
        return next;
      });
    },
    [commit],
  );

  const handleItemClick = useCallback(
    (id: string, event: { shiftKey: boolean }) => {
      if (!event.shiftKey) {
        toggleOne(id);
        return;
      }
      const order = orderRef.current;
      const anchor = anchorRef.current;
      if (!anchor || !order.includes(anchor) || !order.includes(id)) {
        /* 没有锚点就老实退化成单条：凭猜测连选一段比不连选更糟。 */
        toggleOne(id);
        return;
      }
      const from = order.indexOf(anchor);
      const to = order.indexOf(id);
      const [low, high] = from <= to ? [from, to] : [to, from];
      const range = order.slice(low, high + 1);
      anchorRef.current = id;
      commit((current) => {
        const next = new Set(current);
        for (const key of range) next.add(key);
        return next;
      });
    },
    [commit, toggleOne],
  );

  const stopBrush = useCallback(() => {
    if (!brushRef.current && !guardRef.current) return;
    brushRef.current = null;
    guardRef.current = false;
    setIsDragging(false);
    document.body.style.userSelect = "";
  }, []);

  const beginBrushGuard = useCallback(() => {
    /* 只开守卫：没有目标状态，也不碰选择集——所以 `handleItemPointerEnter`
       依然什么都不做（它只看 `brushRef`）。收尾仍走同一套 window 监听。 */
    guardRef.current = true;
    setIsDragging(true);
    document.body.style.userSelect = "none";
  }, []);

  const handleCheckPointerDown = useCallback(
    (id: string, event: { button: number; shiftKey?: boolean }) => {
      /* 只认左键。Shift 按下时不进刷选——那是要走区间连选，起点不能被刷选改掉。 */
      if (event.button !== 0 || event.shiftKey) return;
      const target = !selectedRef.current.has(id);
      brushRef.current = { target };
      anchorRef.current = id;
      setIsDragging(true);
      document.body.style.userSelect = "none";
      commit((current) => {
        const next = new Set(current);
        if (target) next.add(id);
        else next.delete(id);
        return next;
      });
    },
    [commit],
  );

  const handleItemPointerEnter = useCallback(
    (id: string) => {
      const brush = brushRef.current;
      if (!brush) return;
      commit((current) => {
        if (brush.target === current.has(id)) return current;
        const next = new Set(current);
        if (brush.target) next.add(id);
        else next.delete(id);
        return next;
      });
    },
    [commit],
  );

  const selectAll = useCallback(
    (ids?: string[]) => {
      const source = ids ?? orderRef.current;
      commit(() => new Set(source));
    },
    [commit],
  );

  const clearSelection = useCallback(() => {
    anchorRef.current = null;
    commit(() => new Set());
  }, [commit]);

  /* 松手必须结束刷选——哪怕鼠标是在列表外面松的。挂在 window 上，组件卸载时摘掉。
   * `blur` 也要收尾：拖到窗口外切走时既没有 pointerup 也没有 pointercancel，
   * 不收尾的话 `user-select: none` 会一直挂在 body 上。 */
  useEffect(() => {
    const onUp = () => stopBrush();
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
    window.addEventListener("blur", onUp);
    return () => {
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
      window.removeEventListener("blur", onUp);
      document.body.style.userSelect = "";
    };
  }, [stopBrush]);

  return useMemo(
    () => ({
      selected,
      setSelected,
      toggleOne,
      handleItemClick,
      handleCheckPointerDown,
      handleItemPointerEnter,
      selectAll,
      clearSelection,
      stopBrush,
      beginBrushGuard,
      isDragging,
    }),
    [selected, setSelected, toggleOne, handleItemClick, handleCheckPointerDown,
      handleItemPointerEnter, selectAll, clearSelection, stopBrush, beginBrushGuard,
      isDragging],
  );
}
