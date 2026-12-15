/**
 * Wave 50B-1：从 `LibraryPage.tsx` 抽出的多选 / 区间连选 / 拖动划选。
 *
 * 三个独立的事实刻意不合并成一个 "selection" 对象：`pickedWorks` 以 work_id
 * 为键（翻页、改搜索词都不丢），`pickedFiles` 属于目录浏览（键是 rel_path），
 * `multiSelect` 只表示"复选框模式开着"。重置只发生在换库与「清空已选」。
 *
 * 这一页的 brush 语义比全域 `useMultiSelect` 更细（区间回退 `origin` 与
 * `suppressNextClickRef` 都在），所以选择集**不由** Hook 接管；Hook 只补窗口
 * `blur` 收尾与 body 级 `user-select: none`。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  Dispatch,
  MouseEvent as ReactMouseEvent,
  MutableRefObject,
  SetStateAction,
} from "react";
import { playSound } from "../../sound";
import type {
  BrowseFile,
  LibraryBrowsePayload,
  LibraryWork,
  LibraryWorksPayload,
} from "../../types";
import type { SelectedPdf, SelectedWork } from "./constants";

export interface UseLibrarySelectionParams {
  data: LibraryWorksPayload | null;
  browse: LibraryBrowsePayload | null;
  mode: "works" | "browse";
  fullPath: (relPath: string) => string;
  openFile: (relPath: string) => Promise<void>;
  selectedId: number | null;
  setSelectedId: Dispatch<SetStateAction<number | null>>;
  setZoteroScope: Dispatch<SetStateAction<number[] | null>>;
  /** 入口壳持有的 `useMultiSelect` 守卫开关（Wave 33B 契约：走 ref 转发）。 */
  guardStartRef: MutableRefObject<(kind: "works" | "browse") => void>;
  guardStopRef: MutableRefObject<() => void>;
}

export function useLibrarySelection({
  data, browse, mode, fullPath, openFile, selectedId, setSelectedId, setZoteroScope,
  guardStartRef, guardStopRef,
}: UseLibrarySelectionParams) {
  /* -------------------------------------------------- V3.6-W25 多选状态 ----
   * 三个独立的事实，刻意不合并成一个 "selection" 对象：
   *  - `pickedWorks` 以 work_id 为键，所以翻页、改搜索词都不会丢；
   *  - `pickedFiles` 属于「目录浏览」，键是 rel_path（同一目录内唯一）；
   *  - `multiSelect` 只表示"复选框模式开着"，不代表选了东西。
   * 重置只发生在换库与「清空已选」——这两件事都是"你现在看的是一批新东西"。
   */
  const [pickedWorks, setPickedWorks] = useState<Map<number, SelectedWork>>(
    () => new Map(),
  );
  const [pickedFiles, setPickedFiles] = useState<Map<string, SelectedPdf>>(() => new Map());
  const [multiSelect, setMultiSelect] = useState(false);

  /** Shift 连选的锚点：最后被单击/Ctrl 点过的那一行。 */
  const anchorWorkRef = useRef<number | null>(null);
  const anchorFileRef = useRef<string | null>(null);
  /* V4.3-W33B：拖动划选（brush drag-select）。
   *
   * 复选框列按下左键即进入一次"划选会话"：起始行若未选 → 本次是批量勾选，
   * 已选 → 批量取消。指针每进入一行就把「起始行 → 当前行」这条**连续区间**
   * 整体刷成目标状态——鼠标拖得再快、跳过中间几行也不会漏选。
   *
   * `origin` 是按下那一刻本页各行的原始勾选态：区间收缩回去时，区间外的行
   * 必须退回原值，否则橡皮筋拉过去再拉回来会留下一串脏勾选。
   *
   * `suppressNextClickRef` 解决一个必然发生的双重触发：拖动松手后浏览器仍然
   * 会补一个 `click`，而那个 click 落在起始行上——不抑制的话它会把刚刷好的
   * 起始行又反选回去。 */
  const brushRef = useRef<{
    kind: "works" | "browse";
    targetChecked: boolean;
    startKey: number | string;
    moved: boolean;
    origin: Map<number | string, boolean>;
  } | null>(null);
  const suppressNextClickRef = useRef(false);
  /** 只有它为真时 `.table-wrap` 才挂 `.is-brush-selecting`（禁掉拖蓝）。 */
  const [brushKind, setBrushKind] = useState<"works" | "browse" | null>(null);

  /** 吞掉划选结束后浏览器补的那一次 click。返回真表示"这次 click 已经处理"。 */
  const consumeSuppressedClick = useCallback(() => {
    if (!suppressNextClickRef.current) return false;
    suppressNextClickRef.current = false;
    return true;
  }, []);

  /**
   * 一条「已入库」文献的选择快照。
   *
   * 优先用服务端给的 `primary_abs_path`（V3.6 起 `/api/library/works` 直接带
   * 回来），其次才用本地 join 兜底。这样跨页选择永远不需要为每一行再发一次
   * 请求去问"它的 PDF 在哪"。
   */
  const snapshotOf = useCallback(
    (item: LibraryWork): SelectedWork => {
      const absolute = String(item.primary_abs_path ?? "").trim();
      const fallback = item.files.find((file) => file.exists) ?? item.files[0] ?? null;
      return {
        work_id: item.work_id,
        doi: item.doi ?? null,
        title: item.title ?? null,
        abs_path: absolute || (fallback ? fullPath(fallback.rel_path) : null),
        work_key: String(item.doi ?? "").trim() || String(item.fingerprint ?? "").trim() || "",
      };
    },
    [fullPath],
  );

  const snapshotOfFile = useCallback(
    (file: BrowseFile): SelectedPdf => ({
      rel_path: file.rel_path,
      name: file.name,
      abs_path: String(file.abs_path ?? "").trim() || fullPath(file.rel_path),
    }),
    [fullPath],
  );

  const clearSelection = useCallback(() => {
    setPickedWorks(new Map());
    setPickedFiles(new Map());
    anchorWorkRef.current = null;
    anchorFileRef.current = null;
    setZoteroScope(null);
  }, []);

  const exitMultiSelect = useCallback(() => {
    playSound("toggle");
    setMultiSelect(false);
    clearSelection();
  }, [clearSelection]);

  const pickedWorkList = useMemo(() => Array.from(pickedWorks.values()), [pickedWorks]);

  /** V4.3.1-W43B：可迁移的 `work_key`（DOI 优先，退回 `fp:` 指纹）。 */
  const migrateKeys = useMemo(
    () => pickedWorkList.map((work) => String(work.work_key ?? "").trim()).filter(Boolean),
    [pickedWorkList],
  );
  const pickedFileList = useMemo(() => Array.from(pickedFiles.values()), [pickedFiles]);
  const selectedCount = mode === "works" ? pickedWorkList.length : pickedFileList.length;
  /** 批量操作栏的门槛：显式勾选模式下 1 条即可，普通模式要 2 条以上才算"批量"。 */
  const batchOpen = selectedCount >= 2 || (multiSelect && selectedCount >= 1);

  const toggleWork = useCallback(
    (item: LibraryWork) => {
      playSound("toggle");
      setPickedWorks((current) => {
        const next = new Map(current);
        if (next.has(item.work_id)) next.delete(item.work_id);
        else next.set(item.work_id, snapshotOf(item));
        return next;
      });
      anchorWorkRef.current = item.work_id;
    },
    [snapshotOf],
  );

  const toggleFile = useCallback(
    (file: BrowseFile) => {
      playSound("toggle");
      setPickedFiles((current) => {
        const next = new Map(current);
        if (next.has(file.rel_path)) next.delete(file.rel_path);
        else next.set(file.rel_path, snapshotOfFile(file));
        return next;
      });
      anchorFileRef.current = file.rel_path;
    },
    [snapshotOfFile],
  );

  /* V4.3-W33B：区间连选抽成**一个**函数。
   *
   * 以前复选框的 `onClick` 只 `stopPropagation()`，勾选走的是无修饰键的
   * `toggleWork`——于是 Shift+Click 点在复选框本体上时，区间连选整条链被绕过去，
   * 只有点到 `<td>` 里复选框外侧的 padding 才生效。现在行本体与复选框都走下面
   * 这两个 `…Range`，锚点也共享同一个 ref：交替点复选框与行本体完全连贯。 */
  const selectWorkRange = useCallback(
    (fromKey: number, toKey: number, targetChecked: boolean, additive: boolean) => {
      const rows = data?.items ?? [];
      const from = rows.findIndex((row) => row.work_id === fromKey);
      const to = rows.findIndex((row) => row.work_id === toKey);
      if (from < 0 || to < 0) return false;
      const [low, high] = from <= to ? [from, to] : [to, from];
      setPickedWorks((current) => {
        const next = additive ? new Map(current) : new Map();
        rows.slice(low, high + 1).forEach((row) => {
          if (targetChecked) next.set(row.work_id, snapshotOf(row));
          else next.delete(row.work_id);
        });
        return next;
      });
      return true;
    },
    [data?.items, snapshotOf],
  );

  const selectFileRange = useCallback(
    (fromKey: string, toKey: string, targetChecked: boolean, additive: boolean) => {
      const rows = browse?.files ?? [];
      const from = rows.findIndex((row) => row.rel_path === fromKey);
      const to = rows.findIndex((row) => row.rel_path === toKey);
      if (from < 0 || to < 0) return false;
      const [low, high] = from <= to ? [from, to] : [to, from];
      setPickedFiles((current) => {
        const next = additive ? new Map(current) : new Map();
        rows.slice(low, high + 1).forEach((row) => {
          if (targetChecked) next.set(row.rel_path, snapshotOfFile(row));
          else next.delete(row.rel_path);
        });
        return next;
      });
      return true;
    },
    [browse?.files, snapshotOfFile],
  );

  /**
   * 行点击：三种修饰键，一套与资源管理器一致的手感。
   *
   * * 普通点击（普通模式）：单选 + 清空多选。原有的明细面板行为一字不改。
   * * 普通点击（复选框模式）：只更新明细，**不动勾选**——否则用户想看一眼某条
   *   的详情，勾好的十条就没了。
   * * `Ctrl/Cmd`：切换单条。从 0 条开始时先把"当前单选行"一起带上，这就是原生
   *   列表的 1→2 条手感。
   * * `Shift`：从锚点连选到当前行，范围只限本页可见行。
   */
  const handleWorkClick = useCallback(
    (event: ReactMouseEvent, item: LibraryWork) => {
      if (consumeSuppressedClick()) return;
      setSelectedId(item.work_id);
      const additive = event.ctrlKey || event.metaKey;
      if (event.shiftKey) {
        const anchor = anchorWorkRef.current ?? item.work_id;
        if (selectWorkRange(anchor, item.work_id, true, additive)) {
          anchorWorkRef.current = item.work_id;
          return;
        }
      }
      if (additive) {
        setPickedWorks((current) => {
          const next = new Map(current);
          if (next.has(item.work_id)) {
            next.delete(item.work_id);
          } else {
            // 1→2 条：把当前单选行一起纳入，和资源管理器一致。
            if (next.size === 0 && selectedId !== null && selectedId !== item.work_id) {
              const active = (data?.items ?? []).find((row) => row.work_id === selectedId);
              if (active) next.set(active.work_id, snapshotOf(active));
            }
            next.set(item.work_id, snapshotOf(item));
          }
          return next;
        });
        anchorWorkRef.current = item.work_id;
        return;
      }
      if (!multiSelect) {
        clearSelection();
      }
      // V4.3-W33B：复选框模式下点行本体也要维护锚点，否则「点行 → Shift 点复选框」
      // 就没有起点可连。
      anchorWorkRef.current = item.work_id;
    },
    [data?.items, multiSelect, clearSelection, selectedId, snapshotOf, selectWorkRange,
      consumeSuppressedClick],
  );

  /** 复选框点击：与行本体**同一套**区间连选，只是入口不同。 */
  const handleWorkCheckClick = useCallback(
    (event: ReactMouseEvent, item: LibraryWork) => {
      event.stopPropagation();
      if (consumeSuppressedClick()) return;
      if (event.shiftKey) {
        const anchor = anchorWorkRef.current ?? item.work_id;
        const target = !pickedWorks.has(item.work_id);
        if (selectWorkRange(anchor, item.work_id, target, true)) {
          playSound("toggle");
          anchorWorkRef.current = item.work_id;
          return;
        }
      }
      toggleWork(item);
    },
    [consumeSuppressedClick, pickedWorks, selectWorkRange, toggleWork],
  );

  const handleFileClick = useCallback(
    (event: ReactMouseEvent, file: BrowseFile) => {
      if (consumeSuppressedClick()) return;
      const additive = event.ctrlKey || event.metaKey;
      if (event.shiftKey) {
        const anchor = anchorFileRef.current ?? file.rel_path;
        if (selectFileRange(anchor, file.rel_path, true, additive)) {
          anchorFileRef.current = file.rel_path;
          return;
        }
      }
      if (additive || multiSelect) {
        toggleFile(file);
        return;
      }
      // 普通模式下的单击沿用既有行为：直接打开这个 PDF。
      void openFile(file.rel_path);
    },
    [multiSelect, openFile, selectFileRange, toggleFile, consumeSuppressedClick],
  );

  const handleFileCheckClick = useCallback(
    (event: ReactMouseEvent, file: BrowseFile) => {
      event.stopPropagation();
      if (consumeSuppressedClick()) return;
      if (event.shiftKey) {
        const anchor = anchorFileRef.current ?? file.rel_path;
        const target = !pickedFiles.has(file.rel_path);
        if (selectFileRange(anchor, file.rel_path, target, true)) {
          playSound("toggle");
          anchorFileRef.current = file.rel_path;
          return;
        }
      }
      toggleFile(file);
    },
    [consumeSuppressedClick, pickedFiles, selectFileRange, toggleFile],
  );

  /* ------------------------------------------------ V4.3-W33B 拖动划选 ---- */

  /** 划选会话结束：摘掉 `.is-brush-selecting`，并决定要不要吞掉紧随其后的 click。 */
  const endBrush = useCallback((cancelled: boolean) => {
    const session = brushRef.current;
    if (!session) return;
    brushRef.current = null;
    setBrushKind(null);
    // V4.3.1-W43B：body 的 `user-select: none` 与 Hook 侧的守卫一并收掉。
    guardStopRef.current();
    // 只有真的拖动过才吞 click：纯单击必须保持丝滑的单击体验，否则按下就开
    // 会话、松手就吞一次 click，单击反而失灵。`pointercancel` 不补 click，
    // 吞了就会吃掉下一次真实点击。
    if (session?.moved && !cancelled) {
      suppressNextClickRef.current = true;
      // 拖到别的行松手时，`click` 落在 `<tbody>` 上——没有任何处理器会消费这个
      // 标志，它就会吃掉**下一次**真实点击。所以本次 click 冒泡到 window 之后
      // 无条件清掉（React 的委托监听在 root 上，比 window 冒泡先跑）。
      window.addEventListener(
        "click",
        () => {
          suppressNextClickRef.current = false;
        },
        { once: true },
      );
    }
  }, []);

  useEffect(() => {
    // 常驻监听而不是"开会话时才挂"：`beginBrush` 里的 setState 要等下一次渲染
    // 才生效，一次快速点击的 pointerup 完全可能跑在 effect 之前——那时会话就
    // 永远收不了尾，`.is-brush-selecting` 会一直挂着。
    const finish = () => endBrush(false);
    const abort = () => endBrush(true);
    // V4.3.1-W43B：窗口失焦也要收尾——拖到窗口外切走时既没有 pointerup 也没有
    // pointercancel，不收尾的话 `.is-brush-selecting` 与 body 的 `user-select: none`
    // 会一直挂着。
    const blurred = () => endBrush(true);
    window.addEventListener("pointerup", finish);
    window.addEventListener("pointercancel", abort);
    window.addEventListener("blur", blurred);
    return () => {
      window.removeEventListener("pointerup", finish);
      window.removeEventListener("pointercancel", abort);
      window.removeEventListener("blur", blurred);
    };
  }, [endBrush]);

  /** 在复选框列按下左键：开一次划选会话，本轮的目标状态由起始行决定。 */
  const beginBrush = useCallback(
    (kind: "works" | "browse", key: number | string, currentChecked: boolean) => {
      // 上一次手势若没补 click（松手在窗口外），标志会残留到这次——新的一次按下
      // 必须把它清掉，否则这次的真实点击会被误吞。
      suppressNextClickRef.current = false;
      const origin = new Map<number | string, boolean>();
      if (kind === "works") {
        (data?.items ?? []).forEach((row) => origin.set(row.work_id, pickedWorks.has(row.work_id)));
      } else {
        (browse?.files ?? []).forEach((file) =>
          origin.set(file.rel_path, pickedFiles.has(file.rel_path)));
      }
      brushRef.current = {
        kind,
        targetChecked: !currentChecked,
        startKey: key,
        moved: false,
        origin,
      };
      setBrushKind(kind);
      // V4.3.1-W43B：压住 body 的 `user-select`，否则拖过标题会顺手选中一片汉字。
      guardStartRef.current(kind);
    },
    [data?.items, browse?.files, pickedWorks, pickedFiles],
  );

  /** 指针进入另一行：把「起始行 → 当前行」整段刷成目标状态，区间外退回原值。 */
  const brushEnter = useCallback(
    (kind: "works" | "browse", key: number | string) => {
      const session = brushRef.current;
      if (!session || session.kind !== kind) return;
      if (!session.moved && session.startKey === key) return;
      if (!session.moved) {
        // 拖动划选只在起始行播一次：逐行播会变成一串噪音。
        session.moved = true;
        playSound("toggle");
      }
      if (kind === "works") {
        const rows = data?.items ?? [];
        const from = rows.findIndex((row) => row.work_id === session.startKey);
        const to = rows.findIndex((row) => row.work_id === key);
        if (from < 0 || to < 0) return;
        const [low, high] = from <= to ? [from, to] : [to, from];
        setPickedWorks((current) => {
          const next = new Map(current);
          rows.forEach((row, index) => {
            const inside = index >= low && index <= high;
            const want = inside
              ? session.targetChecked
              : Boolean(session.origin.get(row.work_id));
            if (want) next.set(row.work_id, snapshotOf(row));
            else next.delete(row.work_id);
          });
          return next;
        });
        anchorWorkRef.current = Number(key);
      } else {
        const rows = browse?.files ?? [];
        const from = rows.findIndex((row) => row.rel_path === session.startKey);
        const to = rows.findIndex((row) => row.rel_path === key);
        if (from < 0 || to < 0) return;
        const [low, high] = from <= to ? [from, to] : [to, from];
        setPickedFiles((current) => {
          const next = new Map(current);
          rows.forEach((row, index) => {
            const inside = index >= low && index <= high;
            const want = inside
              ? session.targetChecked
              : Boolean(session.origin.get(row.rel_path));
            if (want) next.set(row.rel_path, snapshotOfFile(row));
            else next.delete(row.rel_path);
          });
          return next;
        });
        anchorFileRef.current = String(key);
      }
    },
    [data?.items, browse?.files, snapshotOf, snapshotOfFile],
  );

  /** 本页（当前可见行）全选/取消全选：复选框模式的表头也走这一条。 */  const pageWorkIds = useMemo(
    () => (data?.items ?? []).map((item) => item.work_id),
    [data?.items],
  );
  const allPageSelected =
    pageWorkIds.length > 0 && pageWorkIds.every((id) => pickedWorks.has(id));

  const togglePageWorks = useCallback(() => {
    const rows = data?.items ?? [];
    playSound("toggle");
    setPickedWorks((current) => {
      const next = new Map(current);
      const every = rows.length > 0 && rows.every((row) => next.has(row.work_id));
      rows.forEach((row) => {
        if (every) next.delete(row.work_id);
        else next.set(row.work_id, snapshotOf(row));
      });
      return next;
    });
  }, [data?.items, snapshotOf]);

  const allFilesSelected =
    (browse?.files ?? []).length > 0
    && (browse?.files ?? []).every((file) => pickedFiles.has(file.rel_path));

  const togglePageFiles = useCallback(() => {
    playSound("toggle");
    const rows = browse?.files ?? [];
    setPickedFiles((current) => {
      const next = new Map(current);
      const every = rows.length > 0 && rows.every((row) => next.has(row.rel_path));
      rows.forEach((row) => {
        if (every) next.delete(row.rel_path);
        else next.set(row.rel_path, snapshotOfFile(row));
      });
      return next;
    });
  }, [browse?.files, snapshotOfFile]);

  /** 换库：上一个库的 work_id / rel_path 在新库里没有任何意义。 */
  const resetForNewLibrary = useCallback(() => {
    setPickedWorks(new Map());
    setPickedFiles(new Map());
    setMultiSelect(false);
    anchorWorkRef.current = null;
    anchorFileRef.current = null;
  }, []);

  return {
    pickedWorks, setPickedWorks, pickedFiles, setPickedFiles,
    multiSelect, setMultiSelect, brushKind,
    pageWorkIds, allPageSelected, allFilesSelected,
    pickedWorkList, pickedFileList, selectedCount, batchOpen, migrateKeys,
    clearSelection, exitMultiSelect, resetForNewLibrary,
    toggleWork, toggleFile, togglePageWorks, togglePageFiles,
    handleWorkClick, handleWorkCheckClick, handleFileClick, handleFileCheckClick,
    beginBrush, brushEnter,
  };
}
