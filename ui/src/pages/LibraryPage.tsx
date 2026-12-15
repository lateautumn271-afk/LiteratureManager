import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, api } from "../api";
import ActivityBar from "../components/ActivityBar";
import { ContextMenu, useContextMenu } from "../components/ContextMenu";
import { useLayoutSlot } from "../components/LayoutRegistry";
import ModuleGrid, { type GridHandle } from "../components/ModuleGrid";
import VirtualRows from "../components/VirtualRows";
import useMultiSelect from "../hooks/useMultiSelect";
import { playSound } from "../sound";
import type {
  LibraryBrowsePayload,
  LibraryEntry,
  LibraryRemovePayload,
  LibraryWork,
  LibraryWorksPayload,
} from "../types";
import { useT } from "../i18n";
import {
  PAGE_SIZE,
  PRESETS,
  externalIdEntries,
  friendlyError,
} from "./library/constants";
import { useLibraryZotero } from "./library/useLibraryZotero";
import { useLibraryAdopt } from "./library/useLibraryAdopt";
import { useLibraryPlan } from "./library/useLibraryPlan";
import { useLibrarySelection } from "./library/useLibrarySelection";
import { useLibraryMenus } from "./library/useLibraryMenus";
import LibraryToolbar from "./library/LibraryToolbar";
import LibraryWorksTable from "./library/LibraryWorksTable";
import LibraryDetailDrawer from "./library/LibraryDetailDrawer";
import LibraryMaintenanceBar from "./library/LibraryMaintenanceBar";
import LibraryDirBrowser from "./library/LibraryDirBrowser";
import LibraryModals from "./library/LibraryModals";

interface Props {
  onChanged: () => void;
  onNotice: (text: string) => void;
  onOpenHelp: (anchor: string) => void;
  /**
   * V3.6-W25：把选中的本地 PDF 交给「发现与导入」批量解析。
   *
   * 交接必须经过 App，因为两个页面是兄弟节点且都常驻挂载——文献库不能自己
   * `import` 发现页，发现页也不该反过来读文献库的状态。App 只转交一个带 id 的
   * 载荷，消费权归发现页（用完立刻清 token）。
   */
  onSendToDiscover: (paths: string[]) => void;
}

/** 与后端 `MAX_BATCH_FILES` 同一个上限：超出部分在这里就截断并如实告知。
 *  V4.3-W34：后端 Wave 33A 已把上限提到 2000，这个「送去批量解析」的闸门跟着提。
 *  **注意** Zotero 实时直推的 50 篇上限与 OpenAlex「50 条/批」是另外两件事，
 *  它们不是这个常量，也不该被这个改动波及。 */

export default function LibraryPage({
  onChanged, onNotice, onOpenHelp, onSendToDiscover,
}: Props) {
  const t = useT();
  const presets = PRESETS.map((preset) => ({
    ...preset,
    label: t(preset.label),
    hint: preset.hint ? t(preset.hint) : undefined,
  }));
  const [libraries, setLibraries] = useState<LibraryEntry[]>([]);
  const [libId, setLibId] = useState("");
  const [data, setData] = useState<LibraryWorksPayload | null>(null);
  const [offset, setOffset] = useState(0);
  // Monotonic request id: switching libraries or typing quickly must never let
  // a slow earlier response overwrite the newer library's rows.
  const reqIdRef = useRef(0);
  const [selectedId, setSelectedId] = useState<number | null>(null);

  const [query, setQuery] = useState("");
  const [debounced, setDebounced] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [register, setRegister] = useState(false);
  const [regName, setRegName] = useState("");
  const regNameRef = useRef<HTMLInputElement | null>(null);
  const [regPath, setRegPath] = useState("");
  /* V3.4-W20：原生文件夹选择 + 「取消登记」。三件事都不能靠"看起来像成功"：
     选择器可能是用户主动取消、也可能是这台机器根本没有 GUI；删除库更是必须
     先说清楚"只删登记、不删文件"，再让用户按一次确认。 */
  const [picking, setPicking] = useState(false);
  const [removeOpen, setRemoveOpen] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [removeError, setRemoveError] = useState("");
  const [recursive, setRecursive] = useState(false);
  // V3.1-W12：默认保守——只有"丢失结构"或"元数据冲突"的文件才改名。
  const [strictRename, setStrictRename] = useState(false);
  const [mode, setMode] = useState<"works" | "browse">("works");
  const [browsePath, setBrowsePath] = useState("");
  const [browse, setBrowse] = useState<LibraryBrowsePayload | null>(null);
  const [browseBusy, setBrowseBusy] = useState(false);
  /**
   * V4.4-W50A：目录浏览视图接上 `<VirtualRows>`。
   *
   * 一个装满 PDF 的文件夹动辄上千行，一张全量 `<table>` 就是上万颗 `<td>`——勾一个
   * 复选框都要整表重排。这里把「文件夹 + 文件」合成一条有序列表交给窗口化渲染：
   * 低于阈值时组件原样直出（零开销、DOM 与以前一模一样），超过阈值才放上下两个
   * 占位 `<tr>`。多选 / 框选 / 右键菜单 / 键盘交互都挂在行上，行为不变。
   */
  const browseRows = useMemo(
    () => [
      ...(browse?.dirs ?? []).map((dir) => ({ kind: "dir" as const, dir })),
      ...(browse?.files ?? []).map((file) => ({ kind: "file" as const, file })),
    ],
    [browse?.dirs, browse?.files],
  );
  /** 目录表的滚动容器：`.table-wrap.tall` 自己滚，窗口化要读它的 scrollTop。 */
  /* V4.3.1-W43B（Q5）：划选的**收尾与文本抑制**交给全域统一的 `useMultiSelect`。
   *
   * 这一页的 brush 是 V4.3-W33B 落地的完整实现——区间回退（`origin`）与
   * `suppressNextClickRef` 都在，语义比 Hook 更细，所以选择集**不由** Hook 接管。
   * 但它缺两条：窗口 `blur` 时会话收不了尾（`.is-brush-selecting` 会一直挂着），
   * 以及 body 级 `user-select: none`（拖过标题会顺手选中一片汉字）。Hook 的
   * `beginBrushGuard` / `stopBrush` 正好补这两条，且不碰选择集。
   *
   * `visibleIds` 只是给 Hook 算区间用；这里不调 `handleItemPointerEnter`，
   * 所以传当前可见行的键即可。 */
  const workRowKeys = useMemo(
    () => (data?.items ?? []).map((item) => String(item.work_id)),
    [data?.items],
  );
  const fileRowKeys = useMemo(
    () => (browse?.files ?? []).map((file) => file.rel_path),
    [browse?.files],
  );
  const workBrushGuard = useMultiSelect({ visibleIds: workRowKeys });
  const fileBrushGuard = useMultiSelect({ visibleIds: fileRowKeys });
  /** `endBrush` 的依赖是空数组（Wave 33B 契约），所以守卫的开关走 ref 转发。 */
  const guardStopRef = useRef(() => {});
  const guardStartRef = useRef((_kind: "works" | "browse") => {});
  guardStopRef.current = () => {
    workBrushGuard.stopBrush();
    fileBrushGuard.stopBrush();
  };
  guardStartRef.current = (kind) => {
    (kind === "works" ? workBrushGuard : fileBrushGuard).beginBrushGuard();
  };
  const browseWrapRef = useRef<HTMLDivElement>(null);
  /** V4.3.1-W43B：跨库迁移弹窗（ADR-0003：先预览计划，再审批执行）。 */
  const [migrateOpen, setMigrateOpen] = useState(false);
  /**
   * V4.3.2-W47B：「从库移除记录」的确认弹窗。
   *
   * 非空数组即展示弹窗。**只摘数据库索引**——磁盘上的 PDF 一个字节都不动，
   * 所以这个弹窗不走 `danger` 按钮，也不用"删除"字样。
   */
  const [removeTargets, setRemoveTargets] = useState<LibraryWork[] | null>(null);
  const [removingWorks, setRemovingWorks] = useState(false);

  const { menu, openMenu, closeMenu } = useContextMenu();
  /* V4.0-W27：布局入口从"独占一行的 均衡 ▾"搬进「管理 ▾」，所以预设的当前值
     必须由页面持有——网格自己那条工具条已经被 hideBar 藏起来了。 */
  const gridRef = useRef<GridHandle>(null);
  const [gridPreset, setGridPreset] = useState("balanced");
  /* V4.0.1（Wave 28）：布局入口搬进顶栏那个四页共用的「⊞ 布局」。 */
  useLayoutSlot({
    page: "library",
    presets,
    presetId: gridPreset,
    choose: (id) => {
      const preset = presets.find((item) => item.id === id);
      if (preset) gridRef.current?.choosePreset(preset.id);
    },
    // V4.3.2-W47B：把编辑态入口交回顶栏——`hideBar` 之后它是唯一入口。
    edit: () => gridRef.current?.startEdit(),
  });
  /* 维护卡默认收起：它一年点几次，而列表与详情每天都要看。有计划或有审批面板
     打开时自动展开，否则"生成完计划却看不见"就是退步。 */
  const [maintenanceOpen, setMaintenanceOpen] = useState(false);




  const loadLibraries = useCallback(async (select?: string) => {
    const payload = await api.get<{ ok: boolean; libraries: LibraryEntry[] }>("/api/libraries");
    const list = payload.libraries ?? [];
    setLibraries(list);
    setLibId((current) => {
      const wanted = select ?? current;
      if (list.some((item) => item.id === wanted)) return wanted;
      return list[0]?.id ?? "";
    });
  }, []);

  const loadWorks = useCallback(async () => {
    if (!libId) {
      setData(null);
      return;
    }
    const reqId = reqIdRef.current + 1;
    reqIdRef.current = reqId;
    setBusy(true);
    setError("");
    try {
      const params = new URLSearchParams({
        limit: String(PAGE_SIZE),
        offset: String(offset),
      });
      if (debounced) params.set("q", debounced);
      const payload = await api.get<LibraryWorksPayload>(
        `/api/libraries/${encodeURIComponent(libId)}/works?${params.toString()}`,
      );
      if (reqId !== reqIdRef.current) return; // a newer request already won
      setData(payload);
      setSelectedId((current) =>
        payload.items.some((item) => item.work_id === current)
          ? current
          : payload.items[0]?.work_id ?? null,
      );
    } catch (caught) {
      if (reqId !== reqIdRef.current) return;
      // 只有"换库"才该清空：旧表格属于上一个库，留着会张冠李戴。
      // 同一个库的暂时性锁冲突/网络抖动，保留屏幕上已有的表，只报原因。
      setData((prev) => (prev && prev.library.id === libId ? prev : null));
      setError(friendlyError(caught, t));
    } finally {
      if (reqId === reqIdRef.current) setBusy(false);
    }
  }, [libId, debounced, offset]);

  useEffect(() => {
    void loadLibraries().catch((caught) =>
      setError(caught instanceof Error ? caught.message : t("读取库失败")),
    );
  }, [loadLibraries]);


  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebounced(query.trim());
      setOffset(0); // a new search starts at page 1
    }, 260);
    return () => window.clearTimeout(timer);
  }, [query]);

  useEffect(() => {
    void loadWorks();
  }, [loadWorks]);







  const loadBrowse = useCallback(async () => {
    if (!libId) {
      setBrowse(null);
      return;
    }
    setBrowseBusy(true);
    setError("");
    try {
      const params = new URLSearchParams();
      if (browsePath) params.set("path", browsePath);
      const suffix = params.toString() ? `?${params.toString()}` : "";
      const payload = await api.get<LibraryBrowsePayload>(
        `/api/libraries/${encodeURIComponent(libId)}/browse${suffix}`,
      );
      setBrowse(payload);
    } catch (caught) {
      setBrowse(null);
      setError(caught instanceof Error ? caught.message : t("读取目录失败"));
    } finally {
      setBrowseBusy(false);
    }
  }, [libId, browsePath]);

  useEffect(() => {
    if (mode === "browse") void loadBrowse();
  }, [mode, loadBrowse]);

  // Switching libraries always restarts browsing at that library's root — a
  // subdirectory of the previous library has no meaning in the new one.
  useEffect(() => {
    setBrowsePath("");
    setBrowse(null);
  }, [libId]);


  const selected: LibraryWork | null = useMemo(
    () => data?.items.find((item) => item.work_id === selectedId) ?? null,
    [data, selectedId],
  );

  // V3.2-W15：徽章只在有值时出现，所以先算好再渲染，别在 JSX 里跑两遍。
  const selectedExternalIds = useMemo(
    () => (selected ? externalIdEntries(selected) : []),
    [selected],
  );

  // Pager arithmetic lives here so the table and the bar can never disagree.
  const totalWorks = data?.total ?? 0;
  const pageCount = Math.max(1, Math.ceil(totalWorks / PAGE_SIZE));
  const pageIndex = Math.min(pageCount, Math.floor(offset / PAGE_SIZE) + 1);

  const registerLibrary = useCallback(async () => {
    if (!regName.trim() || !regPath.trim()) {
      setError(t("名称与路径必填"));
      return;
    }
    setBusy(true);
    setError("");
    try {
      const payload = await api.post<{ ok: boolean; library: LibraryEntry }>("/api/libraries", {
        name: regName.trim(),
        path: regPath.trim(),
      });
      setRegName("");
      setRegPath("");
      setRegister(false);
      await loadLibraries(payload.library.id);
      onChanged();
      playSound("success");
      onNotice(t("已登记 · {name}", { name: payload.library.name }));
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("登记失败"));
    } finally {
      setBusy(false);
    }
  }, [regName, regPath, loadLibraries, onChanged, onNotice]);

  /**
   * V3.4-W20：打开系统原生文件夹对话框。
   *
   * 服务端把对话框放在工作线程里，这里只等一个结果。三种回答必须分开处理：
   * 选中（回填路径 + 库名为空时回填文件夹名）、取消（什么都不做，这不是错误）、
   * 本机没有 GUI（明确告诉用户手动粘贴，而不是抛一句看不懂的异常）。
   */
  const pickFolder = useCallback(async () => {
    if (picking) return;
    setPicking(true);
    setError("");
    try {
      const payload = await api.pickFolder(regPath.trim() || undefined);
      if (payload.cancelled || !payload.path) return;
      setRegPath(payload.path);
      // 只在用户没写名字时自动填：已经敲进去的库名不能被「选择文件夹」覆盖。
      setRegName((current) => (current.trim() ? current : payload.suggested_name ?? ""));
    } catch (caught) {
      const code = caught instanceof ApiError ? caught.code : "";
      setError(
        code === "E_FOLDER_PICKER_UNAVAILABLE"
          ? t("无法打开系统文件夹选择框（当前环境没有图形界面），请手动粘贴路径")
          : friendlyError(caught, t),
      );
    } finally {
      setPicking(false);
    }
  }, [picking, regPath, t]);

  /** 当前要取消登记的库，以及屏幕上已经算好的计数（弹窗要展示它们）。 */
  const removeTarget = useMemo(() => {
    if (!libId) return null;
    const entry = libraries.find((item) => item.id === libId) ?? null;
    const counts = data && data.library.id === libId ? data.counts : null;
    return { entry, counts };
  }, [libId, libraries, data]);

  /**
   * V3.4-W20：取消登记（**不是**删除）。
   *
   * 只发 `reassign_children: true`：它既是「把落在子库目录下的文件改归子库」的
   * 指令，也是服务端要求的人工确认信号——非空库没有它会被 409 挡回来。这个接口
   * 从头到尾没有删除磁盘文件的能力，所以这里也不存在「误删」的分支。
   */
  const removeLibraryNow = useCallback(async () => {
    if (!libId || removing) return;
    const target = libraries.find((item) => item.id === libId) ?? null;
    const label = target?.name ?? libId;
    setRemoving(true);
    setRemoveError("");
    try {
      const payload: LibraryRemovePayload = await api.removeLibrary(libId);
      setRemoveOpen(false);
      // 切到列表里剩下的第一个库；一个都不剩就回到空状态。
      const remaining = libraries.filter((item) => item.id !== libId);
      await loadLibraries(remaining[0]?.id);
      onChanged();
      onNotice(
        payload.backup_path
          ? t("已取消登记「{name}」· 已备份数据库 · 硬盘文件未变动", { name: label })
          : t("已取消登记「{name}」· 硬盘文件未变动", { name: label }),
      );
    } catch (caught) {
      const code = caught instanceof ApiError ? caught.code : "";
      setRemoveError(
        code === "E_LIBRARY_NON_EMPTY"
          ? t("这个库仍有索引文件，已刷新计数，请再确认一次")
          : friendlyError(caught, t) || t("取消登记失败"),
      );
    } finally {
      setRemoving(false);
    }
  }, [libId, removing, libraries, loadLibraries, onChanged, onNotice, t]);

  const openFile = useCallback(
    async (relPath: string) => {
      try {
        await api.post(`/api/libraries/${encodeURIComponent(libId)}/open-file`, {
          rel_path: relPath,
        });
        onNotice(t("已打开"));
      } catch (caught) {
        setError(caught instanceof Error ? caught.message : t("打开失败"));
      }
    },
    [libId, onNotice],
  );

  const openDir = useCallback(
    async (relPath = "") => {
      if (!libId) return;
      try {
        await api.post(`/api/libraries/${encodeURIComponent(libId)}/open-dir`, {
          rel_path: relPath,
        });
        onNotice(t("已打开目录"));
      } catch (caught) {
        setError(caught instanceof Error ? caught.message : t("打开目录失败"));
      }
    },
    [libId, onNotice],
  );







  const rootPath =
    data?.library.root_path ||
    browse?.root_path ||
    libraries.find((item) => item.id === libId)?.root_path ||
    "";


  const fullPath = useCallback(
    (relPath: string) => {
      if (!rootPath) return relPath;
      if (!relPath) return rootPath;
      const sep = rootPath.includes("\\") ? "\\" : "/";
      return `${rootPath.replace(/[\\/]+$/, "")}${sep}${relPath.replace(/[\\/]+/g, sep)}`;
    },
    [rootPath],
  );

  const {
    zotero, zoteroMatches, zoteroPanel, setZoteroPanel, zoteroBusy,
    zoteroNote, setZoteroNote, zoteroFormat, setZoteroFormat,
    zoteroIncremental, setZoteroIncremental, zoteroExported,
    zoteroScope, setZoteroScope,
    openInZotero, exportToZotero, pushToZotero,
  } = useLibraryZotero({ libId, data, t, onNotice, setError });

  const {
    probe, adoptOpen, setAdoptOpen, adoptStatus,
    adoptEnrich, setAdoptEnrich, adoptResolve, setAdoptResolve,
    adoptError, adoptStarting,
    adoptRunning, adoptCancelling, adoptCancelSecs,
    adoptPercent, adoptEta, adoptCurrent, adoptReportName,
    startAdopt, cancelAdopt, loadProbe,
  } = useLibraryAdopt({ libId, t, onNotice, onChanged, loadWorks });

  const {
    plan, setPlan, planBusy, planStep, planTask, applyTask, aborting,
    applyOpen, setApplyOpen, confirmed, setConfirmed,
    applyError, setApplyError, applyResult, setApplyResult,
    makePlan, applyPlan, abortTask,
  } = useLibraryPlan({
    libId, t, onNotice, onChanged, loadWorks, loadBrowse, mode,
    recursive, strictRename, setBusy, setError,
  });

  useEffect(() => {
    setApplyResult(null);
    setApplyError("");
  }, [libId]);

  const {
    pickedWorks, setPickedWorks, pickedFiles,
    multiSelect, setMultiSelect, brushKind,
    pageWorkIds, allPageSelected, allFilesSelected,
    pickedWorkList, pickedFileList, selectedCount, batchOpen, migrateKeys,
    clearSelection, exitMultiSelect, resetForNewLibrary,
    toggleWork, toggleFile, togglePageWorks, togglePageFiles,
    handleWorkClick, handleWorkCheckClick, handleFileClick, handleFileCheckClick,
    beginBrush, brushEnter,
  } = useLibrarySelection({
    data, browse, mode, fullPath, openFile, selectedId, setSelectedId, setZoteroScope,
    guardStartRef, guardStopRef,
  });

  // V3.6-W25：选择必须跟着换库清空。保留上一个库的 work_id 会让「批量复制路径」
  // 复制出用户根本没在看的文献——那是比"选择被清掉"严重得多的错误。
  useEffect(() => {
    resetForNewLibrary();
    setZoteroScope(null);
  }, [libId, resetForNewLibrary, setZoteroScope]);


  /**
   * V4.3.2-W47B：打开「从库移除记录」确认弹窗。
   *
   * 入参只给 id：批量条与右键菜单手里的快照是 `SelectedWork`（没有 `files`），
   * 而弹窗要判断"磁盘文件是否缺失"，必须用完整的 `LibraryWork`。
   * 跨页选中的行当前页查不到，就按"文件未知"处理——宁可少报一条缺失提示，
   * 也不谎报一个数字。
   */
  const openRemoveWorksModal = useCallback(
    (workIds: number[]) => {
      if (!libId || !workIds.length) return;
      const rows = data?.items ?? [];
      const targets: LibraryWork[] = workIds.map((workId) => {
        const found = rows.find((row) => row.work_id === workId);
        if (found) return found;
        const picked = pickedWorks.get(workId);
        return {
          work_id: workId,
          doi: picked?.doi ?? null,
          title: picked?.title ?? null,
          first_author_family: null,
          year: null,
          journal: null,
          authors: [],
          kind: "",
          files: [],
        };
      });
      setRemoveTargets(targets);
    },
    [data?.items, libId, pickedWorks],
  );

  /** V4.3.2-W47B：提交移除——只动数据库索引，磁盘文件一个字节都不碰。 */
  const removeWorksNow = useCallback(async () => {
    if (!libId || !removeTargets?.length) return;
    const ids = removeTargets.map((work) => work.work_id);
    setRemovingWorks(true);
    try {
      const res = await api.removeLibraryWorks(libId, ids);
      const gone = new Set(res.removed_work_ids ?? []);
      setRemoveTargets(null);
      setPickedWorks((current) => {
        const next = new Map(current);
        for (const id of gone) next.delete(id);
        return next;
      });
      // 详情面板正开着被移除的那篇就关掉，否则它会指着一行已经不存在的记录。
      setSelectedId((current) => (current !== null && gone.has(current) ? null : current));
      await loadLibraries();
      await loadWorks();
      await loadProbe();
      onChanged();
      playSound("success");
      onNotice(t("已从文献库移除 {n} 条索引记录（磁盘文件未动）", {
        n: (res.removed_work_ids ?? []).length,
      }));
    } catch (caught) {
      playSound("warn");
      onNotice(friendlyError(caught, t));
    } finally {
      setRemovingWorks(false);
    }
  }, [friendlyError, libId, loadLibraries, loadProbe, loadWorks, onChanged, onNotice,
      removeTargets, t]);







  const {
    batchMenu, manageItems, batchBar, copy, workMenu, dirMenu, browseFileMenu,
  } = useLibraryMenus({
    t, libId, mode, browsePath, setBrowsePath, selectedCount, batchOpen, pickedWorkList, pickedFileList,
    migrateKeys, clearSelection, openRemoveWorksModal, openFile, openDir, fullPath,
    onNotice, onSendToDiscover, setError, setZoteroScope, setZoteroNote,
    setZoteroPanel, register, setRegister, adoptOpen, setAdoptOpen, zoteroPanel,
    setRemoveError, setRemoveOpen, setMigrateOpen,
  });

  /** 空状态里的按钮：把登记表单打开并直接聚焦到名称，少点一次。 */
  const focusRegister = () => {
    setRegister(true);
    window.setTimeout(() => regNameRef.current?.focus(), 60);
  };



  /* Wave 50B-1：`planBar` 由入口壳渲染、以 ReactNode 传给维护条。
     `test_v30_polish3` 逐字断言入口文件里同时有 `from "../components/ActivityBar"`
     与 `<ActivityBar`，所以渲染点必须留在这一层。 */
  const planBar = <ActivityBar label={planStep} stepKey={planStep} />;

  return (
    <div className="page">
      {/* Single-Header Law：这一页不再写自己的标题。导航与顶栏已经把「文献库」
          写了一遍，页面里再写一次只是多占 44px。统计数字也从一摞徽章收成一句
          `.stat-inline`，放在命令条里与库选择器同一行。 */}
      <ModuleGrid
        ref={gridRef}
        page={mode === "works" ? "library" : "library-dir"}
        hideBar
        presets={presets}
        onPresetChange={setGridPreset}
        modules={[
          {
            id: "toolbar",
            title: t("库选择与搜索"),
            minW: 4,
            minH: 1,
            // 展开「登记库」/「扫描入库」或未入库横幅时这块会长高：让它把下面的
            // 文献表整体往下推，而不是把按钮压进 112px 里再挤出一条滚动条。
            autoHeight: true,
            node: (
              <LibraryToolbar
                t={t}
                onOpenHelp={onOpenHelp}
                libraries={libraries}
                libId={libId}
                setLibId={setLibId}
                data={data}
                query={query}
                setQuery={setQuery}
                mode={mode}
                setMode={setMode}
                busy={busy}
                error={error}
                register={register}
                regName={regName}
                setRegName={setRegName}
                regNameRef={regNameRef}
                regPath={regPath}
                setRegPath={setRegPath}
                picking={picking}
                pickFolder={pickFolder}
                registerLibrary={registerLibrary}
                focusRegister={focusRegister}
                copy={copy}
                loadWorks={loadWorks}
                loadBrowse={loadBrowse}
                openDir={openDir}
                browseBusy={browseBusy}
                setBrowse={setBrowse}
                setBrowsePath={setBrowsePath}
                setOffset={setOffset}
                setPlan={setPlan}
                manageItems={manageItems}
                zotero={zotero}
                zoteroPanel={zoteroPanel}
                setZoteroPanel={setZoteroPanel}
                zoteroBusy={zoteroBusy}
                zoteroNote={zoteroNote}
                zoteroScope={zoteroScope}
                setZoteroScope={setZoteroScope}
                zoteroFormat={zoteroFormat}
                setZoteroFormat={setZoteroFormat}
                zoteroIncremental={zoteroIncremental}
                setZoteroIncremental={setZoteroIncremental}
                zoteroExported={zoteroExported}
                exportToZotero={exportToZotero}
                pushToZotero={pushToZotero}
                probe={probe}
                adoptOpen={adoptOpen}
                adoptStatus={adoptStatus}
                adoptEnrich={adoptEnrich}
                setAdoptEnrich={setAdoptEnrich}
                adoptResolve={adoptResolve}
                setAdoptResolve={setAdoptResolve}
                adoptError={adoptError}
                adoptStarting={adoptStarting}
                adoptRunning={adoptRunning}
                adoptCancelling={adoptCancelling}
                adoptCancelSecs={adoptCancelSecs}
                adoptPercent={adoptPercent}
                adoptEta={adoptEta}
                adoptCurrent={adoptCurrent}
                adoptReportName={adoptReportName}
                startAdopt={startAdopt}
                cancelAdopt={cancelAdopt}
              />
            ),
          },
          ...(mode === "works"
            ? [
                {
                  id: "list",
                  title: t("文献列表"),
                  minW: 4,
                  minH: 2,
                  node: (
                    <LibraryWorksTable
                      t={t}
                      data={data}
                      libId={libId}
                      offset={offset}
                      setOffset={setOffset}
                      setSelectedId={setSelectedId}
                      pageCount={pageCount}
                      pageIndex={pageIndex}
                      totalWorks={totalWorks}
                      busy={busy}
                      planBusy={planBusy}
                      brushKind={brushKind}
                      selectedId={selectedId}
                      pageWorkIds={pageWorkIds}
                      multiSelect={multiSelect}
                      setMultiSelect={setMultiSelect}
                      exitMultiSelect={exitMultiSelect}
                      mode={mode}
                      browse={browse}
                      batchBar={batchBar}
                      batchOpen={batchOpen}
                      allPageSelected={allPageSelected}
                      allFilesSelected={allFilesSelected}
                      pickedWorks={pickedWorks}
                      pickedWorkList={pickedWorkList}
                      zoteroMatches={zoteroMatches}
                      toggleWork={toggleWork}
                      togglePageWorks={togglePageWorks}
                      togglePageFiles={togglePageFiles}
                      handleWorkClick={handleWorkClick}
                      handleWorkCheckClick={handleWorkCheckClick}
                      beginBrush={beginBrush}
                      brushEnter={brushEnter}
                      openFile={openFile}
                      openMenu={openMenu}
                      workMenu={workMenu}
                      batchMenu={batchMenu}
                    />
                  ),
                },
                {
                  id: "detail",
                  title: t("文献详情"),
                  minW: 3,
                  minH: 2,
                  node: (
                    <LibraryDetailDrawer
                      t={t}
                      selected={selected}
                      selectedExternalIds={selectedExternalIds}
                      zoteroMatches={zoteroMatches}
                      openFile={openFile}
                      openInZotero={openInZotero}
                      openMenu={openMenu}
                      workMenu={workMenu}
                    />
                  ),
                },
                {
                  id: "maintenance",
                  title: t("去重与整理"),
                  minW: 3,
                  minH: 1,
                  /* V4.2-W31B：这一格原先是固定高度，`balanced` 预设只有 112px、
                     `list` 预设 240px，而展开后的计划预览表（动作/源/目标三列，
                     路径很长）远不止这个高度——`.grid-cell-body` 与
                     `.collapsible-bar` 两层 `overflow: hidden` 一起把它裁断，
                     既没有垂直滚动条也没有横向滚动条，「目标」列只剩半个字。
                     自适应高度让整块按内容长高，里面的 `.table-wrap` 再按
                     `clamp(200px, 34vh, 380px)` 封顶（见 workspace.css）。 */
                  autoHeight: true,
                  node: (
                    <LibraryMaintenanceBar
                      t={t}
                      libId={libId}
                      maintenanceOpen={maintenanceOpen}
                      setMaintenanceOpen={setMaintenanceOpen}
                      recursive={recursive}
                      setRecursive={setRecursive}
                      strictRename={strictRename}
                      setStrictRename={setStrictRename}
                      makePlan={makePlan}
                      plan={plan}
                      setPlan={setPlan}
                      planBusy={planBusy}
                      planStep={planStep}
                      planTask={planTask}
                      planBar={planBar}
                      abortTask={abortTask}
                      aborting={aborting}
                      applyOpen={applyOpen}
                      setApplyOpen={setApplyOpen}
                      applyResult={applyResult}
                      setApplyResult={setApplyResult}
                      setApplyError={setApplyError}
                    />
                  ),
                },
              ]
            : [
                {
                  id: "directory",
                  title: t("目录浏览"),
                  minW: 4,
                  minH: 2,
                  node: (
                    <LibraryDirBrowser
                      t={t}
                      VirtualRows={VirtualRows}
                      libId={libId}
                      browse={browse}
                      browsePath={browsePath}
                      setBrowsePath={setBrowsePath}
                      browseBusy={browseBusy}
                      browseRows={browseRows}
                      browseWrapRef={browseWrapRef}
                      brushKind={brushKind}
                      multiSelect={multiSelect}
                      setMultiSelect={setMultiSelect}
                      exitMultiSelect={exitMultiSelect}
                      mode={mode}
                      pageWorkIds={pageWorkIds}
                      allPageSelected={allPageSelected}
                      batchBar={batchBar}
                      batchOpen={batchOpen}
                      allFilesSelected={allFilesSelected}
                      pickedFiles={pickedFiles}
                      pickedFileList={pickedFileList}
                      toggleFile={toggleFile}
                      togglePageFiles={togglePageFiles}
                      togglePageWorks={togglePageWorks}
                      handleFileClick={handleFileClick}
                      handleFileCheckClick={handleFileCheckClick}
                      beginBrush={beginBrush}
                      brushEnter={brushEnter}
                      openDir={openDir}
                      openMenu={openMenu}
                      dirMenu={dirMenu}
                      browseFileMenu={browseFileMenu}
                      batchMenu={batchMenu}
                    />
                  ),
                },
              ]),
      ]}
      />

      <LibraryModals
        t={t}
        onChanged={onChanged}
        onNotice={onNotice}
        libId={libId}
        libraries={libraries}
        busy={busy}
        plan={plan}
        planStep={planStep}
        applyOpen={applyOpen}
        setApplyOpen={setApplyOpen}
        applyTask={applyTask}
        abortTask={abortTask}
        aborting={aborting}
        confirmed={confirmed}
        setConfirmed={setConfirmed}
        applyPlan={applyPlan}
        applyError={applyError}
        migrateKeys={migrateKeys}
        migrateOpen={migrateOpen}
        setMigrateOpen={setMigrateOpen}
        loadLibraries={loadLibraries}
        loadWorks={loadWorks}
        clearSelection={clearSelection}
        removeOpen={removeOpen}
        setRemoveOpen={setRemoveOpen}
        removeError={removeError}
        removing={removing}
        removeTarget={removeTarget}
        removeLibraryNow={removeLibraryNow}
        removeTargets={removeTargets}
        setRemoveTargets={setRemoveTargets}
        removingWorks={removingWorks}
        removeWorksNow={removeWorksNow}
        rootPath={rootPath}
        openDir={openDir}
        openFile={openFile}
      />

      <ContextMenu menu={menu} onClose={closeMenu} />
    </div>
  );
}
