import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from "react";

/**
 * V4.3 Wave 33B：零依赖的表格虚拟滚动。
 *
 * 存在理由：一张 3,000 行的 `<table>` 就是 3,000 × 8 个 `<td>`。勾一个复选框
 * 就要把整张表重排一遍，Stage-2 的 WebSocket 每秒推一次进度时更是直接掉帧。
 *
 * 做法刻意保守：**不换 DOM 结构**。组件渲染在 `<tbody>` 内部，上下各放一个
 * 高度为"被跳过的行数 × 行高"的占位 `<tr>`。于是列宽、sticky 表头、主题样式、
 * `:has(> .table)` 这类选择器全部原样工作——用户看到的仍然是一张普通表格。
 *
 * 不引任何第三方库：窗口化本身只有二十行算术，引入 `react-window` 换来的
 * 是多一个依赖、少一层可读性。
 *
 * 超出 `threshold` 条才启用窗口化：几十行的表本来就不慢，窗口化只会多两次
 * `scroll` 监听与两个占位行。
 */
export interface VirtualRowsProps<T> {
  /** 当前列表（顺序即渲染顺序）。 */
  items: readonly T[];
  /** 滚动容器：通常是包住 `<table>` 的 `.table-wrap`。 */
  scrollContainerRef: RefObject<HTMLElement | null>;
  /** 单行高度（px）。必须与 CSS 里的行高一致，否则滚动条会算错。 */
  rowHeight?: number;
  /** 视口上下各多渲染几行：滚得再快也不会露出空白。 */
  overscan?: number;
  /** 小于该条数时直出全部行，零开销。 */
  threshold?: number;
  /** 占位行必须跨满整张表的列数，否则列宽会塌。 */
  colSpan: number;
  /** 展开子行的行下标（`items` 内的位置），用于高度补偿。 */
  expandedIndex?: number | null;
  /** 展开子行的额外高度（px）。 */
  expandedHeight?: number;
  /** 行渲染：调用方自己给 key（返回 `<tr>` 或包着多个 `<tr>` 的 Fragment）。 */
  renderRow: (item: T, index: number) => ReactNode;
}

/** 容器高度拿不到时（刚挂载 / 隐藏标签页）按这个高度渲染首批行，绝不留白。 */
const FALLBACK_VIEWPORT = 480;

interface Range {
  start: number;
  end: number;
}

export default function VirtualRows<T>({
  items,
  scrollContainerRef,
  rowHeight = 36,
  overscan = 10,
  threshold = 80,
  colSpan,
  expandedIndex = null,
  expandedHeight = 0,
  renderRow,
}: VirtualRowsProps<T>) {
  const count = items.length;
  const virtualized = count >= threshold;

  /** 第 i 行的顶边偏移：展开子行只给**它后面**的行加高度。 */
  const offsetOf = useCallback(
    (index: number) => {
      const base = index * rowHeight;
      return expandedIndex !== null && index > expandedIndex ? base + expandedHeight : base;
    },
    [rowHeight, expandedIndex, expandedHeight],
  );

  const totalHeight = useMemo(
    () => count * rowHeight + (expandedIndex !== null ? expandedHeight : 0),
    [count, rowHeight, expandedIndex, expandedHeight],
  );

  const [range, setRange] = useState<Range>({ start: 0, end: 0 });
  const rafRef = useRef(0);

  const compute = useCallback(() => {
    const node = scrollContainerRef.current;
    const scrollTop = node ? node.scrollTop : 0;
    const viewport = node && node.clientHeight > 0 ? node.clientHeight : FALLBACK_VIEWPORT;
    const pad = overscan * rowHeight;

    // 偏移单调递增，二分找第一个"底边越过 scrollTop - pad"的行。
    let low = 0;
    let high = count;
    while (low < high) {
      const mid = (low + high) >> 1;
      const bottom = offsetOf(mid) + rowHeight
        + (mid === expandedIndex ? expandedHeight : 0);
      if (bottom <= scrollTop - pad) low = mid + 1;
      else high = mid;
    }
    const start = Math.max(0, low);

    let end = start;
    const limit = scrollTop + viewport + pad;
    while (end < count && offsetOf(end) < limit) end += 1;

    setRange((current) =>
      current.start === start && current.end === end ? current : { start, end },
    );
  }, [
    scrollContainerRef, overscan, rowHeight, count, offsetOf, expandedIndex, expandedHeight,
  ]);

  /** 同一帧内的多次 scroll 只更新一次状态。 */
  const schedule = useCallback(() => {
    if (rafRef.current) return;
    rafRef.current = window.requestAnimationFrame(() => {
      rafRef.current = 0;
      compute();
    });
  }, [compute]);

  useEffect(() => {
    if (!virtualized) return;
    const node = scrollContainerRef.current;
    compute();
    if (!node) return;
    node.addEventListener("scroll", schedule, { passive: true });
    const observer = typeof ResizeObserver === "undefined"
      ? null
      : new ResizeObserver(() => schedule());
    observer?.observe(node);
    return () => {
      node.removeEventListener("scroll", schedule);
      observer?.disconnect();
      if (rafRef.current) {
        window.cancelAnimationFrame(rafRef.current);
        rafRef.current = 0;
      }
    };
  }, [virtualized, scrollContainerRef, compute, schedule]);

  if (!virtualized) {
    return <>{items.map((item, index) => renderRow(item, index))}</>;
  }

  const start = Math.min(range.start, Math.max(0, count - 1));
  const end = Math.max(start, Math.min(range.end, count));
  const topHeight = offsetOf(start);
  const bottomHeight = Math.max(0, totalHeight - offsetOf(end));

  return (
    <>
      {topHeight > 0 ? (
        <tr className="virtual-spacer" aria-hidden="true">
          <td colSpan={colSpan} style={{ height: topHeight }} />
        </tr>
      ) : null}
      {items.slice(start, end).map((item, offset) => renderRow(item, start + offset))}
      {bottomHeight > 0 ? (
        <tr className="virtual-spacer" aria-hidden="true">
          <td colSpan={colSpan} style={{ height: bottomHeight }} />
        </tr>
      ) : null}
    </>
  );
}
